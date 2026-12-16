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

GATEWAY = "http://litellm:4000/v1"
MOCK = os.getenv("MOCK") == "1"
PROMPT = (ROOT / "prompts/final.txt").read_text()
PLANNER = (ROOT / "prompts/agent.txt").read_text()
EVIDENCE_PROMPT = (ROOT / "prompts/sources.txt").read_text()

def mock_answer(context):
    if context["tools"]:
        return json.dumps(context["tools"], ensure_ascii=False)
    if context["memory"]:
        return context["memory"][0]["value"]
    if context["documents"]:
        doc = context["documents"][0]
        return f'{doc["body"]} [{doc["document_id"]}:v{doc["version"]}]'
    return "В доступных данных нет сведений."


async def llm(http, context, trace, fault, *, select_sources=False, planning=False):
    client = http
    options = {k: CONFIG[k] for k in ("num_ctx", "num_predict", "temperature", "seed")}
    if select_sources or planning:
        options["num_predict"] = min(80, options["num_predict"])
    streamed = False
    for attempt in range(1, 3):
        record = dict(attempt=attempt, model=CONFIG["model"], options=options,
                      prompt=CONFIG["prompt_version"], purpose="plan" if planning else "source_selection" if select_sources else "generation",
                      cost=None, cost_reason="local_compute")
        trace["llm"].append(record)
        started = time.monotonic()
        try:
            if fault == "provider_timeout" and attempt == 1:
                raise httpx.ReadTimeout("fixture")
            if fault in ("provider_429", "provider_5xx") and attempt == 1:
                response = httpx.Response(429 if fault.endswith("429") else 503,
                                          request=httpx.Request("POST", GATEWAY))
                response.raise_for_status()
            if fault == "deadline":
                await asyncio.sleep(CONFIG["deadline_s"] + 1)
            if MOCK or fault == "disconnect":
                record["ttft"] = time.monotonic() - started
                yield mock_answer(context)
                if fault == "disconnect":
                    await asyncio.sleep(30)
                record["state"] = "ok"
                return
            prompt = PLANNER if planning else EVIDENCE_PROMPT if select_sources else PROMPT
            payload = {"model": CONFIG["chat_alias"], "stream": True,
                       "stream_options": {"include_usage": True},
                       "max_tokens": options["num_predict"], "temperature": options["temperature"],
                       "seed": options["seed"],
                       "messages": [{"role": "system", "content": prompt},
                                    {"role": "user", "content": json.dumps(context, ensure_ascii=False)}]}
            if planning or select_sources:
                payload["response_format"] = {"type": "json_object"}
            headers = {"Authorization": "Bearer " + os.environ["TOKEN_GATEWAY"]}
            async with client.stream("POST", GATEWAY + "/chat/completions", json=payload,
                                     headers=headers, timeout=CONFIG["llm_timeout_s"]) as response:
                response.raise_for_status()
                done = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    item = json.loads(data)
                    if item.get("error"):
                        raise httpx.ReadError("gateway_generation_error")
                    usage = item.get("usage")
                    if usage:
                        record.update(input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"))
                    for choice in item.get("choices", []):
                        text = choice["delta"].get("content")
                        if text:
                            if text.strip():
                                record.setdefault("ttft", time.monotonic() - started)
                            streamed = True
                            yield text
                if not done:
                    raise httpx.ReadError("incomplete provider response")
            record["state"] = "ok"
            return
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            record.update(state="error", error=type(exc).__name__, http_status=status)
            if streamed or attempt == 2 or status and status not in (429, 500, 502, 503, 504):
                raise
            await asyncio.sleep(0.3)
        finally:
            record.setdefault("state", "interrupted")
            record["seconds"] = time.monotonic() - started
