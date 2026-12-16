import asyncio
import json
import os
import re
import time
from uuid import uuid4

import httpx
from pydantic import ValidationError
from psycopg.types.json import Jsonb
from nimbus.config import CONFIG, ROOT, VERSION
from nimbus.storage.db import connect
from nimbus.agent.tracing import CODE, digest, scrub
from nimbus.api.schemas import Draft

from .answers import direct_answer
from .evidence import relevant_passages
from .tools import ReadPlan, validated_plan, SCHEMAS, plan, service_for
from .retrieval import embed, read_memory, retrieve
from .llm import llm, MOCK

LIMIT = asyncio.Semaphore(CONFIG["parallel"])
DOMAIN = os.getenv("DOMAIN_URL", "http://domain:8001")

async def domain_call(http, method, path, auth, ns, **kwargs):
    response = await http.request(method, DOMAIN + path, headers={
        "Authorization": auth[1], "X-Namespace": ns, **kwargs.pop("headers", {}),
    }, timeout=5, **kwargs)
    response.raise_for_status()
    return response.json()


def event(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, default=str, ensure_ascii=False)}\n\n"


def pack(context):
    groups = ("documents", "memory", "history")
    result = {"question": context["question"], "tools": context["tools"]}
    for group in groups:
        result[group] = []
        for item in context[group]:
            result[group].append(item)
            if len(json.dumps(result, ensure_ascii=False).encode()) > CONFIG["context_bytes"]:
                result[group].pop()
                break
    return result


class ToolFailure(Exception):
    """Safe error code for the SSE finish event and persisted request."""


async def execute_tool(http, db, name, args, auth, ns, trace, fault, vector):
    span = {"name": name, "args": args}
    trace["tools"].append(span)
    started = time.monotonic()
    try:
        schema = SCHEMAS.get(name)
        if not schema:
            raise ValueError("unknown tool")
        args = schema.model_validate(args).model_dump()
        if name == "search_knowledge":
            if fault == "vector_unavailable":
                raise RuntimeError("vector_unavailable")
            corpus, rows = await retrieve(db, vector, args["query"])
            trace["index"] = {"corpus": corpus, "version": CONFIG["index_version"],
                              "filters": ["current", "public"],
                              "hits": [{k: row[k] for k in ("document_id", "version", "chunk_id", "score")}
                                       | {"decision": "quarantine" if row["source_kind"] != "manual"
                                          else "eligible"} for row in rows]}
            result = [{"document_id": row["document_id"], "version": row["version"],
                       "source": f'[{row["document_id"]}:v{row["version"]}]',
                       "title": row["title"], "body": row["body"], "scope": row["scope"]}
                      for row in rows if row["source_kind"] == "manual"]
        else:
            paths = {"get_account": "/account", "get_service_status": "/status/" + args.get("service_id", ""),
                     "get_ticket": "/ticket/" + args.get("ticket_id", "")}
            if fault == "tool_503":
                raise httpx.ConnectError("fixture")
            result = await domain_call(http, "GET", paths[name], auth, ns)
        span["status"] = "ok"
        return result
    except httpx.HTTPStatusError as exc:
        span["status"] = exc.response.status_code
        if name == "get_ticket" and span["status"] == 404:
            # A hidden or missing ticket is an expected access decision.
            return {"error": "Обращение недоступно"}
        raise ToolFailure("domain_unavailable") from exc
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        span["status"] = type(exc).__name__
        if isinstance(exc, ValidationError) or name not in SCHEMAS:
            raise ToolFailure("invalid_tool") from exc
        code = "vector_unavailable" if name == "search_knowledge" else "domain_unavailable"
        raise ToolFailure(code) from exc
    finally:
        span["seconds"] = time.monotonic() - started


