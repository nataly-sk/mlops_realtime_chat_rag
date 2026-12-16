"""Answer narrowly defined policy questions from retrieved evidence."""

import re

PLAN = r"Starter|Team|Business"


def tariff(question, account):
    if account is not None:
        return account.get("plan")
    plans = {match.title() for match in re.findall(rf"\b(?:{PLAN})\b", question, re.I)}
    return next(iter(plans)) if len(plans) == 1 else None


def limit(body, plan, unit=""):
    match = re.search(rf"\b{re.escape(plan)}\s*[—–-]\s*(\d+)\s*(?:{unit})", body, re.I)
    return int(match[1]) if match else None


def excerpt(body, pattern):
    return next((sentence.strip() for sentence in re.split(r"(?<=[.!?])\s+", body)
                 if re.search(pattern, sentence, re.I)), None)


def retention_answer(question, plan, doc):
    body = doc["body"]
    days = limit(body, plan, r"д(?:ень|ня|ней)\b")
    if days is None:
        return None
    answer = f"На тарифе {plan} удалённые файлы хранятся в корзине {days} дн."
    age = re.search(r"(\d+)\s+д(?:ень|ня|ней)\s+назад", question)
    elapsed_days = int(age[1]) if age else None
    if elapsed_days is not None and elapsed_days != days:
        answer += (" Указанный срок уже истёк." if elapsed_days > days
                   else " Указанный возраст файла укладывается в срок хранения.")
    if elapsed_days == days:
        answer += " Файл достиг границы срока хранения. Для проверки нужны дата и время удаления."
    if age:
        caveat = excerpt(body, r"окончательн\w* очистк")
        if caveat:
            answer += " " + caveat
    return f"{answer} {doc['source']}"


def links_answer(doc, documents, plan):
    general = doc["body"]
    local = next((d for d in documents if d.get("scope") == "tenant"
                  and excerpt(d["body"], r"публичн\w* ссыл")), None)
    password = excerpt(general, r"обязател\w* пароль")
    admin = excerpt(general, r"создава\w* .*администратор")
    if not (password and admin):
        return None
    if local:
        policy = excerpt(local["body"], r"публичн\w* ссыл")
        return f"{policy} {local['source']} {password} {admin} {doc['source']}"
    if not plan:
        return None
    disabled = re.search(rf"На {plan} публичные ссылки отключены", general, re.I)
    if disabled:
        return f"{disabled[0]}. {doc['source']}"
    days = re.search(rf"\b{plan}\s*(?:максимальный срок ссылки\s*)?[—–-]\s*(\d+)\s*д",
                     general, re.I)
    if days:
        return f"На тарифе {plan} максимальный срок ссылки — {days[1]} дн. {password} {admin} {doc['source']}"
    return None


def policy_answer(context):
    docs = {doc["document_id"]: doc for doc in reversed(context["documents"])}
    question = context["question"]
    q = question.lower()
    account = context["tools"].get("get_account")
    plan = tariff(question, account)
    if (doc := docs.get("version_history")) and plan and re.search(r"истори\w* файл|верси\w* файл|сколько версий", q):
        versions = limit(doc["body"], plan)
        basis = excerpt(doc["body"], r"количество версий.*срок")
        if versions is not None and basis:
            return f"На тарифе {plan} сохраняется до {versions} версий одного файла. {basis} {doc['source']}"
    if (doc := docs.get("deleted_retention")) and plan and re.search(r"корзин|удал[её]н\w* файл|файл удал", q):
        return retention_answer(q, plan, doc)
    if (doc := docs.get("api_limits")) and re.search(r"\b429\b|retry-after", q):
        guidance = excerpt(doc["body"], r"повторять запрос .*задерж")
        delay = re.search(r"retry-after\s*[:=]?\s*(\d+)", q)
        if guidance:
            parts = [f"Подождите не менее {delay[1]} секунд перед повтором." if delay else guidance]
            pace = limit(doc["body"], plan, r"в минуту") if plan else None
            if pace is not None:
                parts.append(f"Лимит тарифа {plan} — {pace} запросов в минуту.")
            return f"{' '.join(parts)} {doc['source']}"
    if (doc := docs.get("public_links")) and re.search(r"публичн\w* ссыл", q):
        return links_answer(doc, docs.values(), plan)
    if (doc := docs.get("linux_client")) and "linux" in q and re.search(r"клиент|веб|root|tls|работа|пользова", q):
        sentences = [excerpt(doc["body"], pattern) for pattern in
                     (r"веб-интерфейс", r"настольного клиента", r"root.*tls")]
        if all(sentences):
            return f"{' '.join(sentences)} {doc['source']}"
    if (doc := docs.get("sso")) and plan and re.search(r"\bsso\b|\bsaml\b", q):
        available = re.search(rf"SAML SSO доступен только на ({PLAN})\b", doc["body"], re.I)
        if available:
            status = "доступен" if plan.casefold() == available[1].casefold() else "недоступен"
            return (f"На тарифе {plan} SAML SSO {status}. "
                    f"SAML SSO доступен только на тарифе {available[1]}. {doc['source']}")
    return None
