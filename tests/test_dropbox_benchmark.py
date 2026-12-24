import base64
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dropbox_benchmark as check
import dropbox_review as db
from test_dropbox_review import FakeDropbox, KEY, client


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = FakeDropbox(folder.name)
        self.env = dict(GITHUB_SHA="a"*40, BENCHMARK_SHA="a"*40, BENCHMARK_CONSENT="true",
                        GITHUB_RUN_ATTEMPT="1", GITHUB_REF="refs/heads/main",
                        GITHUB_REPOSITORY=db.REPO, GITHUB_EVENT_NAME="workflow_dispatch",
                        GITHUB_WORKFLOW_REF=db.REPO+"/.github/workflows/dropbox-check.yml@refs/heads/main",
                        FOOTBALLI_DROPBOX_BUNDLE=base64.b64encode(json.dumps(dict(
                            app=db.APP, scopes=sorted(db.SCOPES), refresh="test-refresh", account="owner",
                            key=base64.b64encode(KEY).decode())).encode()).decode())

    def test_consent_and_ref(self):
        for key in self.env:
            if key == "FOOTBALLI_DROPBOX_BUNDLE":
                continue
            with patch.dict(os.environ,dict(self.env,**{key:"invalid"}),clear=True):
                self.assertFalse(check.main())
        with patch.dict(os.environ,dict(self.env,FOOTBALLI_DROPBOX_LIVE="true"),clear=True):
            self.assertFalse(check.main())
        workflow = Path(".github/workflows/dropbox-check.yml").read_text()
        for value in ("workflow_dispatch:", "default: false","contents: read","inputs.consent",
                      "vars.FOOTBALLI_DROPBOX_BENCHMARK_SHA == github.sha"):
            self.assertIn(value,workflow)
        for value in ("pull_request:", "schedule:", "YOUTUBE_TOKEN","footballi_uploader.py","actions: write"):
            self.assertNotIn(value,workflow)

    @patch.object(db.large_media, "MIN_BYTES", 1)
    def test_round_trip(self):
        log = io.StringIO()
        with patch.dict(os.environ,self.env,clear=True), patch.object(db.requests,"Session",return_value=self.store), \
             patch.object(check,"SIZE",5_000_000), contextlib.redirect_stdout(log):
            self.assertTrue(check.main())
        self.assertEqual(self.store.calls.count("download"),1)
        self.assertFalse(self.store.entries())
        self.assertIn("SHA match=True simulated source GETs=1", log.getvalue())
        for value in ("test-refresh","id:fake","fb1-"):
            self.assertNotIn(value,log.getvalue())

    @patch.object(db.large_media, "MIN_BYTES", 1)
    @patch.object(check,"SIZE",1_000_000)
    def test_timeout_and_miss(self):
        for failure in (False, db.requests.Timeout()):
            h = client(self.store)
            log = io.StringIO()
            with patch.object(h,"_read",side_effect=[failure]),contextlib.redirect_stdout(log):
                self.assertFalse(check.run(h))
            self.assertIn("SHA match=True simulated source GETs=2",log.getvalue())
            self.assertFalse(self.store.entries())

    def test_nonempty_low_space(self):
        self.store.used = 1_499_999_999
        self.assertFalse(check.run(client(self.store)))
        self.store.used = 0
        self.store.rows.write_text(json.dumps([{".tag":"file","size":1,"name":"other","path_lower":"/other"}]))
        self.assertFalse(check.run(client(self.store)))
        self.assertNotIn("start",self.store.calls)
        self.assertNotIn("delete_v2",self.store.calls)