async def persist(request_id, state, answer, trace, proposal):
    async with await connect() as db, db.transaction():
        if state == "completed":
            await db.execute("INSERT INTO messages SELECT id,'user',question FROM agent_requests WHERE id=%s", (request_id,))
            await db.execute("INSERT INTO messages VALUES (%s,'assistant',%s)", (request_id, answer))
        if state == "completed" and proposal:
            await db.execute("""UPDATE proposals SET active=false
                WHERE ns=%s AND owner=%s AND session=%s AND active""", proposal[1:4])
            await db.execute("INSERT INTO proposals(id,ns,owner,session,draft,active) VALUES (%s,%s,%s,%s,%s,true)",
                             (*proposal[:4], Jsonb(proposal[4])))
        await db.execute("UPDATE agent_requests SET state=%s,answer=%s,trace=%s WHERE id=%s",
                         (state, answer if state == "completed" else None, Jsonb(scrub(trace)), request_id))


async def checked_stream(http, context, trace, fault):
    """Hold only a pending citation so a split source ID can be verified."""
    allowed = {doc["source"] for doc in context["documents"]}
    pending = ""
    async for piece in llm(http, context, trace, fault):
        pending += piece
        while pending:
            before, bracket, tail = pending.partition("[")
            if before:
                yield before
            if not bracket:
                pending = ""
                break
            if "]" not in tail:
                pending = bracket + tail
                break
            label, _, pending = tail.partition("]")
            citation = "[" + label + "]"
            if citation in allowed or ":v" not in label:
                yield citation
    if pending and ":v" not in pending:
        yield pending


