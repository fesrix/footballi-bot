import contextlib
import io
import json
import os
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError

import archive_playlist_worker as worker
import archive_playlist_state as checkpoints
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
    def test_manual_entrypoint_completes_approved_manifest_and_is_idempotent(self):
        manifest = json.loads(worker.MANIFEST.read_text())
        stands = manifest["stands"]
        inventory = [record(stands["id"], stands["title"])]
        videos = [record(video, "Verified archive clip")
                  for spec in manifest.values() for video in spec["videos"]]
        service = api(playlists=inventory, videos=videos)
        service.playlists.return_value.list.return_value.execute.side_effect = lambda **_: {"items": inventory}
        memberships = set()

        def create(**params):
            title = params["body"]["snippet"]["title"]
            playlist_id = f"approved-list-{len(inventory)}"
            inventory.append(record(playlist_id, title))
            return Mock(**{"execute.return_value": {"id": playlist_id}})

        def insert(**params):
            snippet = params["body"]["snippet"]
            pair = (snippet["playlistId"], snippet["resourceId"]["videoId"])
            self.assertNotIn(pair, memberships)
            memberships.add(pair)
            return Mock(**{"execute.return_value": {"id": "item"}})

        def lookup(**params):
            pair = (params["playlistId"], params.get("videoId"))
            items = [{"id": "item"}] if pair in memberships else []
            return Mock(**{"execute.return_value": {"items": items}})

        service.playlists.return_value.insert.side_effect = create
        service.playlistItems.return_value.insert.side_effect = insert
        service.playlistItems.return_value.list.side_effect = lookup
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(worker, "GitArchiveState", return_value=Mock(data={})), \
             patch.object(worker, "LEGACY_STATE", Path(tmp) / "missing-legacy.json"), \
             patch.object(uploader, "get_youtube_client", return_value=service), \
             patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                     "GITHUB_REF": "refs/heads/main",
                                     "GITHUB_WORKFLOW_REF": worker.MANUAL_WORKFLOW,
                                     "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary"),
                                     "FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES": ""}):
            results = []
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    worker.main(["--mode", "manual", "--remote-checkpoint"])
                results.append(json.loads(output.getvalue()))
            self.assertIn("https://www.youtube.com/playlist?list=approved-list-1",
                          (Path(tmp) / "summary").read_text())
        first, repeat = results
        self.assertEqual((first["created"], first["added"], first["writes"]), (["abadan", "memories"], 12, 14))
        self.assertEqual((repeat["already_present"], repeat["writes"]), (12, 0))
        self.assertTrue(all(row[0] == "stands" and "existing upload" in row[-1] for row in first["review"]))
        self.assertEqual({video for _, video in memberships},
                         set(manifest["abadan"]["videos"] + manifest["memories"]["videos"]))
        service.videos.return_value.update.assert_not_called()
        service.commentThreads.assert_not_called()

    def test_manual_guard_requires_dispatch_main_workflow_and_unchanged_manifest(self):
        trusted = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
                   "GITHUB_WORKFLOW_REF": worker.MANUAL_WORKFLOW}
        cases = [
            ({**trusted, "GITHUB_EVENT_NAME": "schedule"}, worker.MANUAL_MANIFEST_SHA256),
            ({**trusted, "GITHUB_REF": "refs/heads/feature"}, worker.MANUAL_MANIFEST_SHA256),
            ({**trusted, "GITHUB_WORKFLOW_REF": "other"}, worker.MANUAL_MANIFEST_SHA256),
            (trusted, "unexpected manifest"),
        ]
        for env, digest in cases:
            with self.subTest(env=env, digest=digest), patch.dict(os.environ, env), \
                 patch.object(worker, "MANUAL_MANIFEST_SHA256", digest), \
                 patch.object(uploader, "get_youtube_client") as oauth, \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                worker.main(["--mode", "manual", "--remote-checkpoint"])
            oauth.assert_not_called()

    def test_manual_quota_rejection_clears_intent_without_retry(self):
        target = record("playlist", SPEC["abadan"]["title"])
        service = api(playlists=[target], videos=[record(SOURCE, "Interview")])
        service.playlistItems.return_value.insert.return_value.execute.side_effect = HttpError(
            Mock(status=403, reason="quota"),
            b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
        state = {}
        summary = self.execute(service, state=state, mode="manual")
        self.assertIn("quota", summary["status"])
        self.assertNotIn("pending_write", state)
        service.playlistItems.return_value.insert.assert_called_once()

    def execute(self, service, *, mode="manifest", state=None, manifest=SPEC):
        return worker.Worker(service, {} if state is None else state, Mock(), mode, manifest).run()

    def test_cli_report_uses_remote_checkpoint_without_saving_or_model_calls(self):
        playlist = record("playlist", SPEC["abadan"]["title"])
        video = record(SOURCE, "مصاحبه با مربی صنعت نفت آبادان")
        service = api(playlists=[playlist], videos=[video], archive=[SOURCE])
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(worker, "PROGRESS", Path(tmp) / "state.json"), \
             patch.object(worker, "LEGACY_STATE", Path(tmp) / "missing-legacy.json"), \
             patch.object(worker, "MANIFEST", Path(tmp) / "manifest.json"), \
             patch.object(uploader, "get_youtube_client", return_value=service), \
             patch.object(worker, "GitArchiveState", return_value=Mock(data={})), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}), \
             patch.object(worker.classifier, "request_classification") as classify, contextlib.redirect_stdout(io.StringIO()):
            worker.MANIFEST.write_text(json.dumps(SPEC))
            worker.main(["--remote-checkpoint"])
            self.assertFalse(worker.PROGRESS.exists())
            worker.GitArchiveState.return_value.save.assert_not_called()
            classify.assert_not_called()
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
            owned = {SOURCE: record(SOURCE, title), OTHER: record(OTHER, "نتیجه مسابقه دوستانه")}
            runner = worker.Worker(service, state, Mock(), "maintain", SPEC)
            self.assertEqual(runner.classifications(owned, {"abadan": "playlist"}), [("abadan", SOURCE)])
            self.assertTrue(state["classification"][SOURCE]["abadan"])
            runner.classifications(owned, {"abadan": "playlist"})
            classify.assert_called_once()
            self.assertEqual(classify.call_args.kwargs, {"max_calls": 1, "token_limit": 600})
            classify.return_value = {SOURCE: {**valid, "evidence": "invented"}}
            fresh = worker.Worker(service, {}, Mock(), "maintain", SPEC)
            self.assertEqual(fresh.classifications(owned, {"abadan": "playlist"}), [])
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
        store = Mock(data={})
        store.save.side_effect = lambda state: worker.PROGRESS.write_text(json.dumps(state))
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(worker, "PROGRESS", Path(tmp) / "state.json"), \
             patch.object(worker, "LEGACY_STATE", Path(tmp) / "missing-legacy.json"), \
             patch.object(worker, "MANIFEST", Path(tmp) / "manifest.json"), \
             patch.dict(os.environ, {"FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES": "true"}), \
             patch.object(worker, "GitArchiveState", return_value=store), \
             patch.object(uploader, "get_youtube_client", return_value=service), contextlib.redirect_stdout(io.StringIO()):
            worker.MANIFEST.write_text(json.dumps(SPEC))
            worker.main(["--mode", "manifest", "--remote-checkpoint"])
            self.assertNotIn("pending_write", json.loads(worker.PROGRESS.read_text()))
        service.playlistItems.return_value.insert.assert_called_once()
        service = api(videos=[video], archive=[SOURCE])
        self.execute(service, mode="maintain")
        service.playlists.return_value.insert.assert_not_called()
        service.playlistItems.return_value.insert.assert_not_called()


    def test_definitive_missing_video_clears_intent_and_continues(self):
        spec = {"abadan": {**SPEC["abadan"], "videos": [SOURCE, OTHER]}}
        service = api(playlists=[record("playlist", SPEC["abadan"]["title"])],
                      videos=[record(i, "مصاحبه صنعت نفت") for i in (SOURCE, OTHER)])
        missing = HttpError(Mock(status=404, reason="not found"),
                            b'{"error":{"errors":[{"reason":"videoNotFound"}]}}')
        service.playlistItems.return_value.insert.return_value.execute.side_effect = [
            missing, {"id": "inserted"}]
        state = {}
        result = self.execute(service, state=state, manifest=spec)
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["review"], [["playlist", SOURCE, "videoNotFound"]])
        self.assertNotIn("pending_write", state)

    def test_static_owner_overlap_is_reported_and_unrelated_legacy_routing_survives(self):
        target = record("playlist", SPEC["abadan"]["title"])
        service = api(playlists=[target], videos=[record(SOURCE, "مصاحبه صنعت نفت")])
        result = worker.Worker(service, {}, Mock(), "manifest", SPEC, legacy_ids=["playlist"]).run()
        self.assertIn("existing upload playlist", result["targets"]["abadan"])
        service.playlistItems.return_value.insert.assert_not_called()
        additions = {"playlist": {"ids": {SOURCE}}, "other-playlist": {"ids": {OTHER}}}
        candidates = [{"title": "باشگاه صنعت نفت آبادان", "required": 4},
                      {"title": "گفتگوهای والیبال", "required": 4}]
        worker.classifier.exclude_archive_destinations({}, [target], additions, candidates, Mock())
        self.assertEqual(list(additions), ["other-playlist"])
        self.assertEqual([c["required"] for c in candidates], [0, 4])

    def test_state_head_uses_lease_and_never_changes_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, remote = Path(tmp) / "repo", Path(tmp) / "remote.git"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            def git(*args, **kwargs):
                return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                      capture_output=True, text=True, **kwargs).stdout.strip()
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("remote", "add", "origin", str(remote))
            with patch.object(checkpoints, "git", side_effect=lambda *args, data=None: git(*args, input=data)):
                first = checkpoints.GitArchiveState()
                stale = checkpoints.GitArchiveState()
                first.save({"pending_write": {"kind": "insert", "video": SOURCE, "playlist": "playlist"}})
                self.assertTrue(checkpoints.GitArchiveState().data["pending_write"])
                with self.assertRaises(subprocess.CalledProcessError):
                    stale.save({"cursor": "stale"})
                first.save({"cursor": "done"})
                self.assertEqual(checkpoints.GitArchiveState().data, {"cursor": "done"})
            self.assertEqual(git("ls-remote", "origin", "refs/heads/main"), "")
