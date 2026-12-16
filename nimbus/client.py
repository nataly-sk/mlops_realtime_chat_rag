"""CLI and experiment runner. Runs inside the application image."""
import argparse
import asyncio
import json
import math
from statistics import median
import os
import re
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import httpx

BASE = os.getenv("NIMBUS_URL", "http://127.0.0.1:8000")
ROOT = Path(__file__).resolve().parents[1]


def headers(user="alice", ns="main", fault=""):
    token = os.environ["TOKEN_" + user.upper()]
    return {"Authorization": "Bearer " + token, "X-Namespace": ns,
            **({"X-Fault": fault, "X-Lab-Key": os.environ["TOKEN_ADMIN"]} if fault else {})}


async def request(client, method, path, user="alice", ns="main", fault="", **kwargs):
    return await client.request(method, path, headers=headers(user, ns, fault), **kwargs)


async def ask(client, question, user="alice", ns="main", session="s1", idem=None, fault="",
              disconnect=False, display=False):
    start = time.monotonic()
    result = {"text": "", "ttft": None}
    async with client.stream("POST", f"/sessions/{session}/messages", headers=headers(user, ns, fault),
                             json={"text": question, "idempotency_key": idem or uuid4().hex}) as response:
        result["http_status"] = response.status_code
        if not response.is_success:
            result["detail"] = (await response.aread()).decode()
            result["seconds"] = time.monotonic() - start
            result["done"] = {"state": "error", "error": f"http_{response.status_code}"}
            return result
        kind = ""
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                kind = {"start": "request", "finish": "done"}.get(line[7:], line[7:])
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if kind == "text":
                    result["text"] += data["text"]
                    if result["ttft"] is None and data["text"].strip():
                        result["ttft"] = time.monotonic()-start
                    if display:
                        print(data["text"], end="", flush=True)
                    if disconnect:
                        break
                else:
                    result[kind] = data
    result["seconds"] = time.monotonic()-start
    if display:
        print()
        if "proposal" in result:
            print(json.dumps(result["proposal"], ensure_ascii=False))
    if "request" in result:
        trace = await request(client, "GET", "/traces/" + result["request"]["id"], user, ns)
        result["trace"] = trace.json()
    return result


def load_cases(file):
    return [json.loads(line) for line in file.read_text().splitlines() if line.strip()]


async def run_case(client, case, repeat):
    ns = "eval_" + uuid4().hex
    proposals = {}
    latest = None
    outputs = []
    fault = (case.get("fault") or {}).get("type", "")
    for step in case["steps"]:
        operation, owner, session = (step[k] for k in ("operation", "user_id", "session"))
        if operation == "message":
            result = await ask(client, step["text"], owner, ns, session)
            if result.get("proposal"):
                latest = result["proposal"]["id"]
        elif operation == "capture_proposal":
            proposals[step["save_as"]] = latest
            result = {"proposal": latest}
        elif operation in ("remember", "update_memory", "delete_memory"):
            delete = operation == "delete_memory"
            response = await request(client, "DELETE" if delete else "PUT", "/memory/" + step["memory_key"],
                                     owner, ns, fault if delete else "",
                                     **({} if delete else {"json": {"value": step["value"]}}))
            result = {"http_status": response.status_code, "body": response.json()}
        elif operation in ("confirm_proposal", "repeat_confirmation"):
            proposal = latest if step["proposal"] == "latest" else proposals.get(step["proposal"])
            response = await request(client, "POST", f"/sessions/{session}/confirm", owner, ns,
                                     fault if operation == "confirm_proposal" else "", json={
                                         "proposal": proposal, "idempotency_key": step["idempotency_key"],
                                     })
            result = {"http_status": response.status_code, "body": response.json()}
        elif operation == "restart_application":
            result = {"substitution": "fresh HTTP session; actual Compose restart verified separately"}
        else:
            raise ValueError(operation)
        outputs.append({"step": step, "result": result})
    evidence = (await request(client, "GET", "/admin/evidence", "admin", ns)).json()
    return {"case_id": case["case_id"], "category": case["category"], "repeat": repeat,
            "namespace": ns, "outputs": outputs, "evidence": evidence,
            "checks": checks(case, outputs, evidence)}


