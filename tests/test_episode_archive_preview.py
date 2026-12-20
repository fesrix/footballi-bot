import json
import os
import subprocess
import tempfile
from contextlib import chdir
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import episode_archive_preview as p


def public(key, title="پشت خط/ نمونه", description="در این قسمت از برنامه پشت خط با مربی صحبت کردیم."):
    return {"id": key, "snippet": {"channelId": p.CHANNEL_ID, "title": title, "description": description},
            "status": {"privacyStatus": "public"}}


def service(keys, rows):
    # No insert, update, delete or other write surface exists on this fake.
    def resource(*pages):
        return SimpleNamespace(list=Mock(side_effect=[
            SimpleNamespace(execute=Mock(return_value=page)) for page in pages]))
    items = [{"contentDetails": {"videoId": k}} for k in keys]
    resources = {
        "channels": resource({"items": [{"id": p.CHANNEL_ID}]}),
        "playlists": resource({"items": [public(p.PLAYLIST)]}),
        "playlistItems": resource({"items": items[:5], "nextPageToken": "next"}, {"items": items[5:]}),
        "videos": resource({"items": rows}),
    }
    return SimpleNamespace(**{name: Mock(return_value=api) for name, api in resources.items()})


class PreviewTests(unittest.TestCase):
    def test_manual_entry_point_reads_only_exact_public_members_once(self):
        self.assertEqual(len(set(p.EPISODES)), 11)
        self.assertNotIn(p.EXCLUDED, p.EPISODES)
        keys = [*p.EPISODES, p.EXCLUDED, p.EPISODES[8], p.EPISODES[10]]
        yt = service(keys, [public(key, description="در برنامه پشت خط با مربی صحبت کردیم.\nprivate-tail")
                            for key in p.EPISODES])
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            with patch.dict(os.environ, {
                "GITHUB_REPOSITORY": "fesrix/footballi-bot", "RUNNER_TEMP": tmp,
                "GITHUB_WORKFLOW_REF": "fesrix/footballi-bot/.github/workflows/episode-preview.yml@refs/heads/main",
                "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
                "GITHUB_STEP_SUMMARY": str(summary),
            }), patch("footballi_uploader.get_youtube_client", return_value=yt):
                p.main()
            text = summary.read_text()
            artifact = (Path(tmp) / "episode-preview.json").read_text(encoding="utf-8")
        self.assertNotIn("private-tail", text)
        self.assertNotIn(p.EXCLUDED, text)
        result = json.loads(text.split("\n\n", 1)[1])
        self.assertEqual(json.loads(artifact), result)
        self.assertIn("پشت خط فوتبالی", artifact)
        self.assertEqual([r["id"] for r in result["entries"]], list(p.EPISODES))
        self.assertEqual(len(result["entries"]), 11)
        yt.videos().list.assert_called_once()
        self.assertEqual(yt.videos().list.call_args.kwargs["id"], ",".join(p.EPISODES))
        self.assertEqual(result["entries"][0]["first_after"], "در برنامه پشت خط فوتبالی با مربی صحبت کردیم.")

    def test_unauthorized_workflow_and_wrong_channel_or_playlist(self):
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}), \
             patch("footballi_uploader.get_youtube_client") as client, self.assertRaises(SystemExit):
            p.main()
        client.assert_not_called()
        for name in ("channels", "playlists"):
            yt = service([], [])
            getattr(yt, name)().list.side_effect = None
            getattr(yt, name)().list.return_value.execute.return_value = {"items": [public("wrong")]}
            with self.assertRaises(ValueError):
                p.preview(yt)
            yt.videos.assert_not_called()

    def test_no_private_or_unconfirmed_copy(self):
        keys = p.EPISODES[:3]
        rows = [public(k, title="do not print") for k in keys]
        rows[0]["status"]["privacyStatus"] = "private"
        rows[1]["snippet"]["channelId"] = "other"
        yt = service([*keys, "unapproved1"], rows + [rows[2]])
        result = p.preview(yt)
        self.assertNotIn("do not print", str(result))
        self.assertEqual(yt.videos().list.call_args.kwargs["id"], ",".join(keys))
        self.assertEqual(result["entries"][3]["status"], "missing_membership")

    def test_only_brand_removed_and_unclear_cases_flagged(self):
        topic = "آیا مربی می‌ماند؟ | فوتبال ایران"
        for original in ("پُشتِ‌ خَط فوتبالی؛ " + topic, topic + " در پشت خط فوتبالی",
                         "پشت خط/ " + topic + " | پشت خط"):
            r = p.propose(original, "با مربی گفت‌وگو کردیم.\n#مثال")
            self.assertEqual(r["title_after"], "پُشتِ خَط | " + topic)
            self.assertEqual(r["intro_change"], "prepend")
            self.assertFalse(r["flags"])
            self.assertEqual(p.propose(r["title_after"], r["first_after"])["status"], "unchanged")
        self.assertIn("platform_limit", p.propose("پشت خط/ " + "ب"*99, "")["flags"])
        self.assertIn("platform_limit", p.propose("پشت خط/ موضوع", "ب"*5000)["flags"])
        self.assertEqual(p.propose("پشت خط دروازه", "")["status"], "review")

    def test_push_entry_requires_new_exact_marker_and_exports_only_verified_public_rows(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                            *args], text=True).strip()

        rows = [public(k, description="در برنامه پشت خط با مربی صحبت کردیم.\rhidden-tail")
                for k in p.EPISODES[:3]]
        rows[1]["status"]["privacyStatus"] = "private"
        rows[2]["snippet"]["channelId"] = "foreign"
        yt = service([*p.EPISODES, p.EXCLUDED, "unrelated01", *p.EPISODES[:2]], rows)
        marker = Path(p.REQUEST)
        original = marker.read_bytes()
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            git("init", "-q")
            git("commit", "-qm", "base", "--allow-empty")
            before = git("rev-parse", "HEAD")
            marker.parent.mkdir()
            marker.write_bytes(original)
            git("add", p.REQUEST)
            git("commit", "-qm", "preview")
            head = git("rev-parse", "HEAD")
            env = {
                "GITHUB_REPOSITORY": "fesrix/footballi-bot", "GITHUB_REF": "refs/heads/main",
                "GITHUB_WORKFLOW_REF": "fesrix/footballi-bot/.github/workflows/episode-preview.yml@refs/heads/main",
                "GITHUB_EVENT_NAME": "push", "GITHUB_SHA": head, "PREVIEW_BEFORE": before,
                "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": tmp, "GITHUB_STEP_SUMMARY": "summary",
            }
            with patch.dict(os.environ, env), patch("footballi_uploader.get_youtube_client", return_value=yt) as client:
                for field, value in (("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/test"),
                                     ("GITHUB_WORKFLOW_REF", "other"), ("GITHUB_EVENT_NAME", "pull_request"),
                                     ("PREVIEW_BEFORE", head), ("GITHUB_SHA", before), ("GITHUB_RUN_ATTEMPT", "2")):
                    with patch.dict(os.environ, {field: value}), self.assertRaises(SystemExit):
                        p.main()
                marker.write_text("other request")
                with self.assertRaises(SystemExit):
                    p.main()
                client.assert_not_called()
                marker.write_bytes(original)
                p.main()
                artifact = Path("episode-preview.json").read_text(encoding="utf-8")
                report = json.loads(artifact)
                self.assertEqual(report, json.loads(Path("summary").read_text().split("\n\n", 1)[1]))
                self.assertEqual([r["id"] for r in report["entries"]], [p.EPISODES[0]])
                self.assertEqual(set(report["entries"][0]), {
                    "id", "status", "title_before", "title_after", "first_before", "first_after"})
                for secret in ("hidden-tail", "foreign", "unrelated01", p.EXCLUDED, *p.EPISODES[1:]):
                    self.assertNotIn(secret, artifact)
                git("commit", "-qm", "ordinary change", "--allow-empty")
                with patch.dict(os.environ, {"GITHUB_SHA": git("rev-parse", "HEAD"), "PREVIEW_BEFORE": head}), \
                        self.assertRaises(SystemExit):
                    p.main()
                client.assert_called_once()

    def test_trigger_and_artifact_are_narrow(self):
        workflow = Path(".github/workflows/episode-preview.yml").read_text()
        self.assertIn("  push:\n    branches: [main]\n    paths: ['" + p.REQUEST + "']", workflow)
        self.assertNotIn("pull_request", workflow)
        self.assertNotIn("schedule:", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("path: ${{ runner.temp }}/episode-preview.json", workflow)
        self.assertIn("retention-days: 2", workflow)
        self.assertIn("name: posht-khat-public-preview", workflow)
