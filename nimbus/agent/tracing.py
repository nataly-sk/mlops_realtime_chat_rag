import hashlib
import json
import os
import re
from nimbus.config import ROOT

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def scrub(value):
    result = json.dumps(value, ensure_ascii=False)
    for key, secret in os.environ.items():
        if (key.startswith("TOKEN_") or key.endswith("_API_KEY")) and secret:
            result = result.replace(secret, "[redacted]")
    result = re.sub(r"(?i)Bearer [\w.\-]+", "Bearer [redacted]", result)
    result = re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "[email]", result)
    return json.loads(result)


def snapshot():
    return {str(p.relative_to(ROOT)): p.read_text()
            for folder in ("nimbus", "prompts", "conf")
            for p in (ROOT / folder).rglob("*")
            if p.is_file() and p.suffix in {".py", ".sql", ".html", ".txt", ".yaml"}}


CODE = digest(snapshot())
