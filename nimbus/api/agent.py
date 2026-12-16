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

from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from .auth import authenticate
from .schemas import Message, Fact, Confirm
from nimbus.agent.engine import DOMAIN, domain_call, event, stream_message
from nimbus.agent.retrieval import OLLAMA, embed, seed
from nimbus.agent.llm import GATEWAY, MOCK

LAB = os.getenv("LAB", "0") == "1"


@asynccontextmanager
async def lifespan(app):
    async with await connect() as db:
        await db.execute((ROOT / "nimbus/storage/schema.sql").read_text())
        await db.execute("UPDATE agent_requests SET state='cancelled' WHERE state='running'")
    async with httpx.AsyncClient() as client:
        app.state.http = client
        yield


app = FastAPI(lifespan=lifespan)


def identity(authorization: Annotated[str | None, Header()] = None):
    return authenticate(authorization), authorization


def admin(authorization: Annotated[str, Header()]):
    import secrets
    token = os.getenv("TOKEN_ADMIN")
    if not token or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(403, "Требуется токен администратора стенда")


def namespace(x_namespace: Annotated[str, Header(pattern=r"^[a-zA-Z0-9_-]{1,80}$")] = "main"):
    return x_namespace


def fault_header(x_fault: Annotated[str, Header()] = "", x_lab_key: Annotated[str, Header()] = ""):
    if x_fault and not LAB and (not os.getenv("TOKEN_ADMIN") or x_lab_key != os.getenv("TOKEN_ADMIN")):
        raise HTTPException(403, "Имитатор отключён")
    return x_fault


@app.get("/live")
async def live():
    return {"live": True}


@app.get("/health")
async def health():
    async with await connect() as db:
        corpus = await (await db.execute("SELECT corpus FROM index_meta WHERE id=1")).fetchone()
        await db.execute("SELECT embedding FROM knowledge_chunks LIMIT 1")
    try:
        response = await app.state.http.get(DOMAIN + "/health", timeout=3)
        domain = response.is_success
    except httpx.HTTPError:
        domain = False
    models = []
    try:
        response = await app.state.http.get(OLLAMA + "/api/tags", timeout=3)
        models = response.json().get("models", [])
    except (httpx.HTTPError, ValueError):
        pass
    gateway_headers = {"Authorization": "Bearer " + os.getenv("TOKEN_GATEWAY", "")}
    try:
        index = await app.state.http.get(GATEWAY + "/models", headers=gateway_headers, timeout=15)
        index.raise_for_status()
        gateway = CONFIG["chat_alias"] in {m["id"] for m in index.json()["data"]}
    except (httpx.HTTPError, ValueError, KeyError):
        gateway = False
    model_names = {item["name"] for item in models}
    external = os.getenv("LLM_BASE_URL", "http://ollama:11434/v1").rstrip("/") != OLLAMA + "/v1"
    if external:
        try:
            upstream = await app.state.http.get(os.environ["LLM_BASE_URL"].rstrip("/") + "/models",
                headers={"Authorization": "Bearer " + os.getenv("LLM_API_KEY", "")}, timeout=5)
            upstream.raise_for_status()
            model_names = {item["id"] for item in upstream.json()["data"]}
        except (httpx.HTTPError, ValueError, KeyError):
            model_names = set()
    embedding_ready = CONFIG["embedding"] in {m["name"] for m in models}
    if os.getenv("EMBEDDING_BASE_URL", "").rstrip("/") not in ("", OLLAMA + "/v1"):
        try:
            sample = await embed(app.state.http, ["health"])
            embedding_ready = len(sample[0]) == 1024
        except (httpx.HTTPError, ValueError, IndexError, KeyError):
            embedding_ready = False
    return {"ready": domain and bool(corpus), "postgres": True, "pgvector": corpus, "domain": domain,
            "gateway": gateway, "rerank_weight": CONFIG["rerank_weight"], "config_digest": digest(CONFIG), "llm": gateway and CONFIG["model"] in model_names, "embedding": embedding_ready,
            "models": [{"name": m["name"], "digest": m["digest"]} for m in models],
            "mock": MOCK, "config": VERSION, "code": CODE}


@app.post("/admin/seed", dependencies=[Depends(admin)])
async def seed_index(documents: list[dict] | None = None):
    if documents is None:
        response = await app.state.http.post(DOMAIN + "/seed", headers={"X-Domain-Key": os.environ["TOKEN_ADMIN"]})
        response.raise_for_status()
        documents = [json.loads(line) for line in (ROOT / CONFIG["knowledge"]).read_text().splitlines()]
    async with await connect() as db:
        return {"corpus": await seed(db, app.state.http, documents, MOCK)}


