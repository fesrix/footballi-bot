import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from google.auth.credentials import AnonymousCredentials
from googleapiclient.discovery import build

import episode_apply as a


class Batch(unittest.TestCase):
    def setUp(self):
        self.rows = a.manifest()
        self.ids = list(a.EPISODES)
        self.items = {}
        for i, row in enumerate(self.rows):
            tail = ("\r\n", "\n", "\r", "\u2028")[i % 4] + "\n  #نمونه‌  https://example.org/private-tail  \n"
            self.items[row["id"]] = {
                "id": row["id"], "status": {"privacyStatus": "public"},
                "snippet": {"channelId": a.CHANNEL_ID, "categoryId": "17",
                            "defaultAudioLanguage": "fa", "defaultLanguage": "fa",
                            "tags": ["test", "برنامه"], "localized": {}, "thumbnails": {},
                            "title": row["title_before"], "description": row["first_before"] + tail}}
        self.playlist = {"id": a.PLAYLIST, "status": {"privacyStatus": "public"},
                         "snippet": {"channelId": a.CHANNEL_ID}}
        self.members = self.ids + [self.ids[8], self.ids[10], "xJuO7eh5M14"]
        self.channel = a.CHANNEL_ID
        self.yt = Mock()
        self.yt.channels().list.return_value.execute.side_effect = lambda **kw: {"items": [{"id": self.channel}]}
        self.yt.playlists().list.return_value.execute.return_value = {"items": [self.playlist]}
        self.yt.playlistItems().list.return_value.execute.side_effect = lambda **kw: {
            "items": [{"contentDetails": {"videoId": k}} for k in self.members]}
        self.yt.videos().list.side_effect = self.read
        # Real SDK request construction. No network transport.
        sdk = build("youtube", "v3", credentials=AnonymousCredentials(), static_discovery=True)
        self.yt.videos().update.side_effect = sdk.videos().update
        self.sent = []
        self.session = self.enterContext(patch("episode_apply.AuthorizedSession"))
        self.put = self.session.return_value.__enter__.return_value.put
        self.put.side_effect = self.write
        self.results = {k: {"status": "blocked"} for k in self.ids}
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RUNNER_TEMP": str(self.tmp)}))

    def read(self, *, id, **kwargs):
        return Mock(execute=Mock(return_value={"items": [deepcopy(self.items[k])
                                                        for k in id.split(",") if k in self.items]}))

    def write(self, url, *, data, allow_redirects, **kwargs):
        self.assertFalse(allow_redirects)
        self.assertEqual(parse_qs(urlsplit(url).query)["part"], ["snippet"])
        body = json.loads(data)
        self.assertEqual(set(body), {"id", "snippet"})
        key = body["id"]
        self.assertEqual(set(body["snippet"]), a.WRITABLE)
        self.sent.append(key)
        self.items[key]["snippet"].update(body["snippet"])
        return Mock(status_code=200, json=lambda: {"id": key})

    def run_batch(self):
        a.apply(self.yt, self.rows, self.results)

    def test_exact_payload_order_remainder_and_idempotent_repeat(self):
        old = deepcopy(self.items)
        self.assertEqual(len(set(self.ids)), 11)
        self.assertNotIn("xJuO7eh5M14", self.ids)
        self.assertEqual(sum(r["first_before"] != r["first_after"] for r in self.rows), 6)
        self.assertIn("ِ‌ ", self.rows[2]["title_before"])
        self.run_batch()
        self.assertEqual(self.sent, self.ids)
        for row in self.rows:
            key = row["id"]
            expected = old[key]["snippet"]
            self.assertNotEqual(expected["title"], row["title_after"])
            expected["title"] = row["title_after"]
            expected["description"] = row["first_after"] + expected["description"][len(row["first_before"]):]
            self.assertEqual(self.items[key], old[key])
        self.run_batch()
        self.assertEqual(self.put.call_count, 11)
        self.assertTrue(all(v["status"] == "no-op" for v in self.results.values()))

    def test_entire_preflight_even_for_last_row(self):
        last = self.ids[-1]
        original = deepcopy(self.items)
        for field, value in (("title", "other"), ("description", " other"),
                             ("title", self.rows[-1]["title_after"]), ("channelId", "other"),
                             ("categoryId", ""), ("extra", True), ("tags", "bad"),
                             ("defaultAudioLanguage", None), ("description", self.rows[-1]["first_before"]
                                                               + "\n" + "ب" * 3000)):
            self.items = deepcopy(original)
            self.items[last]["snippet"][field] = value
            with self.subTest(field=field), self.assertRaises(a.Blocked):
                self.run_batch()
        self.items = deepcopy(original)
        del self.items[last]["snippet"]["defaultAudioLanguage"]
        with self.assertRaises(a.Blocked):
            self.run_batch()
        self.items = deepcopy(original)
        self.items[last]["status"]["privacyStatus"] = "unlisted"
        with self.assertRaises(a.Blocked):
            self.run_batch()
        del self.items[last]
        with self.assertRaises(a.Blocked):
            self.run_batch()
        self.items = original
        self.members = [k for k in self.members if k != last]
        with self.assertRaisesRegex(a.Blocked, "membership"):
            self.run_batch()
        self.playlist["snippet"]["channelId"] = "other"
        with self.assertRaisesRegex(a.Blocked, "playlist"):
            self.run_batch()
        self.channel = "other"
        with self.assertRaisesRegex(a.Blocked, "channel"):
            self.run_batch()
        self.yt.videos().update.assert_not_called()

    def test_last_second_change_and_mismatched_readback(self):
        def drift(*args, **kw):
            self.items[self.ids[1]]["snippet"]["tags"].append("changed")
            return self.write(*args, **kw)
        self.put.side_effect = drift
        with self.assertRaisesRegex(a.Blocked, "concurrent_change"):
            self.run_batch()
        self.assertEqual(self.sent, self.ids[:1])

        def altered(*args, **kw):
            response = self.write(*args, **kw)
            self.items[self.ids[1]]["snippet"]["description"] += "unexpected"
            return response
        self.put.side_effect = altered
        with self.assertRaisesRegex(a.Blocked, "unconfirmed"):
            self.run_batch()
        self.assertEqual(self.sent, self.ids[:2])

    def test_uncertain_commit_confirmed_but_batch_stops(self):
        def lost(*args, **kwargs):
            self.write(*args, **kwargs)
            raise TimeoutError()
        self.put.side_effect = lost
        with self.assertRaisesRegex(a.Blocked, "confirmed_after_error"):
            self.run_batch()
        self.assertEqual(self.put.call_count, 1)
        self.assertEqual(self.results[self.ids[0]]["status"], "success")

    def test_actual_main_and_artifact_on_partial_failure(self):
        raw = a.REQUEST.read_bytes()
        workflow = Path(".github/workflows/episode-apply.yml").read_text()
        self.assertIn("paths: ['" + str(a.REQUEST) + "']", workflow)
        for token in ("workflow_dispatch", "pull_request", "schedule:", "contents: write"):
            self.assertNotIn(token, workflow)
        self.assertIn("if: always()", workflow)
        self.enterContext(chdir(self.tmp))

        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=fixture",
                                            "-c", "user.email=test@example.invalid", *args], text=True).strip()
        git("init", "-q")
        git("commit", "-qm", "base", "--allow-empty")
        before = git("rev-parse", "HEAD")
        a.REQUEST.parent.mkdir()
        a.REQUEST.write_bytes(raw)
        git("add", str(a.REQUEST))
        git("commit", "-qm", "request")
        env = {"GITHUB_REPOSITORY": a.REPO, "GITHUB_REF": "refs/heads/main",
               "GITHUB_WORKFLOW_REF": a.REPO + "/.github/workflows/episode-apply.yml@refs/heads/main",
               "GITHUB_EVENT_NAME": "push", "GITHUB_SHA": git("rev-parse", "HEAD"),
               "GITHUB_RUN_ATTEMPT": "1", "APPLY_BEFORE": before}
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch("episode_apply.logging.disable"))
        client = self.enterContext(patch("footballi_uploader.get_youtube_client", return_value=self.yt))
        for key in env:
            with patch.dict(os.environ, {key: "wrong"}), self.assertRaises(SystemExit):
                a.main()
        a.REQUEST.write_bytes(raw + b" ")
        with self.assertRaises(SystemExit):
            a.main()
        client.assert_not_called()
        a.REQUEST.write_bytes(raw)

        def partial(*args, **kw):
            if self.sent:
                raise TimeoutError("secret")
            return self.write(*args, **kw)
        self.put.side_effect = partial
        with self.assertRaisesRegex(SystemExit, "unconfirmed"):
            a.main()
        self.assertEqual(self.put.call_count, 2)
        report = (self.tmp / "episode-results.json").read_text()
        for forbidden in ("secret", "private-tail", "title", "description"):
            self.assertNotIn(forbidden, report)
        self.assertEqual([r["status"] for r in json.loads(report)["episodes"].values()],
                         ["success", "uncertain"] + ["blocked"] * 9)
        git("commit", "-qm", "unrelated", "--allow-empty")
        with patch.dict(os.environ, {"GITHUB_SHA": git("rev-parse", "HEAD"),
                                    "APPLY_BEFORE": env["GITHUB_SHA"]}), self.assertRaises(SystemExit):
            a.main()
        client.assert_called_once()


    def test_authorized_session_put_is_not_replayed_on_401(self):
        from google.auth.transport.requests import AuthorizedSession
        from requests import Response

        response = Response()
        response.status_code = 401
        response._content = b"{}"
        with patch("episode_apply.AuthorizedSession", AuthorizedSession), \
                patch("requests.adapters.HTTPAdapter.send", return_value=response) as send:
            with self.assertRaisesRegex(a.Blocked, "unconfirmed"):
                self.run_batch()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0].method, "PUT")

    def test_abbas_aghaei_approved_first_line_is_title_only_edit(self):
        key = "khMr6udS9uA"
        first = ("در این قسمت از برنامه پشت خط فوتبالی، عباس آقایی بازیکن اسبق پرسپولیس و سپاهان "
                 "درباره بازی حساس اخیر این دو تیم صحبت می‌کند. او معتقد است همه پرسپولیسی‌ها برای تارتار بازی کردند.")
        row = next(r for r in self.rows if r["id"] == key)
        self.assertEqual((row["first_before"], row["first_after"]), (first, first))
        before = self.items[key]["snippet"]["description"].encode("utf-8")
        self.run_batch()
        self.assertEqual(self.items[key]["snippet"]["description"].encode("utf-8"), before)
        self.assertEqual(self.items[key]["snippet"]["title"], row["title_after"])
