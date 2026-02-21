"""
Minimal JWT authentication layer.

Valid senders: GLBX, AFCG, FSDX (carriers) and ADMIN (full access).
Login returns a JWT; every protected endpoint verifies the token via
``get_current_sender``.
"""

from __future__ import annotations

import jwt
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from .settings import settings

VALID_SENDERS = {"GLBX", "AFCG", "FSDX"}

ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = 24

_bearer = HTTPBearer()


def create_token(sender: str) -> str:
    payload = {
        "sub": sender,
        "exp": datetime.utcnow() + timedelta(hours=TOKEN_EXPIRE_HOURS),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def get_current_sender(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
) -> str:
    try:
        payload = jwt.decode(
            credentials.credentials, settings.jwt_secret, algorithms=[ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")
    sender: str | None = payload.get("sub")
    if not sender:
        raise HTTPException(status_code=401, detail="Invalid token")
    return sender