@app.put("/memory/{key}")
async def put_memory(key: str, body: Fact, auth=Depends(identity), ns=Depends(namespace)):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key):
        raise HTTPException(422, "Недопустимый ключ памяти")
    vector, = await embed(app.state.http, [key + " " + body.value], MOCK)
    async with await connect() as db, db.transaction():
        row = await (await db.execute("""INSERT INTO memory_facts VALUES (%s,%s,%s,1,%s,false)
            ON CONFLICT(ns,owner,key) DO UPDATE
            SET version=memory_facts.version+1,value=EXCLUDED.value,deleted=false RETURNING version""",
            (ns, auth[0]["user_id"], key, body.value))).fetchone()
        await db.execute("""INSERT INTO memory_index VALUES (%s,%s,%s,%s,%s::vector)
            ON CONFLICT(ns,owner,key) DO UPDATE SET version=EXCLUDED.version,embedding=EXCLUDED.embedding""",
            (ns, auth[0]["user_id"], key, row["version"], str(vector)))
    return {"key": key, "version": row["version"]}


@app.delete("/memory/{key}")
async def delete_memory(key: str, auth=Depends(identity), ns=Depends(namespace), fault=Depends(fault_header)):
    async with await connect() as db, db.transaction():
        params = (ns, auth[0]["user_id"], key)
        await db.execute("""UPDATE memory_facts SET version=version+1,value='',deleted=true
            WHERE ns=%s AND owner=%s AND key=%s AND NOT deleted""", params)
        if fault != "stale_vector_memory":
            await db.execute("DELETE FROM memory_index WHERE ns=%s AND owner=%s AND key=%s", params)
    return {"deleted": True}


@app.post("/admin/rebuild-memory", dependencies=[Depends(admin)])
async def rebuild_memory():
    async with await connect() as db, db.transaction():
        await db.execute("LOCK TABLE memory_facts IN SHARE MODE")
        rows = await (await db.execute("SELECT * FROM memory_facts WHERE NOT deleted")).fetchall()
        await db.execute("DELETE FROM memory_index")
        for row in rows:
            vector, = await embed(app.state.http, [row["key"] + " " + row["value"]], MOCK)
            await db.execute("INSERT INTO memory_index VALUES (%s,%s,%s,%s,%s::vector)",
                             (row["ns"], row["owner"], row["key"], row["version"], str(vector)))
    return {"indexed": len(rows)}


@app.get("/sessions/{session}")
async def history(session: str, auth=Depends(identity), ns=Depends(namespace)):
    async with await connect() as db:
        rows = await (await db.execute("""SELECT id,state,question,answer,config FROM agent_requests
            WHERE ns=%s AND owner=%s AND session=%s ORDER BY created""",
            (ns, auth[0]["user_id"], session))).fetchall()
    return rows


@app.post("/sessions/{session}/confirm")
async def confirm(session: str, body: Confirm, auth=Depends(identity), ns=Depends(namespace),
                  fault=Depends(fault_header)):
    owner = auth[0]["user_id"]
    async with await connect() as db, db.transaction():
        await dialog_lock(db, ns, owner, session)
        row = await (await db.execute("""SELECT * FROM proposals WHERE id=%s AND ns=%s
            AND owner=%s AND session=%s FOR UPDATE""", (body.proposal, ns, owner, session))).fetchone()
        if not row or not row["active"] and not row["confirmed"]:
            raise HTTPException(409, "Предложение отсутствует или устарело")
        key = await (await db.execute("""INSERT INTO confirmations VALUES (%s,%s,%s,%s)
            ON CONFLICT(ns,owner,idem) DO UPDATE SET idem=EXCLUDED.idem RETURNING proposal""",
            (ns, owner, body.idempotency_key, body.proposal))).fetchone()
        if key["proposal"] != body.proposal:
            raise HTTPException(409, "Ключ связан с другим предложением")
        await db.execute("UPDATE proposals SET confirmed=true WHERE id=%s", (body.proposal,))
    trace_id = str(uuid4())
    write_attempts = []
    for attempt in range(2):
        start = time.monotonic()
        try:
            result = await domain_call(app.state.http, "POST", "/ticket", auth, ns, json=row["draft"],
                                       headers={"Idempotency-Key": str(body.proposal), "X-Domain-Key": os.getenv("TOKEN_ADMIN", ""), "X-Drop-Reply":
                                                os.getenv("TOKEN_ADMIN", "") if
                                                fault == "lost_write_response_once" and attempt == 0 else ""})
            write_attempts.append({"attempt": attempt + 1, "status": "ok", "seconds": time.monotonic()-start})
            trace = {"trace_id": trace_id, "proposal_id": str(body.proposal), "tool": "create_ticket",
                     "state": "completed", "ticket_id": result["ticket_id"], "config": VERSION, "attempts": write_attempts}
            async with await connect() as db:
                await db.execute("INSERT INTO write_traces VALUES (%s,%s,%s,%s)", (trace_id, ns, owner, Jsonb(trace)))
            return {**result, **trace}
        except httpx.HTTPError as exc:
            write_attempts.append({"attempt": attempt + 1, "status": type(exc).__name__,
                                   "seconds": time.monotonic()-start})
    trace = {"trace_id": trace_id, "proposal_id": str(body.proposal), "tool": "create_ticket",
             "state": "error", "config": VERSION, "attempts": write_attempts}
    async with await connect() as db:
        await db.execute("INSERT INTO write_traces VALUES (%s,%s,%s,%s)", (trace_id, ns, owner, Jsonb(trace)))
    raise HTTPException(503, trace)


