import secrets
from pathlib import Path

path = Path(".env")
if not path.exists():
    with path.open("x") as f:
        path.chmod(0o600)
        f.write(f"TOKEN_GATEWAY=sk-{secrets.token_urlsafe(32)}\n")
        for name in ("ALICE", "ANTON", "OLGA", "BORIS", "ADMIN"):
            f.write(f"TOKEN_{name}={secrets.token_urlsafe(32)}\n")