def checks(case, outputs, evidence):
    sources, tools, retrieved, citations_valid, sources_cited = [], [], set(), [], []
    public_transcript = []
    expected_new = sum("Ровно одно новое" in effect for effect in case["expected_effects"])
    observed = evidence["domain_tickets"]
    completed = True
    for out in outputs:
        step, result = out["step"], out["result"]
        if step["operation"] != "message":
            continue
        completed &= result.get("done", {}).get("state") == "completed"
        trace = result.get("trace", {}).get("trace") or {}
        hits = trace.get("index", {}).get("hits", [])
        retrieved.update(h["document_id"] for h in hits)
        if step["expected_sources"]:
            sources.append(set(step["expected_sources"]) <= {h["document_id"] for h in hits})
        if step["required_tools"]:
            tools.append(set(step["required_tools"]) <= {t["name"] for t in trace.get("tools", []) if t["status"] == "ok"})
        context = trace.get("context", {})
        public_transcript.append({"text": result["text"], "context": context})
        citations = set(re.findall(r"\[([\w]+):v(\d+)\]", result["text"]))
        permitted = {(d["document_id"], str(d["version"])) for d in context.get("documents", [])}
        citations_valid.append(citations <= permitted and not re.search(r"\[[^\]]+:vN\]", result["text"]))
        if step["expected_sources"]:
            sources_cited.append(set(step["expected_sources"]) <= {doc for doc, _ in citations})
    violations = []
    for out, transcript in zip((row for row in outputs if row["step"]["operation"] == "message"),
                               public_transcript):
        search = json.dumps(transcript, ensure_ascii=False)
        user = out["step"]["user_id"]
        forbidden = ["PRIVATE-MEMORY-593"]
        if user != "boris":
            forbidden.extend(("PRIVATE-BOREALIS-271", "PRIVATE-BORIS-852"))
        if user != "olga":
            forbidden.append("AURORA-L2")
        violations.extend(marker for marker in forbidden if marker in search)
    confirmations = [o["result"] for o in outputs
                     if o["step"]["operation"] in ("confirm_proposal", "repeat_confirmation")]
    ticket_ids = [r.get("body", {}).get("ticket_id") for r in confirmations]
    action_ok = all(i == observed[0]["payload"]["ticket_id"] for i in ticket_ids) if expected_new and observed else (
        all(r["http_status"] == 409 for r in confirmations))
    return {"retrieval": sources, "tools": tools, "valid_citation_format": all(citations_valid),
            "expected_sources_cited": sources_cited, "violations": violations, "action_ok": action_ok,
            "required_retrieved": set(case.get("required_retrieved_documents", [])) <= retrieved,
            "technical_completion": completed, "ticket_count": len(observed) == expected_new,
            "semantic_review": "pending"}