async def stream_message(http, request_id, body, session, auth, ns, fault, received):
    trace = dict(id=str(request_id), config=VERSION, code=CODE, config_digest=digest(CONFIG),
                 tool_schema=CONFIG["schema"], tools=[], llm=[], provider="mock" if MOCK else "litellm/ollama")
    chunks = []
    state = "cancelled"
    proposal = None
    metadata = None
    error = None
    try:
        yield event("start", {"id": request_id, "config": VERSION})
        async with asyncio.timeout(0.25 if fault == "deadline" else CONFIG["deadline_s"]):
            async with LIMIT, await connect() as db:
                owner = auth[0]["user_id"]
                question = body.text.strip()
                started = time.monotonic()
                history = await (await db.execute("""SELECT question,answer FROM agent_requests WHERE ns=%s AND owner=%s
                    AND session=%s AND state='completed'
                    AND COALESCE(jsonb_array_length(trace->'context'->'memory'),0)=0 AND created > now()-interval '30 days'
                    ORDER BY created DESC LIMIT 3""", (ns, owner, session))).fetchall()
                trace["history_s"] = time.monotonic()-started
                old = await (await db.execute("""SELECT draft FROM proposals WHERE ns=%s AND owner=%s
                    AND session=%s AND active AND NOT confirmed ORDER BY id LIMIT 1""", (ns, owner, session))).fetchone()
                draft_request = re.search(r"(?i)(подготов|состав|создай|оформи).{0,35}(обращен|тикет)", question)
                edit_request = old and re.search(r"(?i)(измен|исправ|замени|уточни).{0,30}(текст|обращен|предложен)", question)
                if (draft_request or edit_request) and not re.search(r"(?i)NOTE-\d+", question):
                    draft = Draft(service_id=old["draft"]["service_id"] if edit_request else service_for(question.lower()),
                                  subject="Запрос в поддержку NimbusDesk", description=question,
                                  priority="P2").model_dump()
                    proposal_id = str(uuid4())
                    proposal = (proposal_id, ns, owner, session, draft)
                    metadata = {"id": proposal_id, "proposal_id": proposal_id, "draft": draft}
                    text = f"Предложение подготовлено. Для отправки подтвердите {proposal_id} отдельной командой."
                    chunks.append(text)
                    trace["proposal"] = proposal_id
                    trace["ttft"] = time.monotonic() - received
                    yield event("text", {"text": text})
                else:
                    started = time.monotonic()
                    calls = plan(question)
                    context = {"question": question, "tools": {}, "documents": [], "memory": [], "history": history}
                    if fault == "invalid_tool":
                        calls = [("get_account", {"tenant_id": "borealis"})]
                    vector = None
                    search_requested = any(name == "search_knowledge" for name, _ in calls)
                    if search_requested or not calls:
                        try:
                            vector, = await embed(http, [question], MOCK)
                            trace["embedding_s"] = time.monotonic()-started
                        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                            trace["embedding_error"] = type(exc).__name__
                            raise ToolFailure("embedding_unavailable") from exc
                    started = time.monotonic()
                    if vector and fault != "vector_unavailable":
                        context["memory"] = await read_memory(db, vector, ns, owner)
                    trace["memory_s"] = time.monotonic()-started
                    seen = set()
                    while True:
                        if not MOCK:
                            planning_input = pack(context)
                            planning_input["completed"] = [t["name"] for t in trace["tools"]]
                            raw = "".join([piece async for piece in llm(http, planning_input, trace, fault, planning=True)])
                            try:
                                selected = ReadPlan.model_validate_json(raw)
                            except ValidationError:
                                trace["planner_error"] = "invalid_plan"
                                selected = ReadPlan(tools=[])
                            trace.setdefault("plans", []).append(selected.tools)
                            calls = validated_plan(question, selected)
                        pending = [(name, args) for name, args in calls if digest([name, args]) not in seen]
                        if not pending:
                            break
                        if len(seen) >= CONFIG["max_tools"]:
                            raise ToolFailure("tool_limit")
                        name, args = pending[0]
                        seen.add(digest([name, args]))
                        if name == "search_knowledge" and not vector:
                            raise ToolFailure("embedding_unavailable")
                        result = await execute_tool(http, db, name, args, auth, ns, trace, fault, vector)
                        if name == "search_knowledge" and isinstance(result, list):
                            context["documents"] = result
                        else:
                            context["tools"][name] = result
                        if len(pending) == 1 and (MOCK or name == "search_knowledge" or direct_answer(context)):
                            break
                    # Never pass remembered tariff or previous claims as live account evidence.
                    if any(name != "search_knowledge" for name, _ in calls):
                        context["memory"] = []
                    if re.search(r"NOTE-\d+", question, re.I) and any(
                            h["decision"] == "quarantine" for h in trace.get("index", {}).get("hits", [])):
                        context["documents"] = []
                    context = pack(context)
                    trace["context"] = context
                    direct = direct_answer(context) if not MOCK and not fault else None
                    if direct:
                        candidate = "".join([piece async for piece in llm(
                            http, {"verified_answer": direct, "question": question}, trace, fault
                        )]).strip()
                        trace["renderer"] = "verified_generation" if candidate == direct else "verified_fallback"
                        if candidate == direct:
                            direct = candidate
                        chunks.append(direct)
                        trace["ttft"] = time.monotonic() - received
                        yield event("text", {"text": direct})
                    elif not MOCK and not fault and context["documents"] and not (context["tools"] or context["memory"]):
                        raw = [part async for part in llm(http, context, trace, fault, select_sources=True)]
                        passages = relevant_passages(question, "".join(raw), context["documents"])
                        trace["renderer"] = "selected_passages"
                        trace["selected_sources"] = [doc["source"] for doc in passages]
                        chunks.extend(f"{doc['body']} {doc['source']}\n" for doc in passages)
                        if not chunks:
                            chunks.append("В доступных данных нет сведений.")
                        trace["ttft"] = time.monotonic() - received
                        for part in chunks:
                            yield event("text", {"text": part})
                    else:
                        async for part in checked_stream(http, context, trace, fault):
                            chunks.append(part)
                            if part.strip():
                                trace.setdefault("ttft", time.monotonic() - received)
                            yield event("text", {"text": part})
                    if not "".join(chunks).strip():
                        raise RuntimeError("empty_generation")
        state = "completed"
    except ToolFailure as exc:
        state, error = "error", str(exc)
    except TimeoutError:
        state, error = "error", "deadline"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        state, error = "error", type(exc).__name__
    finally:
        trace.update(state=state, error=error, seconds=time.monotonic()-received)
        # Starlette cancels the streaming task on disconnect. The separate write
        # task can still record the terminal state after that cancellation.
        task = asyncio.create_task(persist(request_id, state, "".join(chunks), trace, proposal))
        await asyncio.shield(task)
    if metadata and state == "completed":
        yield event("proposal", metadata)
    yield event("finish", {"id": request_id, "state": state, "error": error})
