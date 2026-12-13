"""Linking a work login to another vournal account, closing the work login when it
was only ever used for work, and the ordered feed of account events the work
service reads (design 2026-12-12, "Accounts and work profiles").

Run only through the guarded runner (frontend-mobile-app):
    ../voice-journal-backend/.venv/bin/python scripts/dev/isolated_backend.py check \
        vournal_os.test_work_link
"""

import os
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

PASSWORD = "work-passphrase-1"
OTHER_PASSWORD = "personal-passphrase-2"
WORK_CSRF = {"X-Requested-With": "vournal-work"}
INTERNAL_KEY = "internal-key-for-tests"
SELF_LINK = "That's the account you're signed in with."
BAD_CODE = "Invalid or expired code. After five attempts, sign in again."


def _cookie_value(response: httpx.Response, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header.split(";", 1)[0].split("=", 1)[1]
    raise AssertionError(f"no {name} cookie in {response.headers.get_list('set-cookie')}")


class WorkLink(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app import security
        from app.db import db
        from app.main import app
        from app.rate_limit import limiter

        self.db = db
        self.security = security
        self.app = app
        await db.connect()
        limiter.reset()
        self.emails: list[str] = []
        self.user_ids: list[str] = []
        self.sent: list[tuple[str, str]] = []  # (to, code)
        self.notes: list[str | None] = []
        self.clients: list[httpx.AsyncClient] = []
        self.mail = patch("app.email.send_verification_code", self._capture)
        self.mail.start()

    async def asyncTearDown(self):
        self.mail.stop()
        for client in self.clients:
            await client.aclose()
        if self.emails:
            await self.db.user.delete_many(where={"email": {"in": self.emails}})
        if self.user_ids:
            await self.db.accountevent.delete_many(where={"userId": {"in": self.user_ids}})
        await self.db.disconnect()

    async def _capture(self, to, code, note=None):
        self.sent.append((to, code))
        self.notes.append(note)
        return True

    def _client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://work.test")
        self.clients.append(client)
        return client

    async def _user(self, password: str = PASSWORD, **data):
        email = f"link-{uuid.uuid4().hex}@example.test"
        self.emails.append(email)
        fields = {"email": email, "passwordHash": self.security.hash_password(password)}
        fields.update(data)
        user = await self.db.user.create(data=fields)
        self.user_ids.append(user.id)
        return user

    async def _work_only(self):
        return await self._user(signupSource="work")

    async def _personal(self):
        return await self._user(OTHER_PASSWORD, personalUsedAt=datetime.now(timezone.utc))

    async def _signed_in(self, user) -> httpx.AsyncClient:
        client = self._client()
        response = await client.post(
            "/api/work-auth/login", json={"email": user.email, "password": PASSWORD}, headers=WORK_CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        return client

    async def _start(self, client, email: str, password: str = OTHER_PASSWORD) -> httpx.Response:
        return await client.post(
            "/api/work-auth/link/start", json={"email": email, "password": password}, headers=WORK_CSRF
        )

    async def _verify(self, client, token: str, code: str) -> httpx.Response:
        return await client.post(
            "/api/work-auth/link/verify", json={"challengeToken": token, "code": code}, headers=WORK_CSRF
        )

    async def _events(self, *user_ids):
        rows = await self.db.accountevent.find_many(where={"userId": {"in": list(user_ids)}}, order={"id": "asc"})
        return [(e.kind, e.userId, e.otherUserId) for e in rows]

    def _wrong(self, code: str) -> str:
        return f"{(int(code) + 1) % 1_000_000:06d}"

    async def test_link_closes_empty_work_login(self):
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)

        started = await self._start(client, b.email)
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(started.json()["step"], "work_link")
        to, code = self.sent[-1]
        self.assertEqual(to, a.email)  # the login being linked from: its inbox says yes
        self.assertIn(b.email, self.notes[-1])
        self.assertIn("moves this work login’s workspaces", self.notes[-1])
        self.assertIn("closes this work login", self.notes[-1])
        challenge = await self.db.authchallenge.find_unique(
            where={"tokenHash": self.security.hash_refresh_token(started.json()["challengeToken"])}
        )
        self.assertEqual((challenge.purpose, challenge.userId, challenge.pendingSubject), ("work_link", a.id, b.id))

        verified = await self._verify(client, started.json()["challengeToken"], code)
        self.assertEqual(verified.status_code, 200, verified.text)
        body = verified.json()
        self.assertEqual(body, {"linkedTo": b.email, "closedOld": True})
        self.assertEqual(
            await self._events(a.id, b.id), [("linked", a.id, b.id), ("deleted", a.id, None)]
        )
        self.assertIsNone(await self.db.user.find_unique(where={"id": a.id}))
        self.assertTrue(body["closedOld"])
        decoded = self.security.decode_access_token(_cookie_value(verified, "work_at"), accept_work=True)
        self.assertEqual(decoded[0], b.id)
        # the session is now B's, still a work one: B's personal use is unchanged
        me = await client.get("/api/work-auth/me")
        self.assertEqual(me.json()["user"]["email"], b.email)
        tokens = await self.db.refreshtoken.find_many(where={"userId": b.id})
        self.assertEqual([t.audience for t in tokens], ["work"])

    async def test_link_keeps_account_with_personal_use(self):
        a = await self._user(signupSource="work", personalUsedAt=datetime.now(timezone.utc))
        b = await self._personal()
        client = await self._signed_in(a)
        started = await self._start(client, b.email)
        self.assertEqual(self.sent[-1][0], a.email)
        self.assertNotIn("closes", self.notes[-1])  # nothing is closed: the email doesn't say so
        verified = await self._verify(client, started.json()["challengeToken"], self.sent[-1][1])
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual(verified.json(), {"linkedTo": b.email, "closedOld": False})
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a.id}))
        self.assertEqual(await self._events(a.id, b.id), [("linked", a.id, b.id)])

    async def test_link_keeps_an_app_account(self):
        # made in the app, never signed in there since: not a work login, so never closed
        a = await self._user()
        b = await self._personal()
        client = await self._signed_in(a)
        started = await self._start(client, b.email)
        verified = await self._verify(client, started.json()["challengeToken"], self.sent[-1][1])
        self.assertEqual(verified.json(), {"linkedTo": b.email, "closedOld": False})
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a.id}))

    async def test_wrong_code_five_times(self):
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)
        started = await self._start(client, b.email)
        token, code = started.json()["challengeToken"], self.sent[-1][1]
        for _ in range(5):
            wrong = await self._verify(client, token, self._wrong(code))
            self.assertEqual(wrong.status_code, 400, wrong.text)
            self.assertEqual(wrong.json()["message"], BAD_CODE)
        locked = await self._verify(client, token, code)
        self.assertEqual(locked.status_code, 400, locked.text)
        self.assertEqual(await self._events(a.id, b.id), [])
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a.id}))

    async def test_verify_without_a_code_links_nothing(self):
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)
        token = (await self._start(client, b.email)).json()["challengeToken"]
        for body in ({"challengeToken": token}, {"challengeToken": token, "code": ""}):
            missing = await client.post("/api/work-auth/link/verify", json=body, headers=WORK_CSRF)
            self.assertEqual(missing.status_code, 400, missing.text)
        self.assertEqual(await self._events(a.id, b.id), [])
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a.id}))

    async def test_a_stolen_session_can_start_but_not_finish(self):
        # Someone with only A's cookie (a shared computer, XSS) and their own account B:
        # the code goes to A's inbox, never to them, so A's work stays put and A stays open.
        a = await self._work_only()
        b = await self._personal()
        thief = await self._signed_in(a)
        started = await self._start(thief, b.email)
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual([to for to, _ in self.sent], [a.email])
        token, code = started.json()["challengeToken"], self.sent[-1][1]
        guess = await self._verify(thief, token, self._wrong(code))
        self.assertEqual(guess.status_code, 400, guess.text)
        self.assertEqual(await self._events(a.id, b.id), [])
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a.id}))
        self.assertEqual((await thief.get("/api/work-auth/me")).json()["user"]["email"], a.email)

    async def test_link_routes_need_the_csrf_header(self):
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)
        start = await client.post("/api/work-auth/link/start", json={"email": b.email, "password": OTHER_PASSWORD})
        verify = await client.post("/api/work-auth/link/verify", json={"challengeToken": "t", "code": "123456"})
        for response in (start, verify):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["message"], "Missing or invalid X-Requested-With header")
        self.assertEqual(self.sent, [])

    async def test_challenge_bound_to_starter(self):
        # a code sent for A1 can't be used by A2, even with A1's challenge and code
        a1 = await self._work_only()
        a2 = await self._work_only()
        b = await self._personal()
        first = await self._signed_in(a1)
        started = await self._start(first, b.email)
        token, code = started.json()["challengeToken"], self.sent[-1][1]

        second = await self._signed_in(a2)
        stolen = await self._verify(second, token, code)
        self.assertEqual(stolen.status_code, 400, stolen.text)
        self.assertEqual(stolen.json()["message"], BAD_CODE)
        self.assertEqual(await self._events(a1.id, a2.id, b.id), [])
        self.assertIsNotNone(await self.db.user.find_unique(where={"id": a2.id}))
        # the other login's try neither spent the code nor counted against it
        mine = await self._verify(first, token, code)
        self.assertEqual(mine.status_code, 200, mine.text)

    async def test_link_to_self(self):
        a = await self._work_only()
        client = await self._signed_in(a)
        response = await self._start(client, a.email, PASSWORD)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["message"], SELF_LINK)
        self.assertEqual(self.sent, [])

    async def test_link_start_one_answer_for_bad_sign_ins(self):
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)
        wrong_password = await self._start(client, b.email, "not-the-password")
        unknown = await self._start(client, f"nobody-{uuid.uuid4().hex}@example.test")
        self.assertEqual(wrong_password.status_code, 401, wrong_password.text)
        self.assertEqual(unknown.status_code, 401, unknown.text)
        self.assertEqual(wrong_password.json(), unknown.json())
        self.assertEqual(self.sent, [])

    async def test_link_start_refuses_an_unconfirmed_sign_up(self):
        """The login asks an unconfirmed sign-up for its code first; linking mustn't skip that and
        hand out a session for an address nobody proved (security audit, Task 18)."""
        a = await self._work_only()
        b = await self._user(OTHER_PASSWORD, emailConfirmRequired=True)
        client = await self._signed_in(a)
        response = await self._start(client, b.email)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["message"], "Finish signing up with that account first.")
        self.assertEqual(self.sent, [])
        self.assertEqual(await self._events(a.id, b.id), [])

    async def test_link_start_needs_a_work_session(self):
        b = await self._personal()
        response = await self._start(self._client(), b.email)
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.sent, [])

    async def test_link_start_with_a_provider_sign_in(self):
        from app.oauth import APPLE_ISSUER, VerifiedIdentity

        a = await self._work_only()
        b = await self._user(passwordHash=None)
        subject = f"sub-{uuid.uuid4().hex}"
        await self.db.externalidentity.create(data={"userId": b.id, "issuer": APPLE_ISSUER, "subject": subject})
        client = await self._signed_in(a)
        known = VerifiedIdentity(APPLE_ISSUER, subject, b.email, True, True)
        with patch("app.oauth.verify_identity", return_value=known):
            started = await client.post(
                "/api/work-auth/link/start",
                json={"provider": "apple", "idToken": "t", "nonce": "n"},
                headers=WORK_CSRF,
            )
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(self.sent[-1][0], a.email)

        # a provider sign-in no account has: the same answer as a wrong password
        stranger = VerifiedIdentity(APPLE_ISSUER, f"sub-{uuid.uuid4().hex}", b.email, True, True)
        with patch("app.oauth.verify_identity", return_value=stranger):
            unknown = await client.post(
                "/api/work-auth/link/start",
                json={"provider": "apple", "idToken": "t", "nonce": "n"},
                headers=WORK_CSRF,
            )
        self.assertEqual(unknown.status_code, 401, unknown.text)
        self.assertEqual(unknown.json()["message"], "Invalid email or password")

    async def test_other_code_steps_refuse_a_link_code(self):
        # The code went to B's inbox: it may only finish the link, never sign in as B.
        a = await self._work_only()
        b = await self._personal()
        client = await self._signed_in(a)
        started = await self._start(client, b.email)
        token, code = started.json()["challengeToken"], self.sent[-1][1]
        app_verify = await client.post("/auth/challenge/verify", json={"challengeToken": token, "code": code})
        self.assertEqual(app_verify.status_code, 400, app_verify.text)
        web_verify = await client.post(
            "/api/work-auth/register/verify", json={"challengeToken": token, "code": code}, headers=WORK_CSRF
        )
        self.assertEqual(web_verify.status_code, 400, web_verify.text)
        challenge = await self.db.authchallenge.find_unique(where={"tokenHash": self.security.hash_refresh_token(token)})
        self.assertIsNone(challenge.usedAt)
        self.assertEqual(challenge.attempts, 0)

    async def test_account_deletion_records_event(self):
        user = await self._user()
        access = self.security.create_access_token(user.id)
        done = await self._client().request(
            "DELETE", "/auth/me", headers={"Authorization": f"Bearer {access}"}, json={"password": PASSWORD}
        )
        self.assertEqual(done.status_code, 204, done.text)
        self.assertEqual(await self._events(user.id), [("deleted", user.id, None)])

    async def test_deleted_event_is_recorded_before_the_account_goes(self):
        # A crash between the two leaves the event: being early is harmless, losing it isn't.
        from app.auth import delete_account

        user = await self._user()
        with patch("prisma.actions.UserActions.delete", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                await delete_account(user)
        self.assertEqual(await self._events(user.id), [("deleted", user.id, None)])

    async def _feed(self, query: str = "", key: str | None = INTERNAL_KEY) -> httpx.Response:
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        return await self._client().get(f"/internal/work/account-events{query}", headers=headers)

    async def test_internal_feed_auth(self):
        with patch.dict(os.environ, {"WORK_INTERNAL_KEY": INTERNAL_KEY}):
            self.assertEqual((await self._feed(key=None)).status_code, 401)
            self.assertEqual((await self._feed(key="wrong")).status_code, 401)
            self.assertEqual((await self._feed()).status_code, 200)
        with patch.dict(os.environ, {}):
            os.environ.pop("WORK_INTERNAL_KEY", None)
            self.assertEqual((await self._feed()).status_code, 503)
        with patch.dict(os.environ, {"WORK_INTERNAL_KEY": ""}):
            self.assertEqual((await self._feed(key="")).status_code, 503)

    async def test_internal_feed_cursor(self):
        a = await self._user()
        b = await self._user()
        first = await self.db.accountevent.create(data={"kind": "linked", "userId": a.id, "otherUserId": b.id})
        second = await self.db.accountevent.create(data={"kind": "deleted", "userId": a.id})
        third = await self.db.accountevent.create(data={"kind": "deleted", "userId": b.id})
        with patch.dict(os.environ, {"WORK_INTERNAL_KEY": INTERNAL_KEY}):
            later = await self._feed(f"?after={first.id}")
            one = await self._feed(f"?after={first.id}&limit=1")
            none = await self._feed(f"?after={third.id}")
            too_many = await self._feed("?limit=501")
            too_few = await self._feed("?limit=0")
        self.assertEqual(later.status_code, 200, later.text)
        events = later.json()["events"]
        self.assertEqual([e["id"] for e in events], [second.id, third.id])
        self.assertEqual(
            events[0], {"id": second.id, "kind": "deleted", "userId": a.id, "otherUserId": None,
                        "createdAt": events[0]["createdAt"]},
        )
        self.assertIsInstance(events[0]["createdAt"], str)
        self.assertEqual(later.json()["next"], third.id)
        self.assertEqual([e["id"] for e in one.json()["events"]], [second.id])
        self.assertEqual(one.json()["next"], second.id)
        self.assertEqual(none.json(), {"events": [], "next": third.id})
        self.assertEqual((too_many.status_code, too_few.status_code), (422, 422))

        with patch.dict(os.environ, {"WORK_INTERNAL_KEY": INTERNAL_KEY}):
            linked = (await self._feed(f"?after={first.id - 1}&limit=1")).json()["events"]
        self.assertEqual(
            [(e["id"], e["kind"], e["userId"], e["otherUserId"]) for e in linked], [(first.id, "linked", a.id, b.id)]
        )


if __name__ == "__main__":
    unittest.main()
