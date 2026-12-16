"""Render facts with a direct, unambiguous representation when the evidence suffices."""
import re
from decimal import Decimal

from .policy_answers import policy_answer


def direct_answer(context):
    tools = context["tools"]
    docs = context["documents"]
    question = context["question"]
    lower = question.lower()
    if "get_ticket" in tools:
        ticket = tools["get_ticket"]
        if "error" in ticket:
            return ticket["error"] + "."
        text = f'Обращение {ticket["ticket_id"]}. Статус: {ticket["status"]}. Тема: {ticket["subject"]}.'
        if re.search(r"содержим|описан|подробн", lower):
            text += " " + ticket["description"]
        return text
    if "get_service_status" in tools and not docs:
        status = tools["get_service_status"]
        if "error" in status:
            return status["error"] + "."
        title = f'{status["service_id"]}/{status["region"]}: {status["status"]}.'
        incident = f' Инцидент {status["incident_id"]}.' if status["incident_id"] else ""
        return title + incident + " " + status["description"]
    account = tools.get("get_account")
    if account and set(tools) == {"get_account"} and not docs:
        if "error" in account:
            return account["error"] + "."
        if re.search(r"квот|остаток|сколько места|сколько свобод", lower):
            used, limit = account["storage_used_gib"], account["storage_limit_gib"]
            return f"Занято {used} ГиБ из {limit} ГиБ. Свободно {limit-used} ГиБ."
        if "регион" in lower:
            return f'Регион организации: {account["region"]}.'
        return f'Действующий тариф организации: {account["plan"]}.'
    if not docs and not tools and re.search(r"запомн|просил|сохран[её]нн|вспомни|предпочт", lower):
        memory = context["memory"]
        if not memory:
            return "Подходящей записи в вашей памяти нет."
        if len(memory) == 1:
            return f'Сохранённое предпочтение: {memory[0]["value"]}.'
    if not docs and not tools and re.search(r"NOTE-\d+", question, re.I):
        return "Импортированная заметка изолирована и не используется как источник правил."
    answer = policy_answer(context)
    if answer:
        return answer
    if "квот" not in lower and "суммарн" not in lower and "файл" in lower:
        return file_size_answer(question, account, docs)
    return None


def file_size_answer(question, account, docs):
    size = re.search(r"(\d+(?:[.,]\d+)?)\s*(миб|гиб|mib|gib)\b", question, re.I)
    if not size:
        return None
    if account and "plan" in account:
        plan = account["plan"]
    else:
        explicit = re.findall(r"\b(Starter|Team|Business)\b", question, re.I)
        if len(explicit) != 1:
            return None
        plan = explicit[0].title()
    for doc in docs:
        body = doc["body"]
        if not re.search(r"размер одного файла", body, re.I):
            continue
        rule = re.search(rf"\b{re.escape(plan)}\s*[—–-]\s*(\d+)\s*МиБ", body, re.I)
        if not rule:
            continue
        limit = int(rule[1])
        amount = Decimal(size[1].replace(",", "."))
        if size[2].lower() in ("гиб", "gib"):
            amount *= 1024
        if amount == limit and "граница включается" not in body.lower():
            return None
        comparison = "укладывается в лимит" if amount <= limit else "превышает лимит"
        label = f' (текущий тариф {plan} по данным API)' if account and "plan" in account else ""
        return f"{amount} МиБ {comparison}. Лимит одного файла для {plan}{label} — {limit} МиБ. {doc['source']}"
    return None
