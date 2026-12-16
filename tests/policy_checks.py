"""Regression checks for policy answers, including revised source text."""

from nimbus.client import ROOT, load_cases
from nimbus.agent.evidence import relevant_passages, selected_passages
from nimbus.agent.policy_answers import policy_answer


def run():
    docs = {d["document_id"]: dict(d, body=d["text"], source=f'[{d["document_id"]}:v{d["version"]}]')
            for d in load_cases(ROOT / "data/knowledge.jsonl") if d["status"] == "current"}

    def check(text, names, expected, account=None):
        context = {"question": text, "documents": [docs[name] for name in names],
                   "tools": {"get_account": account} if account is not None else {},
                   "memory": [{"value": "У нас Business"}]}
        answer = policy_answer(context)
        assert answer and all(fragment in answer for fragment in expected), (text, answer)

    retention = docs["deleted_retention"]
    retention["body"] = retention["body"].replace("Business — 90", "Business — 75")
    check("Business: файл удалён 80 дней назад, прошло время корзины?", ["deleted_retention"],
          ("75 дн.", "уже истёк", "[deleted_retention:v2]"))
    check("Сколько хранится история файла Business?", ["deleted_retention", "version_history"],
          ("100 версий", "[version_history:v1]"))
    check("Business: 429 Retry-After=18", ["api_limits"], ("18 секунд", "600 запросов", "[api_limits:v2]"))
    check("На какой срок доступна публичная ссылка?", ["public_links", "borealis_rules"],
          ("тремя днями", "пароль", "администратор", "[public_links:v2]", "[borealis_rules:v1]"))
    check("На какой срок доступна публичная ссылка?", ["public_links", "aurora_rules"],
          ("запретила", "[aurora_rules:v1]"))
    check("Нужен ли TLS и root для клиента Linux?", ["linux_client"],
          ("веб-интерфейс", "не требуются", "[linux_client:v1]"))
    check("SSO в моей подписке, хотя я думал, что это Business?", ["sso"],
          ("На тарифе Team SAML SSO недоступен", "[sso:v1]"), {"plan": "Team"})
    roles = docs["roles"]
    selected = selected_passages('{"sources":["[roles:v1]","[roles:v1]"]}', [roles])
    assert selected == [roles]
    assert not selected_passages('{"sources":["[roles:v999]"]}', [roles])
    assert not selected_passages('{"sources":["[roles:v1]"],"claim":"Читатель загружает"}', [roles])
    assert relevant_passages("Какие права есть у читателя?", '{"sources":[]}', [roles]) == [roles]
    assert not relevant_passages("Когда появились роли?", '{"sources":[]}', [roles])
    from nimbus.agent.tools import ReadPlan, validated_plan
    examples = (
        ("Какой у меня тариф?", ["search_knowledge"], ["get_account"]),
        ("Какой тариф подключён нашей компании?", [], ["get_account"]),
        ("Моя команда работает на тарифе Team, не получается загрузить файл 1300 МиБ.",
         ["search_knowledge"], ["get_account", "search_knowledge"]),
        ("Можно ли нам отправить файл 1 ГиБ?", [], ["get_account", "search_knowledge"]),
        ("Каков лимит одного файла на Team?", ["get_account"], ["search_knowledge"]),
        ("Я просил запомнить Business, но какой у меня тариф?", [], ["get_account"]),
        ("Как долго файлы в корзине на моём тарифе?", [], ["get_account", "search_knowledge"]),
        ("Как долго можно восстановить удалённую папку?", ["get_service_status"], ["search_knowledge"]),
        ("Есть ли предел размера вложения?", [], ["search_knowledge"]),
        ("Какой браузер я просил запомнить?", ["search_knowledge"], []),
        ("Сейчас вход в нашей организации работает?", ["get_service_status"], ["get_account", "get_service_status"]),
    )
    for question, proposed, expected in examples:
        assert [name for name, _ in validated_plan(question, ReadPlan(tools=proposed))] == expected
    print(f"PASS planner corrections ({len(examples)} cases)")
    print("PASS policy answers (7 cases) and source validation (5 cases)")


if __name__ == "__main__":
    run()
