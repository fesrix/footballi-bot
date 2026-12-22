from copy import deepcopy
import os
import time
import unittest
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import preinsert_recovery as recovery
from telegram_fixtures import owner_card
from telegram_review import TelegramReview


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "GITHUB_WORKFLOW_REF": "fesrix/footballi-bot/.github/workflows/uploader.yml@refs/heads/main",
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "23",
            "FOOTBALLI_TELEGRAM_CHECKPOINT": "true", "FOOTBALLI_ORIGINALS_ONLY": "true",
            "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
        })
        env.start()
        self.addCleanup(env.stop)
        self.item = dict(url="https://footballi.net/video/1084071", title="گفتگو با مربی تیم نمونه",
                         exact_mp4=True, source="footballi_web", mp4_url="https://cdn.oddrun.ir/test.mp4",
                         pending_publication_measurement={"format": "main"}, is_short=False)
        self.card = owner_card(self.item, "a" * 64)
        self.card.update(status="upload_uncertain", upload_reconciliation="website_source_tag_v1")
        self.review = dict(offset=0, items={recovery.SOURCE: self.card})
        self.state = dict(pending_queue=[self.item], telegram_review=self.review)
        self.assertNotEqual(recovery.PROOF, recovery.fingerprint(self.card, self.item))
        proof = patch.object(recovery, "PROOF", recovery.fingerprint(self.card, self.item))
        proof.start()
        self.addCleanup(proof.stop)
        self.client = Mock()
        self.channel = dict(id=recovery.CHANNEL, contentDetails={"relatedPlaylists": {"uploads": "UUtest"}})
        self.client.channels().list().execute.return_value = dict(items=[self.channel])
        self.row = dict(snippet=dict(position=0, publishedAt="2026-12-22T12:00:00Z"),
                        contentDetails=dict(videoId="abcdefghijk"))
        self.client.playlistItems().list().execute.return_value = dict(items=[self.row])
        self.video = dict(id="abcdefghijk", status=dict(privacyStatus="private"),
                          snippet=dict(channelId=recovery.CHANNEL, title="تمرین تیم نمونه",
                                       tags=["training"], description=""))
        self.client.videos().list().execute.return_value = dict(items=[self.video])
        self.factory = Mock(return_value=self.client)
        self.message = {"message_id": 5, "date": int(time.time()), "text": "/retry 1084071 absent",
                        "from": {"id": 91}, "chat": {"type": "private", "id": 91}}

    def poll(self):
        bot = TelegramReview("fixture", 91)
        bot.call = Mock(return_value=[dict(update_id=self.review["offset"] + 1, message=self.message)])
        saved = []
        bot.poll(self.state, lambda: saved.append(deepcopy(self.state)),
                 retry_handler=lambda: recovery.request(self.state, self.factory))
        self.assertEqual(saved, [self.state])
        self.client.videos().insert.assert_not_called()

    def test_private_command_requeues_once_and_defers_both_workers(self):
        original = deepcopy(self.card["approval"])
        self.poll()
        self.assertEqual(self.card["status"], "approved")
        self.assertEqual(self.card["approval"], original)
        self.assertIn("اجرای بعدی", self.review["receipts"]["5"])
        self.assertNotIn("pending_publication_measurement", self.item)
        self.assertIsNone(uploader.approved_large_media_retry(self.item, self.state))
        with patch.object(uploader, "save_state"), \
             patch.object(uploader, "platform_upload_block", return_value=None), \
             patch.object(uploader, "daily_publishing_counts", return_value={}), \
             patch.object(uploader, "publish_candidate") as publish:
            uploader.process_queue(self.client, self.state, {}, "day", set(), set(), set(), ".",
                                   time.monotonic()+500, priority_only=True)
            publish.assert_not_called()
        os.environ["GITHUB_RUN_ID"] = "24"
        self.assertTrue(uploader.approved_large_media_retry(self.item, self.state))
        self.poll()
        self.card.update(status="upload_uncertain", upload_reconciliation="website_source_tag_v1")
        self.item["pending_publication_measurement"] = {"format": "main"}
        self.item.pop("download_failures")
        self.poll()
        self.assertEqual(self.card["status"], "upload_uncertain")
        self.factory.assert_called_once()

    def test_main_checkpoints_before_any_upload(self):
        bot = TelegramReview("fixture", 91)
        bot.call = Mock(return_value=[dict(update_id=1, message=self.message)])
        with patch.object(uploader, "load_state", return_value=self.state), \
             patch.object(uploader.originals, "reconsider_recent_exclusions", return_value=0), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=bot), \
             patch.object(uploader, "get_youtube_client", self.factory), \
             patch.object(uploader.telegram, "checkpoint", side_effect=RuntimeError("offline stop")), \
             patch.object(uploader, "save_state") as save:
            self.state["originals_exclusions"] = {}
            with self.assertRaisesRegex(RuntimeError, "offline stop"):
                uploader.main()
            save.assert_not_called()
        self.assertEqual(self.card["preinsert_retry_run"], "23")
        self.assertEqual(self.review["offset"], 2)
        bot.call.assert_called_once()
        self.client.videos().insert.assert_not_called()

    def test_authority_and_exact_command(self):
        original = self.message
        for change in ({"from": {"id": 12}}, {"chat": {"type": "group", "id": 91}},
                       {"forward_origin": {}}, {"date": 1}, {"text": "/retry 1084072 absent"},
                       {"text": "/retry 1084071"}):
            self.message = {**original, **change}
            self.poll()
        self.message = original
        for key, value in (("GITHUB_REF", "refs/heads/test"), ("FOOTBALLI_TELEGRAM_PREVIEW_ONLY", "true"),
                           ("FOOTBALLI_TELEGRAM_CHECKPOINT", "false")):
            with patch.dict(os.environ, {key: value}):
                self.poll()
        self.factory.assert_not_called()

    def test_evidence_drift_and_duplicates(self):
        for target, changes in ((self.card, {"sha256": "b"*64}), (self.card, {"status": "published"}),
                                (self.card["approval"], {"audio_rights_confirmed": False}),
                                (self.item, {"mp4_url": "https://cdn.oddrun.ir/other.mp4"}),
                                (self.state, {"uploaded_urls": [self.item["url"]]}),
                                (self.state, {"pending_queue": [self.item, self.item]})):
            with patch.dict(target, changes):
                self.poll()
        self.factory.assert_not_called()

    def test_private_unlisted_public_and_missing_evidence(self):
        for visibility in ("private", "unlisted", "public"):
            self.video["status"]["privacyStatus"] = visibility
            for changes in ({"tags": ["FootballiUpload" + self.card["button_id"]]},
                            {"description": self.item["url"]}, {"title": self.item["title"]},
                            {"tags": []}, {"channelId": "other"}):
                with patch.dict(self.video["snippet"], changes):
                    self.poll()
                    self.assertEqual(self.card["status"], "upload_uncertain")
        with patch.dict(self.channel, id="other"):
            self.poll()
        with patch.dict(self.row["snippet"], publishedAt="2026-12-22T15:00:00Z"):
            self.poll()
        self.client.videos().list().execute.return_value = {"items": []}
        self.poll()
        self.client.channels().list().execute.side_effect = TimeoutError()
        self.poll()
        self.assertEqual(self.card["status"], "upload_uncertain")
