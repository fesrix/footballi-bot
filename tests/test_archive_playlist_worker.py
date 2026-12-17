import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import archive_playlist_worker as worker
import footballi_uploader as uploader


SOURCE = "sample00001"
OTHER = "sample00002"
OWNER = worker.classifier.CHANNEL_ID
SPEC = {"abadan": {"title": "صنعت نفت آبادان | مصاحبه و حواشی", "videos": [SOURCE]}}


def record(key, title, channel=OWNER, public=True):
    return {"id": key, "snippet": {"title": title, "channelId": channel},
            "status": {"privacyStatus": "public" if public else "private"}}


def api(*, owned=OWNER, playlists=(), videos=(), archive=()):
    result = Mock()
    result.channels.return_value.list.return_value.execute.return_value = {"items": [
        {"id": owned, "contentDetails": {"relatedPlaylists": {"uploads": "uploads"}}}
    ]}
    result.playlists.return_value.list.return_value.execute.return_value = {"items": list(playlists)}
    result.videos.return_value.list.return_value.execute.return_value = {"items": list(videos)}
    result.playlists.return_value.insert.return_value.execute.return_value = {"id": "playlist"}
    result.playlistItems.return_value.insert.return_value.execute.return_value = {"id": "item"}

    def playlist_items(**args):
        if args["playlistId"] == "uploads":
            return Mock(**{"execute.return_value": {"items": [
                {"contentDetails": {"videoId": i}} for i in archive], "nextPageToken": "page2"}})
        return Mock(**{"execute.return_value": {"items": []}})

    result.playlistItems.return_value.list.side_effect = playlist_items
    return result


