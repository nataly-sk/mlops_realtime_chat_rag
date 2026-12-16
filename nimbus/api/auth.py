import json
import os
import secrets
from fastapi import HTTPException
from nimbus.config import ROOT, CONFIG

STATE = json.loads((ROOT / CONFIG["state"]).read_text())
IDENTITIES = {row["user_id"]: row for row in STATE["identities"]}

def authenticate(header):
    scheme, _, supplied = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not supplied:
        raise HTTPException(401, "Требуется Bearer-токен")
    for username, identity in IDENTITIES.items():
        token = os.getenv("TOKEN_" + username.upper())
        if token and secrets.compare_digest(supplied.encode(), token.encode()):
            return identity
    raise HTTPException(401, "Требуется токен тестового пользователя")
