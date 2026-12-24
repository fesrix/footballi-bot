"""Offline only. No real browser, HTTP or GitHub CLI."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import bootstrap_dropbox as setup
import dropbox_review as db
import footballi_uploader as bot
from test_dropbox_review import FakeDropbox, ENV, KEY


class SetupTests(unittest.TestCase):
    def test_bootstrap_pkce_hidden_and_exact_scope(self):
        self.assertEqual((setup.APP, setup.SCOPES), (db.APP, db.SCOPES))
        calls = []
        def api(url, body, access=None):
            calls.append((url, body))
            return {"oauth2/token": {"access_token":"fake-access", "scope":" ".join(db.SCOPES),
                                     "refresh_token":"fake-refresh", "account_id":"owner"},
                    "2/users/get_current_account":{"account_id":"owner", "account_type":{".tag":"basic"}},
                    "2/users/get_space_usage":{"allocation":{".tag":"individual","allocated":2000000000},"used":0},
                    "2/files/list_folder":{"entries":[], "has_more":False}}[url]
        output = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), patch.object(setup,"post",side_effect=api), \
             patch("builtins.input",side_effect=["APP FOLDER","SAVE"]), patch("getpass.getpass",return_value="fake-code"), \
             patch.object(setup,"github",side_effect=[b"[]",b""]) as gh, \
             patch("webbrowser.open",return_value=True) as browser, contextlib.redirect_stdout(output), \
             patch("sys.stdin.isatty",return_value=True), patch("sys.stdout.isatty",return_value=True):
            setup.bootstrap()
        params = parse_qs(urlsplit(browser.call_args.args[0]).query)
        verifier = calls[0][1]["code_verifier"]
        self.assertEqual(params["code_challenge"],[base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")])
        self.assertNotIn("client_secret",calls[0][1])
        self.assertEqual(params["token_access_type"],["offline"])
        self.assertEqual(gh.call_args.args, ("set", "FOOTBALLI_DROPBOX_BUNDLE"))
        bundle = gh.call_args.kwargs["data"].decode()
        with patch.dict(os.environ,dict(ENV,FOOTBALLI_DROPBOX_BUNDLE=bundle),clear=True):
            client = db.from_environment({}, Mock())
            self.assertNotIn(setup.SECRET,os.environ)
            self.assertEqual(client.refresh,"fake-refresh")
            self.assertEqual(len(client.key),32)
        for sensitive in (bundle, "fake-refresh", "fake-code", "fake-access", verifier):
            self.assertNotIn(sensitive,output.getvalue())

    def test_no_activation_or_secret_on_wrong_trigger(self):
        config = {"app":db.APP,"scopes":sorted(db.SCOPES),"account":"owner","refresh":"fake-refresh",
                  "key":base64.b64encode(KEY).decode()}
        raw = base64.b64encode(json.dumps(config).encode()).decode()
        for key in ("GITHUB_EVENT_NAME","GITHUB_REF","GITHUB_REPOSITORY","GITHUB_WORKFLOW_REF",
                    "FOOTBALLI_DROPBOX_LIVE","FOOTBALLI_ORIGINALS_ONLY"):
            with patch.dict(os.environ,dict(ENV,FOOTBALLI_DROPBOX_BUNDLE=raw),clear=True):
                os.environ[key]="untrusted"
                self.assertIsNone(db.from_environment({}, Mock()))
        text = Path(".github/workflows/uploader.yml").read_text()
        self.assertEqual(text.count("secrets.FOOTBALLI_DROPBOX_BUNDLE"),1)
        line, = [line for line in text.splitlines() if "secrets.FOOTBALLI_DROPBOX_BUNDLE" in line]
        for gate in ("!inputs.dry_run","github.workflow_ref","refs/heads/main","github.repository",
                     "vars.FOOTBALLI_DROPBOX_LIVE == 'true'","github.event_name == 'schedule'"):
            self.assertIn(gate,line)
        self.assertIn(line,text.split("id: large-media")[1].split("run: timeout")[0])

    def test_worker_persists_backoff_across_restart(self):
        config = {"app":db.APP,"scopes":sorted(db.SCOPES),"account":"owner","refresh":"fake-refresh",
                  "key":base64.b64encode(KEY).decode()}
        raw = base64.b64encode(json.dumps(config).encode()).decode()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,ENV,clear=True), \
             patch.object(bot,"STATE_FILE",str(Path(folder)/"state.json")), \
             patch.object(bot,"process_long_review"), patch.object(bot,"get_youtube_client",side_effect=AssertionError):
            fake = FakeDropbox(folder)
            fake.fail="get_space_usage"
            with patch.object(db.requests,"Session",return_value=fake):
                before = time.time()
                os.environ[setup.SECRET] = raw
                bot.process_large_media()
                state = bot.load_state()
                self.assertGreaterEqual(state[db.BACKOFF],before+1800)
                self.assertNotIn("fake-refresh",json.dumps(state))
                self.assertNotIn(raw,json.dumps(state))
                os.environ[setup.SECRET] = raw
                bot.process_large_media()
                self.assertEqual(fake.calls.count("token"),1)
                with patch.object(db.time,"time",return_value=before+1900):
                    os.environ[setup.SECRET] = raw
                    bot.process_large_media()
                    self.assertEqual(fake.calls.count("token"),2)
        self.assertEqual(db.delay("invalid"),1800)

    def test_direct_writer_encrypted_and_no_overwrite(self):
        import types
        public = types.ModuleType("nacl.public")
        public.PublicKey = Mock()
        public.SealedBox = Mock()
        public.SealedBox.return_value.encrypt.return_value = b"encrypted"
        def reply(value, status=200):
            obj = Mock(status=status, read=lambda: json.dumps(value).encode())
            cm = Mock()
            cm.__enter__ = Mock(return_value=obj)
            cm.__exit__ = Mock(return_value=False)
            return cm
        empty = reply({"total_count":0,"secrets":[]})
        with patch.dict("sys.modules", {"nacl":types.ModuleType("nacl"), "nacl.public":public}), \
             patch("getpass.getpass",return_value="offline"), patch("urllib.request.build_opener") as opener:
            send = opener.return_value.open
            send.side_effect = [empty,reply({"key":"YWJj","key_id":"test"}),empty,reply({},201),
                                reply({"total_count":1,"secrets":[{"name":setup.SECRET}]})]
            setup.direct_writer()(b"private")
            req = send.call_args.args[0]
            self.assertEqual(req.method,"PUT")
            self.assertNotIn(b"private",req.data)
            self.assertEqual(base64.b64decode(json.loads(req.data)["encrypted_value"]),b"encrypted")
            self.assertTrue(req.full_url.endswith("/actions/secrets/"+setup.SECRET))
            with self.assertRaises(ValueError):
                setup.direct_writer()