class ArchiveWorkerTests(unittest.TestCase):
    def execute(self, service, *, mode="manifest", state=None, manifest=SPEC):
        return worker.Worker(service, {} if state is None else state, Mock(), mode, manifest).run()

    def test_cli_report_is_read_only_and_persists_cursor(self):
        playlist = record("playlist", SPEC["abadan"]["title"])
        video = record(SOURCE, "مصاحبه با مربی صنعت نفت آبادان")
        service = api(playlists=[playlist], videos=[video], archive=[SOURCE])
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(worker, "PROGRESS", Path(tmp) / "state.json"), \
             patch.object(worker, "MANIFEST", Path(tmp) / "manifest.json"), \
             patch.object(uploader, "get_youtube_client", return_value=service), contextlib.redirect_stdout(io.StringIO()):
            worker.MANIFEST.write_text(json.dumps(SPEC))
            worker.main([])
            self.assertEqual(json.loads(worker.PROGRESS.read_text())["report_cursor"], "page2")
        service.playlists.return_value.insert.assert_not_called()
        service.playlistItems.return_value.insert.assert_not_called()

    def test_owner_visibility_similarity_and_duplicate_gates(self):
        valid = record(SOURCE, "مصاحبه صنعت نفت")
        target = record("playlist", SPEC["abadan"]["title"])
        for service in (
            api(owned="other", videos=[valid]),
            api(playlists=[target], videos=[record(SOURCE, "مصاحبه صنعت نفت", channel="other")]),
            api(playlists=[target], videos=[record(SOURCE, "مصاحبه صنعت نفت", public=False)]),
            api(playlists=[record("near", "باشگاه صنعت نفت آبادان")], videos=[valid]),
            api(playlists=[record("playlist", target["snippet"]["title"], channel="other")], videos=[valid]),
            api(playlists=[target, record("duplicate", target["snippet"]["title"])], videos=[valid]),
        ):
            with self.subTest(service=service):
                self.execute(service)
                service.playlists.return_value.insert.assert_not_called()
                service.playlistItems.return_value.insert.assert_not_called()
        service = api(playlists=[target], videos=[valid])
        service.playlistItems.return_value.list.side_effect = None
        service.playlistItems.return_value.list.return_value.execute.return_value = {"items": [{"id": "member"}]}
        self.execute(service)
        service.playlistItems.return_value.insert.assert_not_called()

    def test_uncertain_insert_is_read_back_and_held_without_repeat(self):
        service = api(playlists=[record("playlist", SPEC["abadan"]["title"])],
                      videos=[record(SOURCE, "مصاحبه صنعت نفت")])
        state = {}
        service.playlistItems.return_value.insert.return_value.execute.side_effect = TimeoutError
        result = self.execute(service, state=state)
        self.assertIn("uncertain", result["status"])
        self.assertEqual(state["pending_write"]["video"], SOURCE)
        self.assertIn("unconfirmed", self.execute(service, state=state)["status"])
        service.playlistItems.return_value.insert.assert_called_once()
        self.assertEqual(service.playlistItems.return_value.list.call_count, 3)

    def test_approved_manifest_creation_then_insertion_and_budget(self):
        target = record("playlist", SPEC["abadan"]["title"])
        service = api(videos=[record(SOURCE, "مصاحبه صنعت نفت")])
        service.playlists.return_value.list.return_value.execute.side_effect = [
            {"items": []}, {"items": [target]}]
        self.assertEqual(self.execute(service)["added"], 1)
        service.playlists.return_value.insert.assert_called_once()
        service.playlistItems.return_value.insert.assert_called_once()

        ids = [f"fixture{i:04}" for i in range(7)]
        spec = {"abadan": {**SPEC["abadan"], "videos": ids}}
        service = api(playlists=[target], videos=[record(i, "مصاحبه صنعت نفت") for i in ids])
        summary = self.execute(service, manifest=spec)
        self.assertEqual(summary["writes"], worker.WRITE_CAP)
        self.assertLessEqual(summary["reads"], worker.READ_CAP)

    def test_future_ai_is_limited_cached_and_validated_against_evidence(self):
        title = "مصاحبه با مربی صنعت نفت آبادان درباره استقلال"
        service = api(playlists=[record("playlist", SPEC["abadan"]["title"])],
                      videos=[record(SOURCE, title), record(OTHER, "نتیجه مسابقه دوستانه")],
                      archive=[SOURCE, OTHER])
        state = {}
        valid = {"clubs": ["صنعت نفت"], "topic": "interview", "evidence": "مصاحبه با مربی صنعت نفت آبادان"}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}), \
             patch.object(worker.classifier, "request_classification", return_value={SOURCE: valid}) as classify:
            result = self.execute(service, mode="report", state=state)
            self.assertEqual(result["missing"], [["abadan", SOURCE]])
            self.assertTrue(state["classification"][SOURCE]["abadan"])
            self.execute(service, mode="report", state=state)
            classify.assert_called_once()
            self.assertEqual(classify.call_args.kwargs, {"max_calls": 1, "token_limit": 600})
            classify.return_value = {SOURCE: {**valid, "evidence": "invented"}}
            self.assertFalse(self.execute(service, mode="report", state={})["proposed"])
            self.assertEqual(self.execute(service, mode="maintain", state={})["missing"], [])
        service.playlists.return_value.insert.assert_not_called()
        service.playlistItems.return_value.insert.assert_not_called()


    def test_unknown_create_is_never_repeated_and_readback_can_reconcile(self):
        service = api(videos=[record(SOURCE, "مصاحبه صنعت نفت")])
        state = {}
        service.playlists.return_value.insert.return_value.execute.side_effect = TimeoutError
        self.assertIn("uncertain", self.execute(service, state=state)["status"])
        self.assertIn("unconfirmed", self.execute(service, state=state)["status"])
        service.playlists.return_value.insert.assert_called_once()
        service.playlists.return_value.list.return_value.execute.return_value = {
            "items": [record("playlist", SPEC["abadan"]["title"])]}
        self.assertEqual(self.execute(service, state=state)["added"], 1)
        service.playlists.return_value.insert.assert_called_once()

    def test_write_guard_denies_before_loading_oauth(self):
        with patch.dict(os.environ, {"FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES": ""}), \
             patch.object(uploader, "get_youtube_client") as oauth, contextlib.redirect_stderr(io.StringIO()), \
             self.assertRaises(SystemExit):
            worker.main(["--mode", "manifest"])
        oauth.assert_not_called()


    def test_cli_manifest_journals_before_insert_and_maintain_never_creates(self):
        target = record("playlist", SPEC["abadan"]["title"])
        video = record(SOURCE, "مصاحبه با مربی صنعت نفت آبادان")
        service = api(playlists=[target], videos=[video])

        def insert(*, num_retries):
            self.assertEqual(num_retries, 0)
            self.assertEqual(json.loads(worker.PROGRESS.read_text())["pending_write"],
                             {"kind": "insert", "playlist": "playlist", "video": SOURCE})
            return {"id": "inserted"}

        service.playlistItems.return_value.insert.return_value.execute.side_effect = insert
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(worker, "PROGRESS", Path(tmp) / "state.json"), \
             patch.object(worker, "MANIFEST", Path(tmp) / "manifest.json"), \
             patch.dict(os.environ, {"FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES": "true"}), \
             patch.object(uploader, "get_youtube_client", return_value=service), contextlib.redirect_stdout(io.StringIO()):
            worker.MANIFEST.write_text(json.dumps(SPEC))
            worker.main(["--mode", "manifest"])
            self.assertNotIn("pending_write", json.loads(worker.PROGRESS.read_text()))
        service.playlistItems.return_value.insert.assert_called_once()
        service = api(videos=[video], archive=[SOURCE])
        self.execute(service, mode="maintain")
        service.playlists.return_value.insert.assert_not_called()
        service.playlistItems.return_value.insert.assert_not_called()
