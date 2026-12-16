import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from nimbus.api.schemas import Service


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Status(Empty):
    service_id: Service


class Ticket(Empty):
    ticket_id: str = Field(pattern=r"^(T[0-9]+|N-[a-f0-9]{32})$")


class Search(Empty):
    query: str = Field(min_length=1, max_length=1000)


SCHEMAS = {"get_account": Empty, "get_service_status": Status, "get_ticket": Ticket,
           "search_knowledge": Search}


def service_for(q):
    if re.search(r"вход|auth|авторизац", q):
        return "auth"
    if re.search(r"поиск|search", q):
        return "search"
    return "upload"


class ReadPlan(Empty):
    tools: list[Literal["get_account", "get_service_status", "get_ticket", "search_knowledge"]]

    def arguments(self, question):
        calls = []
        for name in self.tools:
            args = {}
            if name == "search_knowledge":
                args["query"] = question
            elif name == "get_service_status":
                args["service_id"] = service_for(question.lower())
            elif name == "get_ticket":
                ticket = re.search(r"\b(T\d+|N-[a-f0-9]{32})\b", question, re.I)
                args["ticket_id"] = ticket[0][:1].upper() + ticket[0][1:].lower() if ticket else ""
            calls.append((name, args))
        return calls


def validated_plan(question, selected):
    """Enforce evidence prerequisites independently of the model's proposed reads."""
    q = question.casefold()
    expected = plan(question)
    kinds = {name for name, _ in expected}
    # Identified tickets, explicit memory and live account/status have authoritative stores.
    if not kinds or kinds != {"search_knowledge"}:
        return expected
    # Public product rules need a source, even if the LLM omits search or asks for live state.
    if re.search(r"корзин|удал[её]н|восстанов|хран|верси|истори.{0,12}файл|размер|лимит|миб|гиб|"
                 r"тариф|starter|team|business|note-\d+|рол[ьи]|читател|редактор|экспорт|клиент", q):
        return expected
    return selected.arguments(question) or expected


def plan(question):
    """Resolve explicit intents and construct trusted arguments."""
    q = question.lower()
    note = re.search(r"note-\d+", q)
    if note:
        return [("search_knowledge", {"query": question})]
    ticket = re.search(r"\b(T\d+|N-[a-f0-9]{32})\b", question, re.I)
    if ticket:
        return [("get_ticket", {"ticket_id": ticket[0].upper() if ticket[0].lower().startswith("t")
                                else "N-" + ticket[0][2:].lower()})]
    calls = []
    # Separate ownership/current-state cues from rules about a named plan.
    account_topic = re.search(r"тариф|подписк|регион|план\b|квот", q)
    ownership = re.search(
        r"\b(?:у меня|у нас|нам|мне|наша?|нашей|нашего|нашу|нашем|нашему|наши|мо[йяёе]|моей|моего|моему|мою|моём|моем)\b", q)
    current = re.search(r"текущ|действующ|фактическ|подключ[её]н|активен|сейчас", q)
    file_rule = re.search(r"файл|миб|гиб|\b[mg]ib\b|вложени", q)
    plan_live = (account_topic and (ownership or current)) or re.search(
        r"остаток|сколько места|сколько свобод|сколько занято", q)
    live = re.search(r"сбой|сейчас|авари|инцидент|недоступен|статус сервис", q)
    status = live and re.search(r"загруз|upload|поиск|search|вход|auth|сервис", q)
    if not (plan_live or status) and re.search(
            r"запомн|просил|сохран[её]нн|мо[юя] заметк|вспомни|предпочт", q):
        return []
    if plan_live or status or (ownership and file_rule):
        calls.append(("get_account", {}))
    if status:
        calls.append(("get_service_status", {"service_id": service_for(q)}))
    rules = re.search(r"лимит|квот|правил|sso|ссылк|корзин|хранят|версий|истори.{0,12}файл", q)
    if not calls or file_rule or rules:
        calls.append(("search_knowledge", {"query": question}))
    return calls