async def dialog_lock(db, ns, owner, session):
    key = json.dumps([ns, owner, session])
    row = await (await db.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS ok",
                                  (key,))).fetchone()
    if not row["ok"]:
        raise HTTPException(409, "Диалог уже обрабатывает запрос")
    row = await (await db.execute("""SELECT 1 FROM agent_requests
        WHERE ns=%s AND owner=%s AND session=%s AND state='running'""", (ns, owner, session))).fetchone()
    if row:
        raise HTTPException(409, "Диалог уже обрабатывает запрос")


@app.post("/sessions/{session}/messages")
async def message(session: str, body: Message, auth=Depends(identity), ns=Depends(namespace),
                  fault=Depends(fault_header)):
    received = time.monotonic()
    owner = auth[0]["user_id"]
    fingerprint = digest([session, body.text])
    async with await connect() as db, db.transaction():
        await dialog_lock(db, ns, owner, session)
        created = await (await db.execute("""INSERT INTO agent_requests
            (id,ns,owner,session,idem,fingerprint,state,question,config)
            VALUES (%s,%s,%s,%s,%s,%s,'running',%s,%s) ON CONFLICT(ns,owner,idem) DO NOTHING
            RETURNING id""", (uuid4(), ns, owner, session, body.idempotency_key, fingerprint,
                               body.text, VERSION))).fetchone()
        if created:
            await db.execute("INSERT INTO dialogs VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (ns, owner, session))
        if not created:
            previous = await (await db.execute("""SELECT id,fingerprint,state,answer,config FROM agent_requests
                WHERE ns=%s AND owner=%s AND idem=%s""", (ns, owner, body.idempotency_key))).fetchone()
            if previous["fingerprint"] != fingerprint:
                raise HTTPException(409, "Ключ связан с другим сообщением")
            if previous["state"] == "running":
                raise HTTPException(409, "Запрос уже выполняется")

            async def replay():
                yield event("start", {"id": previous["id"], "config": previous["config"], "replay": True})
                if previous["answer"]:
                    yield event("text", {"text": previous["answer"]})
                    if previous["state"] == "completed":
                        async with await connect() as replay_db:
                            row = await (await replay_db.execute("""SELECT trace FROM agent_requests WHERE id=%s""",
                                                                 (previous["id"],))).fetchone()
                            proposal = row["trace"].get("proposal")
                            if proposal:
                                draft = await (await replay_db.execute("SELECT draft FROM proposals WHERE id=%s",
                                                                       (proposal,))).fetchone()
                                yield event("proposal", {"id": proposal, "proposal_id": proposal, "draft": draft["draft"]})
                yield event("finish", {"id": previous["id"], "state": previous["state"]})
            stream = replay()
        else:
            stream = stream_message(app.state.http, created["id"], body, session, auth, ns, fault, received)
    return StreamingResponse(stream, media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/requests/{request_id}")
@app.get("/traces/{request_id}")
async def get_trace(request_id: UUID, auth=Depends(identity), ns=Depends(namespace)):
    async with await connect() as db:
        row = await (await db.execute("SELECT state,trace FROM agent_requests WHERE ns=%s AND owner=%s AND id=%s",
                                     (ns, auth[0]["user_id"], request_id))).fetchone()
        if not row:
            row = await (await db.execute("SELECT trace->>'state' AS state, trace FROM write_traces WHERE ns=%s AND owner=%s AND id=%s",
                                         (ns, auth[0]["user_id"], request_id))).fetchone()
    if not row:
        raise HTTPException(404, "Трасса недоступна")
    return row


@app.get("/trace-view", response_class=HTMLResponse)
async def trace_view():
    return (ROOT / "nimbus/trace.html").read_text()


@app.get("/admin/evidence", dependencies=[Depends(admin)])
async def evidence(ns=Depends(namespace)):
    async with await connect() as db:
        result = {}
        for table, fields, filter_key in (
            ("domain.tickets", "payload", "namespace"),
            ("memory_facts", "owner,key,version,value,deleted", "ns"),
            ("memory_index", "owner,key,version", "ns"),
            ("proposals", "id,owner,session,active,confirmed,draft", "ns"),
        ):
            key = {"memory_facts": "memory", "memory_index": "memory_vector", "domain.tickets": "domain_tickets"}.get(table, table)
            result[key] = await (await db.execute(f"SELECT {fields} FROM {table} WHERE {filter_key}=%s",
                                                     (ns,))).fetchall()
    return result
