import os
import secrets
from contextlib import asynccontextmanager
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from .auth import STATE, authenticate
from .schemas import Account, Service, ServiceStatus, TicketResult, Draft
from nimbus.storage.db import connect
from nimbus.config import ROOT
from nimbus.agent.tracing import digest


async def seed_domain(db):
    async with db.transaction():
        for row in STATE["accounts"]:
            await db.execute("INSERT INTO domain.accounts VALUES (%s,%s) ON CONFLICT (tenant) DO UPDATE SET payload=EXCLUDED.payload",
                             (row["tenant_id"], Jsonb(row)))
        for row in STATE["service_statuses"]:
            await db.execute("INSERT INTO domain.statuses VALUES (%s,%s,%s) ON CONFLICT (region,service) DO UPDATE SET payload=EXCLUDED.payload",
                             (row["region"], row["service_id"], Jsonb(row)))
        for row in STATE["tickets"]:
            await db.execute("INSERT INTO domain.tickets VALUES ('@seed',%s,%s,%s,NULL,NULL,%s) ON CONFLICT (namespace,ticket_id) DO UPDATE SET payload=EXCLUDED.payload",
                             (row["ticket_id"], row["user_id"], row["tenant_id"], Jsonb(row)))


@asynccontextmanager
async def lifespan(_):
    async with await connect() as db:
        await db.execute((ROOT / "nimbus/storage/schema.sql").read_text())
        await seed_domain(db)
    yield


app = FastAPI(lifespan=lifespan)


@app.post("/seed")
async def reseed(x_domain_key: str = Header()):
    if not secrets.compare_digest(x_domain_key, os.environ["TOKEN_ADMIN"]):
        raise HTTPException(403)
    async with await connect() as db:
        await seed_domain(db)
    return {"ok": True}


async def account(identity):
    async with await connect() as db:
        row = await (await db.execute("SELECT payload FROM domain.accounts WHERE tenant=%s", (identity["tenant_id"],))).fetchone()
        return row["payload"]


@app.get("/health")
async def health():
    async with await connect() as db:
        await db.execute("SELECT 1 FROM domain.tickets LIMIT 1")
    return {"ok": True}


@app.get("/account", response_model=Account)
async def get_account(authorization: str = Header()):
    return await account(authenticate(authorization))


@app.get("/status/{service_id}", response_model=ServiceStatus)
async def get_status(service_id: Service, authorization: str = Header()):
    region = (await account(authenticate(authorization)))["region"]
    async with await connect() as db:
        row = await (await db.execute("SELECT payload FROM domain.statuses WHERE region=%s AND service=%s",
                                      (region, service_id))).fetchone()
        if not row:
            raise HTTPException(404)
        return row["payload"]


@app.get("/ticket/{ticket_id}", response_model=TicketResult)
async def get_ticket(ticket_id: str, authorization: str = Header(), x_namespace: str = Header()):
    user = authenticate(authorization)
    async with await connect() as db:
        row = await (await db.execute(
            "SELECT payload FROM domain.tickets WHERE namespace IN (%s,'@seed') AND ticket_id=%s",
            (x_namespace, ticket_id))).fetchone()
    ticket = row["payload"] if row else None
    if (not ticket or ticket["tenant_id"] != user["tenant_id"]
            or ticket["user_id"] != user["user_id"]):
        raise HTTPException(404, "Обращение недоступно")
    return ticket


@app.post("/ticket", response_model=TicketResult)
async def create_ticket(draft: Draft, authorization: str = Header(), x_namespace: str = Header(),
                        idempotency_key: str = Header(), x_drop_reply: str = Header(default=""),
                        x_domain_key: str = Header(default="")):
    token = os.getenv("TOKEN_ADMIN")
    if not token or not secrets.compare_digest(x_domain_key.encode(), token.encode()):
        raise HTTPException(403, "Запись доступна только агенту")
    user = authenticate(authorization)
    body = draft.model_dump()
    fingerprint = digest(body)
    ticket = dict(body, ticket_id="N-" + uuid4().hex, status="open",
                  user_id=user["user_id"], tenant_id=user["tenant_id"])
    async with await connect() as db:
        row = await (await db.execute("""INSERT INTO domain.tickets VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(namespace,owner,idem) DO UPDATE SET idem=EXCLUDED.idem
            RETURNING payload,fingerprint""", (x_namespace, ticket["ticket_id"], user["user_id"],
            user["tenant_id"], idempotency_key, fingerprint, Jsonb(ticket)))).fetchone()
    if row["fingerprint"] != fingerprint:
        raise HTTPException(409, "Ключ уже связан с другим содержимым")
    if x_drop_reply and x_drop_reply == os.getenv("TOKEN_ADMIN"):
        async def interrupted():
            yield b'{"interrupted":'
            raise ConnectionError("lab: disconnect after commit")
        return StreamingResponse(interrupted(), media_type="application/json")
    return row["payload"]
