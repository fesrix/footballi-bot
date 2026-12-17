import json
import os
import unittest
from unittest.mock import Mock, patch

import new_upload_playlists as fresh
from test_archive_playlist_worker import api, record, SOURCE


CLUB = "مصاحبه با سرمربی صنعت نفت آبادان پس از تمرین"
MEMORY = "مرور خاطرات یک بازیکن از فوتبال ایران"
AMBIGUOUS = "مصاحبه با سرمربی صنعت نفت آبادان پیش از دیدار با استقلال"


class NewUploadPlaylistsTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "GITHUB_WORKFLOW_REF": fresh.MANUAL_WORKFLOW, "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1",
            "FOOTBALLI_NEW_UPLOAD_PLAYLISTS_LIVE": "true",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.state = {}
        self.store = Mock(data={})
        self.git = patch.object(fresh, "GitArchiveState", return_value=self.store)
        self.git.start()
        self.addCleanup(self.git.stop)

    def enqueue(self, title=CLUB, **kwargs):
        fresh.record_confirmed_upload(self.state, SOURCE, title, trusted_source=True, **kwargs)

    def youtube(self, *, public=True, owner=fresh.classifier.CHANNEL_ID, list_public=True, list_title=None):
        spec = json.loads(fresh.MANIFEST.read_text())
        return api(owned=owner, videos=[record(SOURCE, "Video", public=public)], playlists=[
            record(playlist_id, (list_title or spec[key]["title"]) if key == "abadan" else spec[key]["title"],
                   public=list_public)
            for key, playlist_id in fresh.DESTINATIONS.items()
        ])

    def test_only_matching_evidence_queues(self):
        for title in ("مصاحبه مربی استقلال در آبادان", "گردش در آبادان", "تبلیغ ویژه فوتبالی",
                      "گفتگو با سرمربی استقلال درباره صنعت نفت آبادان", "نه خاطرات فوتبال ایران",
                      "نشست خبری سرمربی استقلال درباره صنعت نفت آبادان"):
            self.enqueue(title)
            self.assertNotIn("new_upload_playlists", self.state)
        self.enqueue("سرمربی صنعت نفت آبادان پس از تمرین", editorial=CLUB)
        self.assertEqual(self.state["new_upload_playlists"][SOURCE]["evidence"], CLUB)
        self.state.clear()
        press = "نشست خبری صنعت نفت آبادان"
        self.enqueue(press)
        self.assertEqual(self.state["new_upload_playlists"][SOURCE]["evidence"], press)

    def test_empty_queue_never_loads_oauth(self):
        get_client = Mock()
        self.state["published_metadata"] = {SOURCE: {"source_title": CLUB}}
        fresh.process(self.state, get_client, Mock(), now=0)
        get_client.assert_not_called()

    def test_dry_run_and_other_workflows_leave_existing_queue_untouched(self):
        self.enqueue()
        get_client, save = Mock(), Mock()
        for env in ({"FOOTBALLI_NEW_UPLOAD_PLAYLISTS_LIVE": ""}, {"GITHUB_REF": "refs/heads/review"},
                    {"GITHUB_WORKFLOW_REF": "other"}, {"GITHUB_EVENT_NAME": "pull_request"}):
            with patch.dict(os.environ, env):
                fresh.process(self.state, get_client, save, now=0)
        get_client.assert_not_called()
        save.assert_not_called()

    def test_due_retry_runs_without_a_new_upload_or_upload_artifact(self):
        self.enqueue()
        delayed = self.youtube(public=False)
        fresh.process(self.state, lambda: delayed, Mock(), now=0)
        self.assertEqual(self.state["new_upload_playlists"][SOURCE]["attempts"], 1)
        get_client = Mock(return_value=self.youtube())
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "43"}):
            fresh.process(self.state, get_client, Mock(), now=fresh.RETRY_SECONDS - 1)
            get_client.assert_not_called()
            fresh.process(self.state, get_client, Mock(), now=fresh.RETRY_SECONDS)
        get_client.assert_called_once()
        get_client.return_value.playlistItems.return_value.insert.assert_called_once()
        self.assertFalse(self.state["new_upload_playlists"])

    def test_exact_destinations_and_already_present(self):
        for title, key in ((CLUB, "abadan"), (MEMORY, "memories")):
            for exists in (False, True):
                self.state.clear()
                self.enqueue(title)
                service = self.youtube()
                if exists:
                    service.playlistItems.return_value.list.side_effect = None
                    service.playlistItems.return_value.list.return_value.execute.return_value = {"items": [{"id": "present"}]}
                fresh.process(self.state, lambda: service, Mock(), now=0)
                fresh.process(self.state, lambda: service, Mock(), now=0)
                insert = service.playlistItems.return_value.insert
                self.assertEqual(insert.call_count, int(not exists))
                if not exists:
                    self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["playlistId"], fresh.DESTINATIONS[key])
                self.assertFalse(self.state["new_upload_playlists"])
                service.playlists.return_value.insert.assert_not_called()

    def test_wrong_owner_privacy_and_renamed_playlist_never_write(self):
        for options in ({"owner": "other"}, {"public": False}, {"list_public": False}, {"list_title": "Other"}):
            self.state.clear()
            self.enqueue()
            service = self.youtube(**options)
            fresh.process(self.state, lambda: service, Mock(), now=0)
            service.playlistItems.return_value.insert.assert_not_called()
            self.assertIn(SOURCE, self.state["new_upload_playlists"])

    def test_uncertain_write_holds_until_readback_without_retrying_insert(self):
        self.enqueue()
        service = self.youtube()
        insert = service.playlistItems.return_value.insert
        insert.return_value.execute.side_effect = TimeoutError
        with self.assertRaises(fresh.ReviewRequired):
            fresh.process(self.state, lambda: service, Mock(), now=0)
        self.assertIn("pending_write", self.store.data)
        with self.assertRaises(fresh.ReviewRequired):
            fresh.process(self.state, lambda: service, Mock(), now=fresh.RETRY_SECONDS)
        service.playlistItems.return_value.list.side_effect = None
        service.playlistItems.return_value.list.return_value.execute.return_value = {"items": [{"id": "present"}]}
        fresh.process(self.state, lambda: service, Mock(), now=fresh.RETRY_SECONDS)
        insert.assert_called_once()
        self.assertNotIn("pending_write", self.store.data)
        self.assertFalse(self.state["new_upload_playlists"])

    def test_ai_only_runs_for_anchored_ambiguity_and_rejects_invented_evidence(self):
        self.enqueue(AMBIGUOUS)
        service = self.youtube()
        with patch.dict(os.environ, {"ARVAN_API_KEY": "test"}), \
             patch.object(fresh.classifier, "request_classification", return_value={
                 SOURCE: {"clubs": ["صنعت نفت"], "topic": "interview", "evidence": "ادعای ساخته شده"},
             }) as model:
            fresh.process(self.state, lambda: service, Mock(), now=0)
        self.assertEqual(model.call_args.kwargs, {"max_calls": 1, "token_limit": 600})
        service.playlistItems.return_value.insert.assert_not_called()

    def test_retry_backoff_and_attempt_budget(self):
        self.enqueue()
        service = self.youtube(public=False)
        with patch.object(fresh, "ATTEMPT_CAP", 2):
            fresh.process(self.state, lambda: service, Mock(), now=0)
            fresh.process(self.state, lambda: service, Mock(), now=1)
            service.videos.return_value.list.assert_called_once()
            fresh.process(self.state, lambda: service, Mock(), now=fresh.RETRY_SECONDS)
        self.assertEqual(service.videos.return_value.list.call_count, 2)
        self.assertEqual(self.state["new_upload_playlist_review"], [SOURCE])
        self.assertFalse(self.state["new_upload_playlists"])

