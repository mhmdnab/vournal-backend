"""work.vournal.app signs in with vournal accounts, in its own cookies, and trades
that session for a short work token. vournal life's sign-in is untouched
(test_web_auth runs alongside this module).

Run only through the guarded runner (frontend-mobile-app):
    ../voice-journal-backend/.venv/bin/python scripts/dev/isolated_backend.py check \
        vournal_os.test_work_auth vournal_os.test_web_auth
"""

import os
import unittest
import uuid
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PASSWORD = "work-passphrase-1"
WORK_CSRF = {"X-Requested-With": "vournal-work"}
LIFE_CSRF = {"X-Requested-With": "life-os"}


def _cookie(response: httpx.Response, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header
    raise AssertionError(f"no {name} cookie in {response.headers.get_list('set-cookie')}")


def _private_pem() -> str:
    return (
        Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


class WorkAuth(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app import security
        from app.db import db
        from app.main import app
        from app.rate_limit import limiter

        self.db = db
        self.security = security
        self.app = app
        await db.connect()  # each test has its own event loop
        limiter.reset()
        self.emails: list[str] = []
        self.codes: list[str] = []
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://work.test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        if self.emails:
            await self.db.user.delete_many(where={"email": {"in": self.emails}})
        await self.db.disconnect()

    def _new_email(self) -> str:
        email = f"work-{uuid.uuid4().hex}@example.test"
        self.emails.append(email)
        return email

    async def _user(self, **data):
        fields = {"email": self._new_email(), "passwordHash": self.security.hash_password(PASSWORD)}
        fields.update(data)
        return await self.db.user.create(data=fields)

    async def _capture(self, to, code, note=None):
        self.codes.append(code)
        return True

    async def _work_login(self, user) -> httpx.Response:
        response = await self.client.post(
            "/api/work-auth/login", json={"email": user.email, "password": PASSWORD}, headers=WORK_CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response

    async def test_work_signup_marks_work_only(self):
        email = self._new_email()
        with patch("app.email.send_verification_code", self._capture):
            started = await self.client.post(
                "/api/work-auth/register", json={"email": email, "password": PASSWORD}, headers=WORK_CSRF
            )
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(started.json()["step"], "verify_email")
        r = await self.client.post(
            "/api/work-auth/register/verify",
            json={"challengeToken": started.json()["challengeToken"], "code": self.codes[-1]},
            headers=WORK_CSRF,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["user"]["email"], email)

        user = await self.db.user.find_unique(where={"email": email})
        self.assertEqual(user.signupSource, "work")
        self.assertIsNone(user.personalUsedAt)
        self.assertIn("path=/api/work-auth", _cookie(r, "work_rt").lower())
        self.assertIn("path=/", _cookie(r, "work_at").lower())
        self.assertNotIn("life_at", r.headers.get("set-cookie", ""))
        self.assertNotIn("life_rt", r.headers.get("set-cookie", ""))
        tokens = await self.db.refreshtoken.find_many(where={"userId": user.id})
        self.assertEqual([t.audience for t in tokens], ["work"])

    async def _sign_up(self, prefix: str, headers: dict) -> str:
        email = self._new_email()
        with patch("app.email.send_verification_code", self._capture):
            started = await self.client.post(
                f"/api/{prefix}/register", json={"email": email, "password": PASSWORD}, headers=headers
            )
        self.assertEqual(started.status_code, 200, started.text)
        verified = await self.client.post(
            f"/api/{prefix}/register/verify",
            json={"challengeToken": started.json()["challengeToken"], "code": self.codes[-1]},
            headers=headers,
        )
        self.assertEqual(verified.status_code, 200, verified.text)
        return email

    async def test_work_sign_up_never_starts_the_plus_trial(self):
        # The free months are vournal Plus's, the personal product's: a work login must
        # not spend the person's one claim on them. Life's sign-up still starts them.
        from datetime import datetime, timedelta, timezone

        when = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with patch.dict(os.environ, {"PLUS_TRIAL_FROM": when}):
            work_email = await self._sign_up("work-auth", WORK_CSRF)
            life_email = await self._sign_up("auth", LIFE_CSRF)
        work = await self.db.user.find_unique(where={"email": work_email})
        self.assertIsNotNone(work.emailVerifiedAt)
        self.assertIsNone(work.trialEndsAt)
        self.assertIsNone(work.planSource)
        life = await self.db.user.find_unique(where={"email": life_email})
        self.assertIsNotNone(life.trialEndsAt)
        self.assertEqual(life.planSource, "trial")

    async def test_work_sign_up_over_an_unfinished_one_is_a_work_sign_up(self):
        # Started in vournal life, never finished, then signed up again on work: the
        # account is the work one now, or a link would never close it.
        email = self._new_email()
        with patch("app.email.send_verification_code", self._capture):
            life = await self.client.post(
                "/api/auth/register", json={"email": email, "password": PASSWORD}, headers=LIFE_CSRF
            )
            work = await self.client.post(
                "/api/work-auth/register", json={"email": email, "password": PASSWORD}, headers=WORK_CSRF
            )
        self.assertEqual((life.status_code, work.status_code), (200, 200), work.text)
        user = await self.db.user.find_unique(where={"email": email})
        self.assertEqual(user.signupSource, "work")

    async def test_life_login_marks_personal_use(self):
        user = await self._user()
        self.assertEqual(user.signupSource, "app")
        self.assertIsNone(user.personalUsedAt)
        response = await self.client.post(
            "/api/auth/login", json={"email": user.email, "password": PASSWORD}, headers=LIFE_CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        stored = await self.db.user.find_unique(where={"id": user.id})
        self.assertIsNotNone(stored.personalUsedAt)
        tokens = await self.db.refreshtoken.find_many(where={"userId": user.id})
        self.assertEqual([t.audience for t in tokens], ["personal"])

    async def test_work_refresh_keeps_audience(self):
        user = await self._user()
        await self._work_login(user)
        old = self.client.cookies.get("work_rt")
        rotated = await self.client.post("/api/work-auth/refresh", headers=WORK_CSRF)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(rotated.json(), {"ok": True})
        new = self.client.cookies.get("work_rt")
        self.assertNotEqual(new, old)
        fresh = await self.db.refreshtoken.find_unique(
            where={"tokenHash": self.security.hash_refresh_token(new)}
        )
        self.assertEqual(fresh.audience, "work")
        stored = await self.db.user.find_unique(where={"id": user.id})
        self.assertIsNone(stored.personalUsedAt)

    async def test_token_endpoint(self):
        from app import work_tokens

        user = await self._user()
        await self._work_login(user)
        with patch.dict(os.environ, {"WORK_TOKEN_PRIVATE_KEY": _private_pem()}):
            response = await self.client.post("/api/work-auth/token", headers=WORK_CSRF)
            public = work_tokens.public_key_pem()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"token", "expiresAt"})
        claims = jwt.decode(
            body["token"], public, algorithms=["EdDSA"], audience="vournal-work", issuer="vournal-accounts"
        )
        self.assertEqual(claims["sub"], user.id)
        self.assertEqual(claims["email"], user.email)
        self.assertIsInstance(body["expiresAt"], str)

    async def test_token_endpoint_takes_an_app_bearer_token(self):
        from app import work_tokens
        from app.auth import _issue_tokens

        user = await self._user()
        app_tokens = await _issue_tokens(user.id)
        with patch.dict(os.environ, {"WORK_TOKEN_PRIVATE_KEY": _private_pem()}):
            response = await self.client.post(
                "/api/work-auth/token", headers={"Authorization": f"Bearer {app_tokens.accessToken}"}
            )
            public = work_tokens.public_key_pem()
        self.assertEqual(response.status_code, 200, response.text)
        claims = jwt.decode(
            response.json()["token"], public, algorithms=["EdDSA"], audience="vournal-work"
        )
        self.assertEqual(claims["sub"], user.id)

    def _claims(self, token: str) -> dict:
        return jwt.decode(token, options={"verify_signature": False})

    async def test_work_session_token_never_opens_personal_routes(self):
        user = await self._user()
        signed_in = await self._work_login(user)
        token = signed_in.cookies.get("work_at")
        self.assertEqual(self._claims(token).get("use"), "work")
        bearer = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://work.test") as bare:
            self.assertEqual((await bare.get("/auth/me", headers=bearer)).status_code, 401)
            self.assertEqual((await bare.get("/api/auth/me", headers=bearer)).status_code, 401)
            self.assertEqual((await bare.get("/api/auth/me", cookies={"life_at": token})).status_code, 401)
            self.assertEqual((await bare.get("/api/work-auth/me", headers=bearer)).status_code, 200)
            with patch.dict(os.environ, {"WORK_TOKEN_PRIVATE_KEY": _private_pem()}):
                minted = await bare.post("/api/work-auth/token", headers=bearer)
        self.assertEqual(minted.status_code, 200, minted.text)
        stored = await self.db.user.find_unique(where={"id": user.id})
        self.assertIsNone(stored.personalUsedAt)

    async def test_app_token_still_opens_personal_and_work_routes(self):
        from app.auth import _issue_tokens

        user = await self._user()
        app_token = (await _issue_tokens(user.id)).accessToken
        self.assertNotIn("use", self._claims(app_token))
        bearer = {"Authorization": f"Bearer {app_token}"}
        self.assertEqual((await self.client.get("/auth/me", headers=bearer)).status_code, 200)
        self.assertEqual((await self.client.get("/api/auth/me", headers=bearer)).status_code, 200)
        self.assertEqual((await self.client.get("/api/work-auth/me", headers=bearer)).status_code, 200)

    async def test_work_refresh_keeps_the_work_tag(self):
        user = await self._user()
        await self._work_login(user)
        rotated = await self.client.post("/api/work-auth/refresh", headers=WORK_CSRF)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(self._claims(rotated.cookies.get("work_at")).get("use"), "work")

    async def test_work_refresh_token_through_the_app_stays_work(self):
        # The app's POST /auth/refresh mints what the stored token was for: still work,
        # so it opens nothing personal.
        user = await self._user()
        await self._work_login(user)
        rotated = await self.client.post("/auth/refresh", json={"refreshToken": self.client.cookies.get("work_rt")})
        self.assertEqual(rotated.status_code, 200, rotated.text)
        access = rotated.json()["accessToken"]
        self.assertEqual(self._claims(access).get("use"), "work")
        me = await self.client.get("/auth/me", headers={"Authorization": f"Bearer {access}"})
        self.assertEqual(me.status_code, 401, me.text)

    async def test_token_endpoint_needs_session(self):
        response = await self.client.post("/api/work-auth/token", headers=WORK_CSRF)
        self.assertEqual(response.status_code, 401, response.text)

    async def test_token_endpoint_ignores_the_life_cookie(self):
        user = await self._user()
        life = await self.client.post(
            "/api/auth/login", json={"email": user.email, "password": PASSWORD}, headers=LIFE_CSRF
        )
        self.assertEqual(life.status_code, 200, life.text)
        response = await self.client.post("/api/work-auth/token", headers=WORK_CSRF)
        self.assertEqual(response.status_code, 401, response.text)

    async def test_token_endpoint_needs_csrf_header(self):
        user = await self._user()
        await self._work_login(user)
        response = await self.client.post("/api/work-auth/token")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["message"], "Missing or invalid X-Requested-With header")

    async def test_work_logout_clears_only_work_cookies(self):
        user = await self._user()
        await self._work_login(user)
        out = await self.client.post("/api/work-auth/logout", headers=WORK_CSRF)
        self.assertEqual(out.status_code, 200, out.text)
        cleared = {h.split("=", 1)[0] for h in out.headers.get_list("set-cookie") if "max-age=0" in h.lower()}
        self.assertEqual(cleared, {"work_at", "work_rt"})
        self.assertEqual((await self.client.get("/api/work-auth/me")).status_code, 401)

    # --- M1: the work copy answers with a slim user and makes no vournal life rows --------

    async def test_work_sign_in_and_me_are_slim_and_make_no_life_rows(self):
        user = await self._user()
        signed_in = await self._work_login(user)
        self.assertEqual(signed_in.json(), {"user": {"email": user.email, "emailVerified": False}})
        me = await self.client.get("/api/work-auth/me")
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json(), {"user": {"email": user.email, "emailVerified": False}})
        self.assertIsNone(await self.db.usersettings.find_unique(where={"userId": user.id}))

    # --- R35: an app account that never confirmed its email confirms it for work --------

    async def _legacy_user(self):
        # From app builds before the code step: signs in with no code, email never confirmed.
        user = await self._user(emailConfirmRequired=False)
        self.assertIsNone(user.emailVerifiedAt)
        return user

    async def test_legacy_account_confirms_its_email_for_work(self):
        from datetime import datetime, timedelta, timezone

        user = await self._legacy_user()
        await self._work_login(user)
        when = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with patch("app.email.send_verification_code", self._capture), patch.dict(
            os.environ, {"PLUS_TRIAL_FROM": when}
        ):
            sent = await self.client.post("/api/work-auth/email/send-code", headers=WORK_CSRF)
            self.assertEqual(sent.status_code, 200, sent.text)
            self.assertEqual(sent.json(), {"ok": True, "alreadyConfirmed": False})
            self.assertEqual(len(self.codes), 1)
            wrong = "000000" if self.codes[-1] != "000000" else "111111"
            bad = await self.client.post("/api/work-auth/email/confirm", json={"code": wrong}, headers=WORK_CSRF)
            self.assertEqual(bad.status_code, 400, bad.text)
            ok = await self.client.post(
                "/api/work-auth/email/confirm", json={"code": self.codes[-1]}, headers=WORK_CSRF
            )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), {"user": {"email": user.email, "emailVerified": True}})
        stored = await self.db.user.find_unique(where={"id": user.id})
        self.assertIsNotNone(stored.emailVerifiedAt)
        self.assertIsNone(stored.personalUsedAt)  # confirming for work is not using vournal life
        self.assertIsNone(stored.trialEndsAt)  # and never starts the Plus free months
        self.assertIsNone(stored.planSource)
        self.assertIsNone(await self.db.usersettings.find_unique(where={"userId": user.id}))
        with patch.dict(os.environ, {"WORK_TOKEN_PRIVATE_KEY": _private_pem()}):
            minted = await self.client.post("/api/work-auth/token", headers=WORK_CSRF)
        self.assertEqual(minted.status_code, 200, minted.text)
        self.assertIs(self._claims(minted.json()["token"])["emailVerified"], True)

    async def test_send_code_for_a_confirmed_account_sends_nothing(self):
        from datetime import datetime, timezone

        user = await self._user(emailVerifiedAt=datetime.now(timezone.utc))
        await self._work_login(user)
        with patch("app.email.send_verification_code", self._capture):
            sent = await self.client.post("/api/work-auth/email/send-code", headers=WORK_CSRF)
        self.assertEqual(sent.json(), {"ok": True, "alreadyConfirmed": True})
        self.assertEqual(self.codes, [])

    async def test_email_routes_need_a_work_session_and_the_csrf_header(self):
        self.assertEqual(
            (await self.client.post("/api/work-auth/email/send-code", headers=WORK_CSRF)).status_code, 401
        )
        self.assertEqual(
            (await self.client.post("/api/work-auth/email/confirm", json={"code": "1"}, headers=WORK_CSRF)).status_code,
            401,
        )
        user = await self._legacy_user()
        await self._work_login(user)
        self.assertEqual((await self.client.post("/api/work-auth/email/send-code")).status_code, 403)
        self.assertEqual((await self.client.post("/api/work-auth/email/confirm", json={"code": "1"})).status_code, 403)

    async def test_send_code_is_limited_to_three_an_hour(self):
        user = await self._legacy_user()
        await self._work_login(user)
        with patch("app.email.send_verification_code", self._capture):
            codes = [
                (await self.client.post("/api/work-auth/email/send-code", headers=WORK_CSRF)).status_code
                for _ in range(4)
            ]
        self.assertEqual(codes, [200, 200, 200, 429])

    async def test_confirm_has_its_own_twenty_per_fifteen_minutes(self):
        from app.auth import _issue_tokens

        user = await self._legacy_user()
        await self._work_login(user)
        tries = [
            (await self.client.post("/api/work-auth/email/confirm", json={"code": "x"}, headers=WORK_CSRF)).status_code
            for _ in range(21)
        ]
        self.assertEqual(tries[:20], [400] * 20)
        self.assertEqual(tries[20], 429)
        # The app's own /auth/email/confirm keeps its own limit (a separate slowapi name).
        bearer = {"Authorization": f"Bearer {(await _issue_tokens(user.id)).accessToken}"}
        app_try = await self.client.post("/auth/email/confirm", json={"code": "x"}, headers=bearer)
        self.assertEqual(app_try.status_code, 400, app_try.text)

    # --- M5: another tab's fresh token counts only within the same audience -------------

    async def test_a_spent_work_token_is_not_excused_by_a_fresh_personal_one(self):
        user = await self._user()
        await self._work_login(user)
        spent = self.client.cookies.get("work_rt")
        out = await self.client.post("/api/work-auth/logout", headers=WORK_CSRF)  # revokes it, issues nothing
        self.assertEqual(out.status_code, 200, out.text)
        life = await self.client.post(
            "/api/auth/login", json={"email": user.email, "password": PASSWORD}, headers=LIFE_CSRF
        )
        self.assertEqual(life.status_code, 200, life.text)  # a fresh personal token, same generation
        replay = await self.client.post(
            "/api/work-auth/refresh", headers=WORK_CSRF, cookies={"work_rt": spent}
        )
        self.assertEqual(replay.status_code, 401, replay.text)

    async def test_a_work_token_spent_by_another_work_tab_is_still_excused(self):
        user = await self._user()
        await self._work_login(user)
        spent = self.client.cookies.get("work_rt")
        rotated = await self.client.post("/api/work-auth/refresh", headers=WORK_CSRF)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        replay = await self.client.post(
            "/api/work-auth/refresh", headers=WORK_CSRF, cookies={"work_rt": spent}
        )
        self.assertEqual((replay.status_code, replay.json()), (200, {"ok": True}))


if __name__ == "__main__":
    unittest.main()
