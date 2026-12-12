"""Work tokens: Ed25519-signed, short-lived, checkable with only the public key."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import security, work_tokens

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)


def _private_pem() -> str:
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def FakeUser(**kw):
    return SimpleNamespace(**kw)


class WorkTokenTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(
            os.environ,
            {"WORK_TOKEN_PRIVATE_KEY": _private_pem(), "JWT_SECRET": "x" * 40},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _decode(self, token, key=None):
        return jwt.decode(
            token,
            key or work_tokens.public_key_pem(),
            algorithms=["EdDSA"],
            audience="vournal-work",
            issuer="vournal-accounts",
            options={"verify_exp": False},
        )

    def test_token_verifies_with_public_key(self):
        user = FakeUser(id="u1", email="a@x.test", emailVerifiedAt=NOW)
        token, exp = work_tokens.create_work_token(user, now=NOW)
        claims = self._decode(token)
        self.assertEqual(claims["sub"], "u1")
        self.assertEqual(claims["email"], "a@x.test")
        self.assertTrue(claims["emailVerified"])
        self.assertEqual(claims["exp"] - claims["iat"], 300)
        self.assertEqual(exp, NOW + timedelta(seconds=300))
        self.assertTrue(claims["jti"])

    def test_jti_is_unique(self):
        user = FakeUser(id="u1", email="a@x.test", emailVerifiedAt=NOW)
        a, _ = work_tokens.create_work_token(user, now=NOW)
        b, _ = work_tokens.create_work_token(user, now=NOW)
        self.assertNotEqual(self._decode(a)["jti"], self._decode(b)["jti"])

    def test_other_key_fails(self):
        user = FakeUser(id="u1", email="a@x.test", emailVerifiedAt=NOW)
        token, _ = work_tokens.create_work_token(user, now=NOW)
        other = Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        with self.assertRaises(jwt.InvalidSignatureError):
            self._decode(token, other)

    def test_access_token_is_not_a_work_token(self):
        access = security.create_access_token("u1")
        with self.assertRaises(jwt.PyJWTError):
            jwt.decode(access, work_tokens.public_key_pem(), algorithms=["EdDSA"])

    def test_missing_key_raises(self):
        with patch.dict(os.environ):
            os.environ.pop("WORK_TOKEN_PRIVATE_KEY")
            with self.assertRaises(RuntimeError):
                work_tokens.public_key_pem()

    def test_non_ed25519_key_raises(self):
        from cryptography.hazmat.primitives.asymmetric import ec

        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        with patch.dict(os.environ, {"WORK_TOKEN_PRIVATE_KEY": pem}):
            with self.assertRaises(RuntimeError):
                work_tokens.public_key_pem()

    def test_unverified_email_claim_false(self):
        user = FakeUser(id="u1", email="a@x.test", emailVerifiedAt=None)
        token, _ = work_tokens.create_work_token(user, now=NOW)
        self.assertIs(self._decode(token)["emailVerified"], False)


if __name__ == "__main__":
    unittest.main()
