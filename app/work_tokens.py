"""Work tokens: short-lived Ed25519-signed JWTs for the separate work service.

The work service verifies them with the public key only, so it can check who
someone is but can never mint a token. Config is read lazily (see security.py).
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dotenv import load_dotenv

load_dotenv()

ISSUER = "vournal-accounts"
AUDIENCE = "vournal-work"
_TTL = timedelta(seconds=300)


def _private_key() -> Ed25519PrivateKey:
    pem = os.environ.get("WORK_TOKEN_PRIVATE_KEY", "").strip()
    if not pem:
        raise RuntimeError(
            "WORK_TOKEN_PRIVATE_KEY is missing. Generate one with "
            "scripts/generate_work_keys.py (see .env.example)."
        )
    try:
        key = serialization.load_pem_private_key(
            pem.replace("\\n", "\n").encode(), password=None
        )
    except (ValueError, TypeError) as exc:
        raise RuntimeError("WORK_TOKEN_PRIVATE_KEY is not a valid PEM key.") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("WORK_TOKEN_PRIVATE_KEY must be an Ed25519 key.")
    return key


def public_key_pem() -> str:
    return (
        _private_key()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )


def create_work_token(user, now: Optional[datetime] = None) -> tuple[str, datetime]:
    now = now or datetime.now(timezone.utc)
    exp = now + _TTL
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": user.id,
        "email": user.email,
        "emailVerified": user.emailVerifiedAt is not None,
        "iat": now,
        "exp": exp,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, _private_key(), algorithm="EdDSA"), exp
