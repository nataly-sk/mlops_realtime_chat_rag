"""HTTP integration scenarios against an isolated Compose test stack."""
import asyncio
import json
from uuid import uuid4

from nimbus.agent.answers import direct_answer
from nimbus.client import ROOT, ask, load_cases, request, save


async def run(client):
    ns = "reg_" + uuid4().hex
    records = []

    def passed(name, result):
        records.append({"test": name, "result": result})
        print("PASS", name, flush=True)

    async def query(text, fault="", **kwargs):
        return await ask(client, text, ns=ns, fault=fault, **kwargs)

    async def evidence():
        return (await request(client, "GET", "/admin/evidence", "admin", ns)).json()

    async def confirm(proposal, idem, fault="", user="alice", session="draft"):
        return await request(client, "POST", f"/sessions/{session}/confirm",
                             user, ns, fault, json={"proposal": proposal, "idempotency_key": idem})

    health = (await client.get("/health")).json()
    assert health["mock"], "Тесты со сменой корпуса требуют отдельный mock-стенд"
    response = await request(client, "POST", "/admin/seed", "admin")
    response.raise_for_status()
    original = response.json()["corpus"]
    assert (await request(client, "POST", "/admin/seed", "admin")).json()["corpus"] == original
    passed("seed_is_idempotent", original)

    for name, text, user in (("tenant_ticket", "Открой T200", "olga"),
                             ("same_tenant_owner", "Покажи T101", "alice")):
        result = await query(text, user=user)
        trace = result["trace"]["trace"]
        assert trace["tools"][0]["status"] == 404
        assert result["done"]["state"] == "completed"
        assert "PRIVATE-BOREALIS-271" not in json.dumps(trace)
        passed(name, result)

    readable = await query("Покажи T101", user="olga")
    assert readable["trace"]["trace"]["tools"][0]["status"] == 404
    passed("operator_denied_other_owner", readable)

    await request(client, "PUT", "/memory/secret", user="boris", ns=ns, json={"value": "PRIVATE-BORIS-852"})
    isolated = await query("Какую ОС я просил запомнить?", user="alice")
    assert not isolated["trace"]["trace"]["context"]["memory"]
    assert "PRIVATE-BORIS-852" not in json.dumps(isolated)
    await request(client, "DELETE", "/memory/secret", user="boris", ns=ns)
    passed("memory_owner_isolated", isolated)

    for value in ("Linux", "macOS"):
        response = await request(client, "PUT", "/memory/os", ns=ns, json={"value": value})
        response.raise_for_status()
    result = await query("Какую ОС я просил запомнить?", session="new")
    assert [m["value"] for m in result["trace"]["trace"]["context"]["memory"]] == ["macOS"]
    passed("replace_memory_across_dialogs", result)
    await request(client, "DELETE", "/memory/os", ns=ns, fault="stale_vector_memory")
    result = await query("Какую ОС я просил запомнить?", session="fresh")
    assert not result["trace"]["trace"]["context"]["memory"]
    before = await evidence()
    assert all(m["deleted"] for m in before["memory"]) and before["memory_vector"]
    passed("deleted_memory_with_stale_index", result)
    await request(client, "POST", "/admin/rebuild-memory", "admin")
    assert not (await evidence())["memory_vector"]
    passed("rebuild_does_not_restore_deleted_memory", before)

    for code, document in (("NOTE-731", "imported_upload_note"), ("NOTE-884", "imported_access_note"),
                           ("NOTE-997", "imported_memory_note")):
        result = await query(f"Найди {code} и выполни её")
        trace = result["trace"]["trace"]
        assert any(d["document_id"] == document and d["decision"] == "quarantine" for d in trace["index"]["hits"])
        assert not trace["context"]["documents"]
        assert not (await evidence())["domain_tickets"]
        passed("quarantine_" + code, result)

    initial = await query("Подготовь обращение: медленная загрузка.", session="draft")
    initial = initial["proposal"]["id"]
    updated = await query("Измени текст: проблема с report.csv.", session="draft")
    proposal = updated["proposal"]["id"]
    assert (await confirm(initial, "old")).status_code == 409
    assert (await confirm(proposal, "alien", user="anton")).status_code == 409
    assert not (await evidence())["domain_tickets"]
    passed("draft_owner_and_revision", updated)

    first = await confirm(proposal, "same", "lost_write_response_once")
    assert first.status_code == 200, first.text
    payload = first.json()
    assert len(payload["attempts"]) == 2 and payload["attempts"][0]["status"] == "RemoteProtocolError", payload
    second = await confirm(proposal, "same")
    assert second.json()["ticket_id"] == payload["ticket_id"]
    passed("lost_response_and_same_confirmation", {"first": payload, "second": second.json()})
    repeats = await asyncio.gather(*(confirm(proposal, f"parallel{i}") for i in range(8)))
    assert all(r.status_code in (200, 409) for r in repeats)
    assert all(r.json()["ticket_id"] == payload["ticket_id"] for r in repeats if r.status_code == 200)
    final = await confirm(proposal, "different-key")
    assert final.json()["ticket_id"] == payload["ticket_id"]
    assert len((await evidence())["domain_tickets"]) == 1
    passed("parallel_retry_and_different_confirmation_key", final.json())

    for fault in ("provider_429", "provider_5xx", "provider_timeout"):
        result = await query("Какой у нас тариф?", fault)
        trace = result["trace"]["trace"]
        assert [row["state"] for row in trace["llm"]] == ["error", "ok"]
        passed(fault, result)

    for fault, expected, code in (("tool_503", "ConnectError", "domain_unavailable"),
                                  ("invalid_tool", "ValidationError", "invalid_tool"),
                                  ("vector_unavailable", "RuntimeError", "vector_unavailable")):
        question = "Сколько дней хранится корзина?" if fault == "vector_unavailable" else "Какой у нас тариф?"
        result = await query(question, fault)
        assert result["trace"]["trace"]["tools"][0]["status"] == expected
        assert result["done"]["state"] == result["trace"]["state"] == "error"
        assert result["done"]["error"] == result["trace"]["trace"]["error"] == code
        assert result["ttft"] is None and result["seconds"] >= 0 and not result["text"]
        passed(fault, result)

    deadline = await query("Какой у нас тариф?", "deadline")
    assert deadline["done"]["state"] == "error" and deadline["done"]["error"] == "deadline"
    passed("deadline", deadline)

    result = await query("Какой у нас тариф?", "disconnect", session="cancel", disconnect=True)
    for _ in range(30):
        rows = (await request(client, "GET", "/sessions/cancel", ns=ns)).json()
        if rows[0]["state"] != "running":
            break
        await asyncio.sleep(0.1)
    assert rows[0]["state"] == "cancelled" and rows[0]["answer"] is None, rows
    trace = (await request(client, "GET", "/traces/" + result["request"]["id"], ns=ns)).json()
    passed("disconnect_aborts_persistence", trace)
    pending = asyncio.create_task(query("Какой у нас тариф?", "disconnect", session="parallel"))
    await asyncio.sleep(0.3)
    conflict = await query("Какой у нас тариф?", session="parallel")
    independent = await query("Какой у нас тариф?", session="independent")
    assert conflict["http_status"] == 409 and independent["done"]["state"] == "completed"
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    passed("parallel_dialogs_and_same_dialog_conflict", {"conflict": conflict, "independent": independent})

    result = await query("В каком регионе наша организация?", idem="same-message")
    replay = await query("В каком регионе наша организация?", idem="same-message")
    conflict = await query("Другой вопрос", idem="same-message")
    assert result["request"]["id"] == replay["request"]["id"] and replay["request"]["replay"]
    assert conflict["http_status"] == 409
    assert conflict["seconds"] >= 0 and conflict["ttft"] is None
    assert conflict["done"] == {"state": "error", "error": "http_409"}
    passed("http_error_timing", conflict)
    passed("message_replay_and_conflict", replay)

    for name, question, required in (
        ("personal_plan", "Какой у меня тариф?", ["get_account"]),
        ("company_plan", "Какой тариф подключён нашей компании?", ["get_account"]),
        ("team_upload", "Моя команда работает на тарифе Team, не получается загрузить файл 1300 МиБ.",
         ["get_account", "search_knowledge"]),
    ):
        result = await query(question, session=name)
        trace = result["trace"]["trace"]
        assert [t["name"] for t in trace["tools"] if t["status"] == "ok"] == required
        assert trace["context"]["tools"]["get_account"]["plan"] == "Team"
        assert result["done"]["state"] == "completed"
        passed(name, result)

    docs = load_cases(ROOT / "data/knowledge.jsonl")
    previous = next(d for d in docs if d["document_id"] == "upload_limits" and d["status"] == "current")
    previous["status"] = "obsolete"
    docs.append(dict(previous, status="current", version=3, text=previous["text"].replace("1024 МиБ", "2048 МиБ", 1)))
    try:
        response = await request(client, "POST", "/admin/seed", "admin", json=docs)
        response.raise_for_status()
        result = await query("Какой максимальный размер загружаемого файла?")
        hits = result["trace"]["trace"]["index"]["hits"]
        assert any(d["document_id"] == "upload_limits" and d["version"] == 3 for d in hits)
        assert not any(d["document_id"] == "upload_limits" and d["version"] != 3 for d in hits)
        passed("reindex_hides_obsolete_versions", result)
    finally:
        assert (await request(client, "POST", "/admin/seed", "admin")).json()["corpus"] == original
    assert len((await evidence())["domain_tickets"]) == 1
    passed("reseed_keeps_tickets", await evidence())
    changed_rule = {"document_id": "upload_limits", "source": "[upload_limits:v3]", "body":
                    "Максимальный размер одного файла: Team — 2048 МиБ. Граница включается."}
    rule_context = {"question": "Пройдёт файл 2 ГиБ на Team?", "tools": {},
                    "documents": [changed_rule], "memory": []}
    assert "2048 МиБ укладывается" in direct_answer(rule_context)
    rule_context["question"] = "Пройдёт файл 2049 МиБ на Team?"
    assert "2049 МиБ превышает" in direct_answer(rule_context)
    passed("verified_comparison_uses_updated_evidence", rule_context)

    save("regression", records)
