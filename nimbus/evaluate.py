import asyncio
import json
import math
import time
from statistics import median
from uuid import uuid4

from .client import ROOT, ask, load_cases, run_case, save, main
from .config import CONFIG

async def evaluate(client, args):
    health = (await client.get("/health")).json()
    if health["config"] != args.config or health["mock"] or not health["llm"] or not health["ready"]:
        raise SystemExit("Нужен засеянный стенд с настоящей LLM и выбранной ACTIVE_CONFIG.")
    cases = load_cases(ROOT / "data" / ("cases_" + args.dataset + ".jsonl"))
    if args.dataset == "eval":
        by_id = {c["case_id"]: c for c in cases}
        cases = [by_id[k] for k in CONFIG["cases"]]
    if args.case:
        cases = [case for case in cases if case["case_id"] == args.case]
    path = save("eval-" + args.config, [{"environment": health, "repeats": args.repeats}])
    with path.open("a") as output:
        for repeat in range(1, args.repeats + 1):
            for offset in range(0, len(cases), args.workers):
                results = await asyncio.gather(*(run_case(client, case, repeat)
                                                 for case in cases[offset:offset+args.workers]))
                for result in results:
                    output.write(json.dumps(result, ensure_ascii=False) + "\n")
                    output.flush()
                    print(result["case_id"], repeat, result["checks"], flush=True)


MIX = [
    "Как администратору получить экспорт и сколько действует ссылка?",
    "Сейчас работает загрузка в нашей организации?",
    "Покажи статус обращения T100.",
    "Какие действия доступны читателю и редактору в NimbusDesk?",
    "Какой у нас сейчас тариф?",
]


async def load(client, args):
    environment = (await client.get("/health")).json()
    if environment["config"] != args.config or environment["mock"] or not environment["llm"]:
        raise SystemExit("Нужен запущенный стенд с выбранной моделью и конфигурацией.")
    namespace = "load_" + uuid4().hex
    warmup = await ask(client, MIX[0], ns=namespace, session="warmup")
    semaphore = asyncio.Semaphore(args.concurrency)

    async def job(index):
        async with semaphore:
            return await ask(client, MIX[index % len(MIX)], ns=namespace, session=f"load_{index}")

    path = save(f"load-{args.config}-{args.concurrency}", [
        {"environment": environment, "concurrency": args.concurrency, "warmup": warmup, "mix": MIX}])
    started = time.monotonic()
    elapsed = None
    rows = []
    with path.open("a") as output:
        for task in asyncio.as_completed([job(i) for i in range(args.count or CONFIG["requests"])]):
            row = await task
            rows.append(row)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
        elapsed = time.monotonic()-started
        complete = [r for r in rows if r.get("done", {}).get("state") == "completed"]

        def quantiles(values):
            values = sorted(v for v in values if v is not None)
            return {"p50": median(values) if values else None, "p95": values[math.ceil(len(values)*0.95)-1] if values else None}

        calls = [call for row in rows for call in
                 (row.get("trace", {}).get("trace") or {}).get("llm", [])]
        summary = {"requests": len(rows), "success": len(complete), "errors": len(rows)-len(complete),
                   "error_rate": (len(rows)-len(complete))/len(rows), "llm_calls": len(calls),
                   "input_tokens": sum(call.get("input_tokens") or 0 for call in calls),
                   "output_tokens": sum(call.get("output_tokens") or 0 for call in calls),
                   "seconds": elapsed, "requests_per_s": len(rows)/elapsed,
                   "ttft": quantiles([r.get("ttft") for r in complete]),
                   "total": quantiles([r.get("seconds") for r in rows])}
        output.write(json.dumps({"summary": summary}) + "\n")
        print(summary)



if __name__ == "__main__":
    import sys
    if sys.argv[1:2] not in (["eval"], ["load"]):
        sys.argv.insert(1, "eval")
    asyncio.run(main())
