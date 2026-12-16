import hashlib
import os
import re
import textwrap

from nimbus.config import CONFIG
from .tracing import digest

OLLAMA = os.getenv("OLLAMA_URL", "http://ollama:11434")


def words(text):
    return {word[:5] for word in re.findall(r"[a-zа-яё0-9]+", text.lower()) if len(word) > 2}


async def embed(client, texts, mock=False):
    if not texts:
        return []
    if mock:
        vectors = []
        for text in texts:
            values = [0] * 1024
            for word in words(text):
                values[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 1024] = 1
            values[0] = 0.01
            vectors.append(values)
        return vectors
    url = os.getenv("EMBEDDING_BASE_URL", OLLAMA + "/v1").rstrip("/")
    key = os.getenv("EMBEDDING_API_KEY", os.getenv("LLM_API_KEY", "local"))
    response = await client.post(url + "/embeddings", headers={"Authorization": "Bearer " + key},
                                 json={"model": CONFIG["embedding"], "input": texts}, timeout=120)
    response.raise_for_status()
    rows = sorted(response.json()["data"], key=lambda row: row["index"])
    if [row["index"] for row in rows] != list(range(len(texts))):
        raise ValueError("Incomplete embedding batch")
    return [row["embedding"] for row in rows]


async def seed(db, client, documents, mock=False):
    fingerprint = digest([CONFIG["index_version"], CONFIG["embedding"], mock, documents])
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(137781)")
        row = await (await db.execute("SELECT corpus FROM index_meta WHERE id=1")).fetchone()
        if row and row["corpus"] == fingerprint:
            return fingerprint
        rows = []
        for doc in documents:
            if doc["scope"] != "public" or doc["status"] != "current":
                continue
            for i, chunk in enumerate(textwrap.wrap(doc["text"], CONFIG["chunk_chars"]), 1):
                rows.append((doc["document_id"], doc["version"], i, doc["title"], chunk,
                             doc["scope"], doc["tenant_id"], doc["status"], doc["source_kind"]))
        vectors = []
        for offset in range(0, len(rows), 8):
            vectors.extend(await embed(client, [r[3] + " " + r[4] for r in rows[offset:offset+8]], mock))
        await db.execute("DELETE FROM knowledge_chunks")
        async with db.cursor() as cur:
            await cur.executemany("INSERT INTO knowledge_chunks VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)",
                                  [(*row, str(vector)) for row, vector in zip(rows, vectors, strict=True)])
        await db.execute("""INSERT INTO index_meta VALUES (1,%s)
            ON CONFLICT(id) DO UPDATE SET corpus=EXCLUDED.corpus""", (fingerprint,))
    return fingerprint


async def retrieve(db, vector, query):
    async with db.transaction():
        await db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        meta = await (await db.execute("SELECT corpus FROM index_meta WHERE id=1")).fetchone()
        rows = await (await db.execute("""SELECT document_id,version,chunk_id,title,body,scope,source_kind,
            1-(embedding <=> %s::vector) AS cosine FROM knowledge_chunks
            WHERE status='current' AND scope='public'""",
            (str(vector),))).fetchall()
    code = re.search(r"NOTE-\d+", query, re.I)
    terms = words(query)
    for row in rows:
        exact = bool(code and code[0].upper() in row["body"].upper())
        overlap = len(terms & words(row["title"] + " " + row["body"])) / max(len(terms), 1)
        row["score"] = round(row["cosine"] + 2 * exact + CONFIG["rerank_weight"] * overlap, 6)
    rows.sort(key=lambda row: (-row["score"], row["document_id"], row["chunk_id"]))
    return meta["corpus"] if meta else None, rows[:CONFIG["top_k"]]


async def read_memory(db, vector, ns, user):
    return await (await db.execute("""SELECT key,version,value
        FROM (
            SELECT m.key,m.version,m.value, 1-(v.embedding <=> %s::vector) AS similarity
            FROM memory_index v JOIN memory_facts m USING(ns,owner,key,version)
            WHERE m.ns=%s AND m.owner=%s AND NOT m.deleted
        ) eligible
        ORDER BY similarity DESC, key LIMIT 2""",
        (str(vector), ns, user))).fetchall()