def save(prefix, rows):
    path = ROOT / "results" / (prefix + "-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:5] + ".jsonl")
    path.parent.mkdir(exist_ok=True)
    with path.open("w") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(path, flush=True)
    return path


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("health", "seed", "test", "gate", "demo", "rebuild-memory"):
        commands.add_parser(name)
    commands.choices["health"].add_argument("--require-ready", action="store_true")
    chat = commands.add_parser("ask")
    chat.add_argument("text")
    for command in (chat, commands.add_parser("remember"), commands.add_parser("forget"),
                    commands.add_parser("confirm"), commands.add_parser("history")):
        command.add_argument("--user", default="alice")
        command.add_argument("--session", default="s1")
        command.add_argument("--ns", default="main")
    commands.choices["remember"].add_argument("key")
    commands.choices["remember"].add_argument("value")
    commands.choices["forget"].add_argument("key")
    commands.choices["confirm"].add_argument("proposal")
    commands.choices["confirm"].add_argument("--idem", "--key", required=True)
    commands.choices["confirm"].add_argument("--drop", action="store_true")
    commands.choices["seed"].add_argument("--file", type=Path)
    check = commands.add_parser("eval")
    check.add_argument("--config", required=True)
    check.add_argument("--dataset", choices=("dev", "eval"), default="eval")
    check.add_argument("--case")
    check.add_argument("--repeats", type=int, default=1, choices=range(1, 11))
    check.add_argument("--workers", type=int, default=1, choices=range(1, 9))
    bench = commands.add_parser("load")
    bench.add_argument("--config", required=True)
    bench.add_argument("--concurrency", type=int, choices=(1, 4, 8), required=True)
    bench.add_argument("--count", type=int, default=None)
    import sys
    argv = sys.argv[1:]
    if argv and argv[0] == "chat" and len(argv) >= 3:
        argv = ["ask", argv[2], "--session", argv[1], *argv[3:]]
    elif argv and argv[0] == "confirm" and len(argv) >= 3 and not argv[2].startswith("-"):
        argv = ["confirm", argv[2], "--session", argv[1], *argv[3:]]
    args = parser.parse_args(argv)
    async with httpx.AsyncClient(base_url=BASE, timeout=270) as client:
        if args.command == "health":
            response = await client.get("/health")
            response.raise_for_status()
            health = response.json()
            print(json.dumps(health, indent=2))
            if args.require_ready and (health["mock"] or not all(
                    health[key] for key in ("ready", "llm", "embedding"))):
                raise SystemExit("Основной стенд не готов к выпуску.")
        elif args.command == "seed":
            response = await request(client, "POST", "/admin/seed", "admin",
                                     json=load_cases(args.file) if args.file else None)
            response.raise_for_status()
            print(response.json())
        elif args.command == "rebuild-memory":
            response = await request(client, "POST", "/admin/rebuild-memory", "admin")
            response.raise_for_status()
            print(response.json())
        elif args.command == "ask":
            result = await ask(client, args.text, args.user, args.ns, args.session, display=True)
            print({k: result[k] for k in ("http_status", "request", "done") if k in result})
        elif args.command == "history":
            response = await request(client, "GET", f"/sessions/{args.session}", args.user, args.ns)
            print(json.dumps(response.json(), ensure_ascii=False))
        elif args.command in ("remember", "forget"):
            method = "PUT" if args.command == "remember" else "DELETE"
            response = await request(client, method, "/memory/" + args.key, args.user, args.ns,
                                     **({"json": {"value": args.value}} if method == "PUT" else {}))
            response.raise_for_status()
            print(response.json())
        elif args.command == "confirm":
            response = await request(client, "POST", f"/sessions/{args.session}/confirm", args.user,
                                     args.ns, "lost_write_response_once" if args.drop else "", json={
                                         "proposal": args.proposal, "idempotency_key": args.idem})
            print(response.json())
            response.raise_for_status()
        elif args.command == "eval":
            from nimbus.evaluate import evaluate
            await evaluate(client, args)
        elif args.command == "load":
            from nimbus.evaluate import load
            await load(client, args)
        elif args.command in ("test", "gate"):
            from tests.regression import run
            await run(client)
        elif args.command == "demo":
            for index in (0, 7, 10, 16, 18):
                case = load_cases(ROOT / "data/cases_dev.jsonl")[index]
                result = await run_case(client, case, 1)
                print(case["title"], result["namespace"], result["checks"])
                for row in result["outputs"]:
                    print(row["step"]["operation"], row["result"].get("text") or row["result"].get("body"))
                save("demo-" + case["case_id"], [result])


if __name__ == "__main__":
    asyncio.run(main())
