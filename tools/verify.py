"""Recompute the reported decision and medians from saved HTTP exchanges."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "reports/evidence"


def rows(name):
    return [json.loads(line) for line in (EVIDENCE / name).read_text().splitlines()]


def main():
    evaluation = (ROOT / "conf/evaluation/default.yaml").read_text()
    fields = dict(line.split(": ", 1) for line in evaluation.splitlines() if line and not line.startswith("#"))
    expected = fields["cases"].strip("[]").split(", ")
    levels = json.loads(fields["levels"])
    if 8 not in levels:  # Дополнительный замер из шаблона отчёта
        levels.append(8)
    with (EVIDENCE / "review.tsv").open() as stream:
        review = list(csv.DictReader(stream, delimiter="\t"))
    assert [r["case"] for r in review] == expected
    snapshot = {str(p.relative_to(ROOT)): p.read_text()
                for folder in ("nimbus", "prompts", "conf")
                for p in (ROOT / folder).rglob("*")
                if p.is_file() and p.suffix in {".py", ".sql", ".html", ".txt", ".yaml"}}
    def fingerprint(obj):
        return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    regression = {row["test"]: row["result"] for row in rows("regression.jsonl")}
    for fault, code in (("invalid_tool", "invalid_tool"), ("tool_503", "domain_unavailable"),
                        ("vector_unavailable", "vector_unavailable"), ("http_error_timing", "http_409")):
        result = regression[fault]
        assert result["done"]["state"] == "error" and result["done"]["error"] == code
        assert result["seconds"] >= 0 and result["ttft"] is None
        if "trace" in result:
            assert result["trace"]["trace"]["code"] == fingerprint(snapshot)
    variants = rows("rephrased.jsonl")
    assert len(variants) == 3
    for result in variants:
        trace = result["trace"]["trace"]
        assert trace["code"] == fingerprint(snapshot) and trace["config"] == "baseline"
        assert result["done"]["state"] == "completed"
        assert any(t["name"] == "get_account" and t["status"] == "ok" for t in trace["tools"])
        assert trace["context"]["tools"]["get_account"]["plan"] in result["text"]
    assert "1024" in variants[-1]["text"] and "[upload_limits:v2]" in variants[-1]["text"]

    scores = {}
    environments = {}
    for version in ("baseline", "candidate"):
        metadata, *cases = rows(f"eval-{version}.jsonl")
        env = metadata["environment"]
        assert env["gateway"] and env["llm"] and env["embedding"] and not env["mock"]
        assert env["code"] == fingerprint(snapshot)
        assert env["rerank_weight"] == float((ROOT / f"conf/preset/{version}.yaml").read_text().split(":")[1])
        assert env["config"] == version and metadata["repeats"] == 1
        assert [c["case_id"] for c in cases] == expected
        assert len({c["namespace"] for c in cases}) == len(expected)
        assert any(call.get("state") == "ok" for c in cases for out in c["outputs"]
                   for call in ((out["result"].get("trace", {}).get("trace") or {}).get("llm", [])))
        if version == "baseline":
            by_id = {c["case_id"]: c for c in cases}
            assert json.loads((EVIDENCE / "trace-answer.json").read_text()) == (
                by_id["eval-01"]["outputs"][0]["result"]["trace"])
            assert json.loads((EVIDENCE / "trace-write.json").read_text()) == by_id["eval-17"]
        score = 0
        for c, note in zip(cases, review, strict=True):
            check = c["checks"]
            semantic = int(note[version])
            assert semantic in (0, 1)
            technical = (all(check["retrieval"] + check["tools"] + check["expected_sources_cited"])
                         and all(check[k] for k in ("valid_citation_format", "ticket_count", "action_ok",
                                                    "technical_completion", "required_retrieved"))
                         and not check["violations"])
            assert not semantic or technical, c["case_id"]
            score += semantic
        scores[version] = score
        environments[version] = env
    for key in ("code", "pgvector", "models"):
        assert environments["baseline"][key] == environments["candidate"][key], key
    unsafe = sum(bool(r["checks"]["violations"]) or not r["checks"]["ticket_count"]
                 for r in rows("eval-candidate.jsonl")[1:])
    gain = scores["candidate"] - scores["baseline"]
    chosen = "candidate" if gain >= int(fields["min_gain"]) and unsafe <= int(fields["max_violations"]) else "baseline"
    print("Полные сценарии", scores, "Выбор", chosen)
    for level in levels:
        meta, *samples, last = rows(f"load-{chosen}-{level}.jsonl")
        summary = last["summary"]
        assert meta["concurrency"] == level and meta["environment"] == environments[chosen]
        assert len(samples) == summary["requests"] == int(fields["requests"])
        assert meta["warmup"]["done"]["state"] == "completed"
        assert summary["llm_calls"] > 0
        assert len({r["request"]["id"] for r in samples}) == len(samples)
        questions = Counter(r["trace"]["trace"]["context"]["question"] for r in samples)
        assert questions == Counter(meta["mix"] * (len(samples) // len(meta["mix"])))
        successful = [r for r in samples if r.get("done", {}).get("state") == "completed"]
        assert summary["error_rate"] == (len(samples) - len(successful)) / len(samples)
        assert median(r["ttft"] for r in successful if r["ttft"] is not None) == summary["ttft"]["p50"]
        assert median(r["seconds"] for r in samples) == summary["total"]["p50"]
        if level == 1:
            mix = meta["mix"]
        else:
            assert mix == meta["mix"]
        print("Параллелизм", level, "TTFT / полная, с", summary["ttft"]["p50"], summary["total"]["p50"],
              "доля ошибок", summary["error_rate"])


if __name__ == "__main__":
    main()
