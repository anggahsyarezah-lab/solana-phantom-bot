"""Persistent Phantom session and no automatic sign-in prompt tests."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import auth
import auth_store


class AuthSessionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(auth_store, "LOCAL_DIR", Path(self.tmp.name)),
            mock.patch.object(auth_store, "LOCAL_DB", Path(self.tmp.name) / "auth.sqlite"),
            mock.patch.dict(os.environ, {"DATABASE_URL": "", "CURSOR_APP_ID": "", "SESSION_SECRET": ""}, clear=False),
        ]
        for p in self.patches:
            p.start()
        if hasattr(auth._session_secret, "_cached"):
            delattr(auth._session_secret, "_cached")

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_session_survives_process_restart(self) -> None:
        token = "session-token-1"
        auth_store.save_session(token, "Wallet111111111111111111111111111111111", time.time() + 3600)
        # A new process has no memory cache; the database still recognizes the token.
        self.assertEqual(auth_store.read_session(token), "Wallet111111111111111111111111111111111")
        self.assertIsNone(auth_store.read_session("missing"))

    def test_nonce_survives_restart_and_is_one_time(self) -> None:
        store = auth.NonceStore()
        nonce, message, _issued = store.issue("Wallet111111111111111111111111111111111")
        restarted = auth.NonceStore()
        self.assertEqual(restarted.consume("Wallet111111111111111111111111111111111", nonce), message)
        self.assertIsNone(restarted.consume("Wallet111111111111111111111111111111111", nonce))

    def test_session_secret_is_not_stored_in_the_database(self) -> None:
        auth_store.set_meta("session_secret", "ab" * 32)
        first = auth._session_secret()
        self.assertNotEqual(first.hex(), "ab" * 32)
        self.assertEqual(auth_store.get_meta("session_secret"), "ab" * 32)
        with mock.patch.dict(os.environ, {"SESSION_SECRET": "unit-test-session-secret"}, clear=False):
            a = auth._session_secret()
            b = auth._session_secret()
        self.assertEqual(a, b)
        cookie = auth.mint_session_cookie("Wallet111111111111111111111111111111111")
        self.assertEqual(auth.read_session_cookie(cookie), "Wallet111111111111111111111111111111111")

    def test_frontend_never_auto_prompts_sign_message(self) -> None:
        html = Path("static/index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count("signMessage"), 1)
        init = html.split("function initPhantom()", 1)[1].split("setTimeout", 1)[0]
        self.assertNotIn("ensureSignedIn", init)
        self.assertNotIn("signMessage", init)
        self.assertNotIn("signInWithPhantom", init)
        self.assertIn("Login dengan Phantom", html)
        self.assertIn("onlyIfTrusted", html)
        self.assertIn("PHANTOM TERHUBUNG", html)
        self.assertNotIn("bukan uang asli", html)
        self.assertNotIn("editAcct", html)
        self.assertNotIn("/api/profile/label", html)
        self.assertNotIn("apx_wallet_labels", html)
        ensure = html.split("async function ensureSignedIn()", 1)[1].split("async function signInWithPhantom()", 1)[0]
        self.assertNotIn("signMessage", ensure)
        start = html.split('$("btnStart").onclick', 1)[1].split('$("btnSummary")', 1)[0]
        self.assertIn("requireOwnerSignIn", start)
        self.assertIn("signInWithPhantom", html.split("async function requireOwnerSignIn()", 1)[1].split("$(\"btnStart\")", 1)[0])

    def test_csrf_allows_same_origin_and_rejects_cross_site(self) -> None:
        import server

        class Req:
            def __init__(self, headers):
                self.headers = headers

        self.assertTrue(server._csrf_ok(Req({"sec-fetch-site": "same-origin"})))
        self.assertTrue(server._csrf_ok(Req({"sec-fetch-site": "none"})))
        self.assertFalse(server._csrf_ok(Req({"sec-fetch-site": "cross-site"})))
        self.assertFalse(server._csrf_ok(Req({})))
        self.assertFalse(server._csrf_ok(Req({"origin": "null"})))
        self.assertTrue(server._csrf_ok(Req({"origin": "https://apex-pump.apps.grok.bot"})))


if __name__ == "__main__":
    unittest.main()
