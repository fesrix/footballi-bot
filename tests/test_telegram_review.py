import copy
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import originals_policy as policy
import telegram_review as telegram


@patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY": "true",
                          "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "",
                          "FOOTBALLI_TELEGRAM_CHECKPOINT": ""})
class TelegramReviewTests(unittest.TestCase):
    def setUp(self):
        self.source = {"url": "https://footballi.net/video/1234/behind-the-scenes",
                       "title": "گفتگوی اختصاصی | پشت خط", "mp4_url": "https://media.example/video.mp4",
                       "learning_factor": 1, "is_short": False}
        self.key = telegram.source_id(self.source)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "video.mp4"
        self.path.write_bytes(b"original")
        self.reviewer = telegram.TelegramReview("unused", 8)
        self.card = telegram.prepare_card(self.source, "عنوان", (1280, 720, 240, False),
                                          policy.file_sha256(self.path), "عنوان برنامه در منبع آمده است")
        self.card["message_id"] = 99
        self.state = {"telegram_review": {"offset": 0, "items": {self.key: self.card}}}

    def callback(self, action="a", owner=8, message_id=99):
        return {"id": "query", "from": {"id": owner},
                "message": {"message_id": message_id, "chat": {"id": 8, "type": "private"}},
                "data": f"{action}:{self.card['button_id']}"}

    def approve(self):
        self.reviewer.decide(telegram.review_state(self.state), self.callback())

    def test_only_owner_can_decide_and_first_decision_wins(self):
        review = telegram.review_state(self.state)
        self.reviewer.decide(review, self.callback(owner=2))
        self.reviewer.decide(review, self.callback(message_id=28))
        self.assertEqual(self.card["status"], "waiting")
        self.reviewer.decide(review, self.callback("r"))
        self.approve()
        self.assertEqual(self.card["status"], "rejected")
        self.assertEqual(telegram.rejected_sources(self.state), {self.key})
        self.assertNotIn(self.key, telegram.approvals_for(self.state))

    def test_poll_saves_before_acknowledging_and_can_replay_after_cutoff(self):
        original = copy.deepcopy(self.state)
        update = {"update_id": 42, "callback_query": self.callback()}
        with patch.object(self.reviewer, "call", return_value=[update]) as api:
            with self.assertRaises(OSError):
                self.reviewer.poll(self.state, Mock(side_effect=OSError))
            self.assertEqual([call.args[0] for call in api.call_args_list], ["getUpdates"])
        order = Mock()
        order.api.side_effect = [[update], True]
        with patch.object(self.reviewer, "call", order.api):
            self.reviewer.poll(original, order.persist)
        self.assertEqual([call[0] for call in order.mock_calls], ["api", "persist", "api"])
        self.assertEqual(original["telegram_review"]["offset"], 43)
        self.assertEqual(original["telegram_review"]["items"][self.key]["status"], "approved")

    def test_decision_batch_ack_retries_when_keyboard_was_never_sent(self):
        # A card was sent, but the separate reply-keyboard send timed out.
        with patch.object(self.reviewer, "call", return_value=None):
            self.reviewer.refresh_keyboard(self.state)
        review = telegram.review_state(self.state)
        self.assertFalse(review.get("keyboard_codes"))
        code = self.card["button_id"][:12].upper()
        update = {"update_id": 44, "message": {
            "message_id": 100, "from": {"id": 8}, "chat": {"id": 8, "type": "private"},
            "text": f"تأیید {code}"}}
        snapshots = []
        with patch.object(self.reviewer, "call", return_value=[update]):
            self.reviewer.poll(self.state, lambda: snapshots.append(copy.deepcopy(self.state)))
        self.assertEqual(self.card["status"], "approved")
        self.assertTrue(snapshots[0]["telegram_review"]["keyboard_decisions_pending"])
        self.assertEqual(len(review["receipts"]), 1)
        # A failure sending the summary must retain the obligation, independent
        # of the individual receipt; next run sends exactly one acknowledgement.
        with patch.object(self.reviewer, "call", return_value={"message_id": 102}):
            self.reviewer.flush_receipts(self.state, time.monotonic() + 30)
        self.assertFalse(review["receipts"])
        with patch.object(self.reviewer, "call", side_effect=[None, {"message_id": 103}]) as api:
            self.reviewer.refresh_keyboard(self.state)
            self.assertTrue(review["keyboard_decisions_pending"])
            self.reviewer.refresh_keyboard(self.state)
            self.reviewer.refresh_keyboard(self.state)
            self.assertEqual(api.call_count, 2)
            for call in api.call_args_list:
                self.assertEqual(call.kwargs["text"], "تصمیم‌های این صفحه‌کلید پردازش شدند.")
                self.assertEqual(call.kwargs["reply_markup"], {"remove_keyboard": True})
        self.assertFalse(review.get("keyboard_decisions_pending"))

    def test_non_owner_and_stale_decisions_do_not_create_batch_obligation(self):
        review = telegram.review_state(self.state)
        update = {"update_id": 45, "callback_query": self.callback(owner=4)}
        with patch.object(self.reviewer, "call", side_effect=[[update], True]):
            self.reviewer.poll(self.state, Mock())
        self.assertEqual(self.card["status"], "waiting")
        self.assertFalse(review.get("keyboard_decisions_pending"))
        self.approve()
        update = {"update_id": 46, "callback_query": self.callback()}
        with patch.object(self.reviewer, "call", side_effect=[[update], True]):
            self.reviewer.poll(self.state, Mock())
        self.assertFalse(review.get("keyboard_decisions_pending"))
        with patch.object(self.reviewer, "call") as api:
            self.reviewer.refresh_keyboard(self.state)
        api.assert_not_called()

    def test_acknowledgement_waits_until_remaining_card_is_decided(self):
        other = copy.deepcopy(self.card)
        second_key = "footballi:9999"
        other["button_id"] = telegram.approval_button(second_key, other["sha256"], other["generation"])
        other["message_id"] = 199
        review = telegram.review_state(self.state)
        review["items"][second_key] = other
        update = {"update_id": 47, "callback_query": self.callback()}
        with patch.object(self.reviewer, "call", side_effect=[[update], True]):
            self.reviewer.poll(self.state, Mock())
        self.assertTrue(review["keyboard_decisions_pending"])
        with patch.object(self.reviewer, "call", return_value={"message_id": 200}) as api:
            self.reviewer.refresh_keyboard(self.state)
        self.assertIn("keyboard", api.call_args.kwargs["reply_markup"])
        self.assertTrue(review["keyboard_decisions_pending"])
        code = other["button_id"][:12].upper()
        update = {"update_id": 48, "message": {
            "message_id": 201, "from": {"id": 8}, "chat": {"id": 8, "type": "private"}, "text": f"رد {code}"}}
        with patch.object(self.reviewer, "call", return_value=[update]):
            self.reviewer.poll(self.state, Mock())
        self.assertEqual(other["status"], "rejected")
        with patch.object(self.reviewer, "call", return_value={"message_id": 202}) as api:
            self.reviewer.refresh_keyboard(self.state)
        self.assertEqual(api.call_args.kwargs["reply_markup"], {"remove_keyboard": True})
        self.assertFalse(review.get("keyboard_decisions_pending"))

    def test_failed_send_keeps_same_button_for_retry(self):
        self.card.pop("message_id")
        with patch.object(self.reviewer, "call", side_effect=[None, {"message_id": 99}]) as api:
            self.assertFalse(self.reviewer.send_card(self.card))
            self.assertTrue(self.reviewer.send_card(self.card))
            self.assertEqual(api.call_args_list[0], api.call_args_list[1])

    def test_excluded_content_never_downloads_for_review(self):
        self.state["originals_waiting"] = [
            {**self.source, "title": "خلاصه بازی پرسپولیس", "originals_decision": "editorial_approval_missing"}
        ]
        with patch.object(uploader, "download_candidate") as download:
            uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                              time.monotonic() + 180)
        download.assert_not_called()

    def test_proposes_verified_footballi_file(self):
        self.state["telegram_review"]["items"].clear()
        self.state["originals_waiting"] = [{**self.source, "originals_decision": "editorial_approval_missing"}]
        with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 233)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
             patch.object(policy, "audit_with_ai", return_value="approved"), \
             patch.object(policy, "file_sha256", return_value=self.card["sha256"]), \
             patch.object(telegram, "checkpoint"), patch.object(self.reviewer, "send_card", return_value=True):
            uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                              time.monotonic() + 180)
        proposal = telegram.review_state(self.state)["items"][self.key]
        self.assertIn("پُشتِ خَط", proposal["card"])
        self.assertIn("233", proposal["card"])

    def test_fan_reaction_gets_telegram_slot_ahead_of_other_content(self):
        self.state["telegram_review"]["items"].clear()
        ordinary = {**self.source, "title": "گزارش اختصاصی فوتبالی",
                    "originals_decision": "editorial_approval_missing"}
        fan = {**ordinary, "url": "https://footballi.net/video/1235",
               "title": "واکنش هواداران استقلال به گل اول", "description": "حواشی بازی و گل اول"}
        self.state["originals_waiting"] = [ordinary, fan]
        with patch.object(uploader, "MAX_TELEGRAM_PROPOSALS_PER_RUN", 1), \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
             patch.object(policy, "audit_with_ai", return_value="ai_unconfirmed"), \
             patch.object(policy, "file_sha256", return_value=self.card["sha256"]), \
             patch.object(telegram, "checkpoint"), patch.object(self.reviewer, "send_card", return_value=True) as send:
            uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                              time.monotonic() + 180)
        send.assert_called_once()
        proposal = send.call_args.args[0]
        self.assertIn("هواداران و واکنش‌ها", proposal["card"])
        self.assertEqual(proposal["status"], "waiting")

    def test_send_limit_preserves_remaining_candidates_for_next_run(self):
        self.state["telegram_review"]["items"].clear()
        self.state["originals_waiting"] = [
            {**self.source, "url": f"https://footballi.net/video/{2000 + i}",
             "originals_decision": "editorial_approval_missing"}
            for i in range(12)
        ]

        def send_card(item):
            item["message_id"] = 101 + len(self.state["telegram_review"]["items"])
            return True

        with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 233)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
             patch.object(policy, "audit_with_ai", return_value="approved"), \
             patch.object(policy, "file_sha256", return_value=self.card["sha256"]), \
             patch.object(telegram, "checkpoint"), patch.object(self.reviewer, "send_card", side_effect=send_card) as send:
            uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                              time.monotonic() + 180)
            self.assertEqual(send.call_count, 10)
            self.assertEqual(len(self.state["originals_waiting"]), 12)
            uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                              time.monotonic() + 180)
        self.assertEqual(send.call_count, 12)
        self.assertEqual(len(self.state["telegram_review"]["items"]), 12)

    def test_old_card_remains_actionable_when_outside_keyboard(self):
        review = telegram.review_state(self.state)
        self.card["message_id"] = 1
        for i in range(telegram.KEYBOARD_REVIEW_ROWS):
            source = {**self.source, "url": f"https://footballi.net/video/{3000 + i}"}
            item = telegram.prepare_card(source, "عنوان", (1280, 720, 240, False),
                                         self.card["sha256"], "نشانهٔ تولید")
            item["message_id"] = 100 + i
            review["items"][telegram.source_id(source)] = item
        with patch.object(self.reviewer, "call", return_value={}):
            self.reviewer.refresh_keyboard(self.state)
        code = self.card["button_id"][:12].upper()
        self.assertNotIn(code, review["keyboard_codes"])
        self.assertEqual(review["keyboard_waiting"], telegram.KEYBOARD_REVIEW_ROWS + 1)
        update = {"update_id": 74, "message": {"from": {"id": 8}, "chat": {"id": 8, "type": "private"},
                                               "message_id": 501, "text": f"تأیید {code}"}}
        with patch.object(self.reviewer, "call", return_value=[update]):
            self.reviewer.poll(self.state, Mock())
        self.assertEqual(self.card["status"], "approved")

    def test_refresh_of_held_website_video_allows_older_source_page(self):
        source = {**self.source, "source": "footballi_web", "download_failures": 1}
        self.approve()
        self.state["seen_mp4s"] = []
        with patch.object(uploader, "extract_video_page_details", return_value=None) as refresh, \
             patch.object(uploader.media_utils, "download_file", return_value=True):
            uploader.download_candidate(source, str(self.path), self.state, time.monotonic() + 200)
        self.assertTrue(refresh.call_args.kwargs["allow_existing"])

    def publish(self, youtube, *, short=False, audit="approved"):
        self.state.update(pending_queue=[self.source], daily_uploads={}, uploaded_urls=[],
                          seen_mp4s=[], uploaded_titles=[], seen_raw_titles=[],
                          last_run={"uploads": {}, "learning": {}})
        with patch.object(policy, "audit_with_ai", return_value=audit), \
             patch.object(uploader, "call_generate_seo", return_value={"title": self.source["title"]}), \
             patch.object(uploader, "MediaFileUpload"), patch.object(uploader, "save_state"), \
             patch.object(uploader, "call_prepare_thumbnail"), patch.object(uploader, "add_video_to_playlists"):
            return uploader.publish_candidate(youtube, self.state, {"revision": "test"}, "today", self.source,
                                              "SHORTS" if short else "VIDEO", short, False,
                                              str(self.path), "", None, time.monotonic() + 120)

    def test_public_upload_for_both_formats(self):
        for short in (False, True):
            self.card["status"] = "waiting"
            self.approve()
            youtube = Mock()
            youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": "video123"}
            self.assertTrue(self.publish(youtube, short=short))
            body = youtube.videos.return_value.insert.call_args.kwargs["body"]
            self.assertEqual(body["status"]["privacyStatus"], "public")
            self.assertIn("پُشتِ خَط", body["snippet"]["title"])
            self.assertEqual(self.card["status"], "published")

    def test_confirmed_website_upload_queues_archive_assignment_for_both_formats(self):
        import new_upload_playlists as playlists

        self.source["title"] = "مصاحبه با سرمربی صنعت نفت آبادان پس از تمرین"
        for short, video_id in ((False, "fixture0001"), (True, "fixture0002")):
            self.card["status"] = "waiting"
            self.approve()
            youtube = Mock()
            youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": video_id}
            with patch.object(playlists, "trusted_workflow", return_value=True):
                self.assertTrue(self.publish(youtube, short=short))
            self.assertIn(video_id, self.state["new_upload_playlists"])
            youtube.playlistItems.assert_not_called()

    def test_futsal_confirmed_upload_through_assignment_for_both_formats(self):
        import new_upload_playlists as fresh
        from test_archive_playlist_worker import api, record

        self.source["title"] = "نشست خبری پس از دیدار گهر زمین و گیتی پسند"
        for short, key in ((False, "fixture0001"), (True, "fixture0002")):
            self.card["status"] = "waiting"
            self.approve()
            yt = api(videos=[record(key, self.source["title"])],
                     playlists=[record("PLTpDdHE7GA5A", fresh.FUTSAL_TITLE)])
            yt.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": key}
            with patch.object(fresh, "trusted_workflow", return_value=True), \
                 patch.dict(fresh.os.environ, FOOTBALLI_NEW_UPLOAD_PLAYLISTS_LIVE="true"), \
                 patch.object(fresh, "GitArchiveState", return_value=Mock(data={})), \
                 patch.object(uploader, "load_state", return_value=self.state), \
                 patch.object(uploader, "get_youtube_client", return_value=yt), \
                 patch.object(uploader, "save_state"):
                self.assertTrue(self.publish(yt, short=short))
                yt.playlistItems.assert_not_called()
                fresh.main()
                fresh.main()
                insert = yt.playlistItems.return_value.insert
                insert.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual((snippet["playlistId"], snippet["resourceId"]["videoId"]), ("PLTpDdHE7GA5A", key))

    def test_coach_press_from_original_description(self):
        import new_upload_playlists as fresh
        from test_archive_playlist_worker import api, record

        self.source["title"] = "انتقاد حمید مطهری از وضعیت چمن ورزشگاه غدیر"
        self.source["source_editorial_description"] = "نشست خبری حمید مطهری سرمربی فولاد بعد از مساوی با استقلال خوزستان"
        for short, key in ((False, "fixture0001"), (True, "fixture0002")):
            self.card["status"] = "waiting"
            self.approve()
            yt = api(videos=[record(key, self.source["title"])],
                     playlists=[record("PLO89Hq4tKt8s", fresh.COACH_PRESS_TITLE)])
            yt.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": key}
            with patch.object(fresh, "trusted_workflow", return_value=True), \
                 patch.dict(fresh.os.environ, FOOTBALLI_NEW_UPLOAD_PLAYLISTS_LIVE="true"), \
                 patch.object(fresh, "GitArchiveState", return_value=Mock(data={})), \
                 patch.object(uploader, "load_state", return_value=self.state), \
                 patch.object(uploader, "get_youtube_client", return_value=yt), \
                 patch.object(uploader, "save_state"):
                self.assertTrue(self.publish(yt, short=short))
                yt.playlistItems.assert_not_called()
                fresh.main()
                fresh.main()
                insert = yt.playlistItems.return_value.insert
                insert.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual((snippet["playlistId"], snippet["resourceId"]["videoId"]), ("PLO89Hq4tKt8s", key))

    def test_approved_card_still_rejects_changed_file(self):
        self.approve()
        youtube = Mock()
        self.path.write_bytes(b"changed")
        self.assertFalse(self.publish(youtube))
        self.assertEqual(self.card["status"], "file_changed")
        self.assertNotIn(self.key, telegram.approvals_for(self.state))
        youtube.videos.assert_not_called()
        self.assertNotIn("new_upload_playlists", self.state)

    def test_failed_preinsert_checkpoint_preserves_approval_for_one_retry(self):
        self.approve()
        before = copy.deepcopy(self.card["approval"])
        yt = Mock()
        insert = yt.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": "recovered"}
        with patch.object(telegram, "checkpoint", side_effect=subprocess.TimeoutExpired("git", 25)):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.publish(yt)
        insert.assert_not_called()
        self.assertEqual(self.card["status"], "approved")
        self.assertEqual(self.card["approval"], before)
        self.assertNotIn("pending_publication_measurement", self.source)
        self.assertIn("آپلود شروع نشده", self.card["notice"])
        self.assertTrue(self.publish(yt))
        self.assertFalse(self.publish(yt))
        insert.assert_called_once()

    def test_lost_push_acknowledgement_requires_exact_head(self):
        with patch.object(telegram.subprocess, "run", side_effect=[
                subprocess.TimeoutExpired("push", 25), None]) as run, \
             patch.object(telegram.subprocess, "check_output", return_value=b"same-commit"), \
             patch.object(telegram.time, "sleep"):
            telegram._push_checkpoint()
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["push", "fetch"])

    def _checkpoint_race(self, concurrent_state):
        self.approve()
        yt = Mock()
        insert = yt.videos.return_value.insert
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = root / "runner"
            remote = root / "remote"
            def git(directory, *args):
                return subprocess.check_output(["git", *args], cwd=directory, stderr=subprocess.PIPE)
            git(root, "init", "-b", "main", "other")
            other = root / "other"
            git(other, "config", "user.email", "fixture@example.invalid")
            git(other, "config", "user.name", "test")
            name = "uploaded_matches.json"
            (other / name).write_text("{}")
            git(other, "add", name)
            git(other, "commit", "-m", "base")
            git(root, "clone", "--bare", str(other), str(remote))
            git(root, "clone", "--depth=1", remote.as_uri(), str(runner))
            git(runner, "config", "user.email", "fixture@example.invalid")
            git(runner, "config", "user.name", "test")
            def save(state):
                (runner / name).write_text(json.dumps(state))
            def remote_state():
                return json.loads(git(remote, "show", "main:" + name))
            def sent(**kwargs):
                saved = remote_state()["telegram_review"]["items"][self.key]
                self.assertEqual(saved["status"], "upload_uncertain")
                return Mock(next_chunk=Mock(return_value=(None, {"id": "success"})))
            insert.side_effect = sent
            old_dir = os.getcwd()
            try:
                os.chdir(runner)
                real_checkpoint = telegram.checkpoint
                with patch.dict(os.environ, FOOTBALLI_TELEGRAM_CHECKPOINT="true"), \
                     patch.object(telegram.time, "sleep"), \
                     patch.object(telegram, "checkpoint", side_effect=lambda state, _: real_checkpoint(state, save)):
                    path = name if concurrent_state else "unrelated.txt"
                    (other / path).write_text('{"other_decision":true}')
                    git(other, "add", path)
                    git(other, "commit", "-m", "concurrent change")
                    git(other, "push", str(remote), "main")
                    if concurrent_state:
                        with self.assertRaisesRegex(RuntimeError, "Concurrent queue"):
                            self.publish(yt)
                        insert.assert_not_called()
                        self.assertEqual(remote_state(), {"other_decision": True})
                        self.assertEqual(self.card["status"], "approved")
                    else:
                        self.assertTrue(self.publish(yt))
                        self.assertFalse(self.publish(yt))
                        insert.assert_called_once()
                        self.assertEqual(git(remote, "show", "main:" + path), b'{"other_decision":true}')
            finally:
                os.chdir(old_dir)

    def test_concurrent_main_checkpoint_at_upload_boundary(self):
        self._checkpoint_race(False)

    def test_concurrent_decision_blocks_stale_checkpoint(self):
        self._checkpoint_race(True)

    def test_uncertain_upload_reconciles_without_inserting_again(self):
        self.approve()
        youtube = Mock()
        youtube.videos.return_value.insert.return_value.next_chunk.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.publish(youtube)
        self.assertEqual(self.card["status"], "upload_uncertain")
        self.assertFalse(self.publish(youtube))
        self.assertNotIn("new_upload_playlists", self.state)
        self.assertEqual(youtube.videos.return_value.insert.call_count, 1)
        uploader.reconcile_telegram_uploads(self.state, [])
        self.assertEqual(self.card["status"], "upload_uncertain")
        self.state["published_metadata"] = {}
        uploader.reconcile_telegram_uploads(self.state, [{"public": True, "video_id": "video123",
            "title": "عنوان", "description": f"Footballi ID: {self.card['button_id']}"}])
        self.assertEqual(self.card["status"], "published")
        self.assertEqual(self.state["pending_queue"], [])

    @patch.dict("os.environ", {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "true"})
    def test_preview_approval_cannot_authorize_publication(self):
        self.card["preview"] = True
        self.approve()
        self.assertNotIn(self.key, telegram.approvals_for(self.state))
        youtube = Mock()
        self.assertFalse(self.publish(youtube))
        youtube.videos.assert_not_called()

    @patch.dict("os.environ", {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "true"})
    def test_preview_probe_is_sent_once_and_cannot_approve_a_video(self):
        with patch.object(self.reviewer, "call", return_value={"message_id": 100}) as api:
            persist = Mock()
            self.reviewer.send_preview_probe(self.state, persist)
            self.reviewer.send_preview_probe(self.state, persist)
        persist.assert_called_once()
        api.assert_called_once()
        probe = telegram.review_state(self.state)["items"]["telegram:feedback"]
        callback = self.callback(message_id=100)
        callback["data"] = f"a:{probe['button_id']}"
        self.reviewer.decide(telegram.review_state(self.state), callback)
        self.assertEqual(probe["status"], "approved")
        self.assertNotIn("telegram:feedback", telegram.approvals_for(self.state))

    def test_keyboard_sends_visible_action_and_confirms_after_checkpoint(self):
        code = self.card["button_id"][:12].upper()
        with patch.object(self.reviewer, "call", return_value={}) as api:
            self.reviewer.refresh_keyboard(self.state)
            self.assertEqual(api.call_args.kwargs["reply_markup"]["keyboard"],
                             [[f"تأیید {code}", f"رد {code}"]])
        message = {"from": {"id": 8}, "chat": {"id": 8, "type": "private"},
                   "message_id": 101, "text": f"تأیید {code}"}
        persist = Mock()
        with patch.object(self.reviewer, "call", return_value=[{"update_id": 57, "message": message}]) as api:
            self.reviewer.poll(self.state, persist)
            api.assert_called_once()
            self.assertIn("message", api.call_args.kwargs["allowed_updates"])
        persist.assert_called_once()
        self.assertEqual(self.card["status"], "approved")
        self.assertIn("101", self.state["telegram_review"]["receipts"])
        with patch.object(self.reviewer, "call", side_effect=[None, {"message_id": 102}]) as api:
            self.reviewer.flush_receipts(self.state, time.monotonic() + 90)
            self.assertIn("101", self.state["telegram_review"]["receipts"])
            self.reviewer.flush_receipts(self.state, time.monotonic() + 90)
        self.assertEqual(api.call_args.kwargs["reply_parameters"]["message_id"], 101)
        self.assertEqual(self.state["telegram_review"]["receipts"], {})

    def test_official_link_enters_exact_file_pipeline_with_seo(self):
        url = self.source["url"]
        incoming = {"update_id": 80, "message": {"from": {"id": 8},
            "chat": {"id": 8, "type": "private"}, "message_id": 141, "text": url + "?tracking=1"}}
        with patch.object(self.reviewer, "call", return_value=[incoming]):
            self.reviewer.poll(self.state, Mock())
        self.assertEqual(telegram.review_state(self.state)["link_requests"][self.key]["url"], url)
        request_path = self.path.with_name("telegram-request.mp4")
        request_path.write_bytes(self.path.read_bytes())
        with patch.object(uploader, "extract_video_page_details", return_value=self.source) as fetch, \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 230)):
            items = uploader.prepare_telegram_link_requests(self.reviewer, self.state, str(self.path.parent),
                                                             time.monotonic() + 300)
        fetch.assert_called_once_with(url, allow_existing=True)
        self.assertEqual(len(items), 1)
        self.assertEqual(telegram.approvals_for(self.state)[self.key]["sha256"], policy.file_sha256(self.path))
        youtube = Mock()
        youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": "video123"}
        self.assertTrue(self.publish(youtube))
        body = youtube.videos.return_value.insert.call_args.kwargs["body"]
        self.assertIn("پُشتِ خَط", body["snippet"]["title"])
        self.assertIn(url, body["snippet"]["description"])
        with patch.object(self.reviewer, "call", return_value={}) as api:
            self.reviewer.flush_notices(self.state, time.monotonic() + 90)
        self.assertEqual(api.call_args.kwargs["reply_parameters"]["message_id"], 141)
        self.assertIn("https://www.youtube.com/watch?v=video123", api.call_args.kwargs["text"])

    def test_untrusted_sender_or_non_footballi_links_do_not_enqueue(self):
        incoming = {"update_id": 81, "message": {"from": {"id": 7},
            "chat": {"id": 8, "type": "private"}, "message_id": 142, "text": self.source["url"]}}
        with patch.object(self.reviewer, "call", return_value=[incoming]):
            self.reviewer.poll(self.state, Mock())
        self.reviewer.register_link(self.state, "https://footballi.net.evil.test/video/1234", 143)
        self.assertFalse(telegram.review_state(self.state).get("link_requests"))

    def test_corrected_telegram_link_replaces_failed_request_and_resumes_preparation(self):
        review = telegram.review_state(self.state)
        wrong_url = "https://footballi.net/video/1234"
        self.reviewer.register_link(self.state, wrong_url, 150)
        with patch.object(uploader, "extract_video_page_details", return_value=None):
            self.assertEqual(uploader.prepare_telegram_link_requests(
                self.reviewer, self.state, str(self.path.parent), time.monotonic() + 300,
            ), [])
        self.assertGreater(review["link_requests"][self.key]["retry_at"], time.time())
        self.assertIn("150", review["receipts"])

        corrected_url = self.source["url"]
        update = {"update_id": 84, "message": {"from": {"id": 8},
                  "chat": {"id": 8, "type": "private"}, "message_id": 151, "text": corrected_url}}
        with patch.object(self.reviewer, "call", return_value=[update]):
            self.reviewer.poll(self.state, Mock())
        self.assertEqual(review["link_requests"], {self.key: {"url": corrected_url, "message_id": 151}})
        self.assertNotIn("150", review["receipts"])
        self.assertIn("به‌روزرسانی شد", review["receipts"]["151"])

        self.path.with_name("telegram-request.mp4").write_bytes(self.path.read_bytes())
        with patch.object(uploader, "extract_video_page_details", return_value=self.source) as fetch, \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)):
            prepared = uploader.prepare_telegram_link_requests(
                self.reviewer, self.state, str(self.path.parent), time.monotonic() + 300,
            )
        fetch.assert_called_once_with(corrected_url, allow_existing=True)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(review["link_requests"], {})
        self.assertEqual(review["items"][self.key]["request_message_id"], 151)

    def test_fresh_link_request_can_retry_old_title_duplicate(self):
        self.card.update(status="duplicate")
        self.assertIn("درخواست انتشار ثبت شد", self.reviewer.register_link(self.state, self.source["url"], 152))
        self.path.with_name("telegram-request.mp4").write_bytes(self.path.read_bytes())
        with patch.object(uploader, "extract_video_page_details", return_value=self.source), \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)):
            pending = uploader.prepare_telegram_link_requests(self.reviewer, self.state, str(self.path.parent),
                                                              time.monotonic() + 300)
        self.assertEqual(len(pending), 1)
        self.assertEqual(telegram.approval_route(self.state, self.source), "manual_link")

    def test_fresh_link_cannot_retry_known_file_or_known_source(self):
        self.card.update(status="duplicate", duplicate_kind="file", result="فایل تکراری")
        self.assertEqual(self.reviewer.register_link(self.state, self.source["url"], 152), "فایل تکراری")
        self.card.pop("duplicate_kind")
        self.state["uploaded_urls"] = [self.source["url"]]
        self.assertIn("قبلاً منتشر", self.reviewer.register_link(self.state, self.source["url"], 153))
        self.assertNotIn("link_requests", telegram.review_state(self.state))

    def test_same_link_is_a_duplicate_until_its_first_failure(self):
        review = telegram.review_state(self.state)
        url = self.source["url"]
        self.reviewer.register_link(self.state, url, 152)
        self.assertIn("از قبل", self.reviewer.register_link(self.state, url + "?tracking=1", 153))
        self.assertEqual(review["link_requests"][self.key]["message_id"], 152)
        review["link_requests"][self.key].update(last_reason="unavailable", retry_at=time.time() + 600)
        self.assertIn("به‌روزرسانی شد", self.reviewer.register_link(self.state, url, 154))
        self.assertEqual(review["link_requests"][self.key], {"url": url, "message_id": 154})

    def test_only_direct_link_allows_blocked_content_and_can_replace_rejection(self):
        self.reviewer.decide(telegram.review_state(self.state), self.callback("r"))
        self.reviewer.register_link(self.state, self.source["url"], 144)
        self.source["title"] = "برنامه فوتبال برتر | خلاصه بازی پرسپولیس"
        self.assertTrue(policy.prohibited(self.source))
        self.path.with_name("telegram-request.mp4").write_bytes(self.path.read_bytes())
        self.state["seen_mp4s"] = []
        with patch.object(uploader, "extract_video_page_details", return_value=self.source), \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)):
            prepared = uploader.prepare_telegram_link_requests(
                self.reviewer, self.state, str(self.path.parent), time.monotonic() + 300)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(telegram.approval_route(self.state, self.source), "manual_link")
        youtube = Mock()
        youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": "direct"}
        self.state.update(pending_queue=prepared, daily_uploads={}, uploaded_urls=[], seen_mp4s=[],
                          uploaded_titles=[], seen_raw_titles=[], rejected_urls=[],
                          last_run={"uploads": {}, "learning": {}, "media_retries": {}})
        with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
             patch.object(uploader, "call_ai_copyright_audit", return_value=False) as early_audit, \
             patch.object(policy, "audit_with_ai", return_value="ai_unavailable") as final_audit, \
             patch.object(uploader, "call_generate_seo", return_value={"title": self.source["title"]}), \
             patch.object(uploader, "MediaFileUpload"), patch.object(uploader, "save_state"), \
             patch.object(uploader, "call_prepare_thumbnail"), patch.object(uploader, "add_video_to_playlists"):
            uploader.process_queue(youtube, self.state, {"revision": "test"}, "today", set(), set(), set(),
                                   str(self.path.parent), time.monotonic() + 120, priority_only=True)
        early_audit.assert_not_called()
        final_audit.assert_not_called()
        self.assertEqual(youtube.videos.return_value.insert.call_args.kwargs["body"]["status"]["privacyStatus"],
                         "public")
        self.assertEqual(self.state["last_run"]["publication_routes"]["manual_link"], 1)
        self.assertIn("قبلاً", self.reviewer.register_link(self.state, self.source["url"], 145))

    def mark_short_horizontal_rejected(self):
        self.card["request_message_id"] = 943
        self.reviewer.record_decision(self.card, "a")
        self.card["status"] = "media_rejected"
        self.card["result"] = telegram.MEDIA_REJECTION_PREFIX + "horizontal_under_three_minutes"
        self.state["seen_mp4s"] = [self.source["mp4_url"]]
        self.state["rejected_urls"] = [self.source["url"]]

    def test_horizontal_exception_requires_an_explicit_private_owner_command(self):
        self.mark_short_horizontal_rejected()
        self.assertIn("/force", self.reviewer.register_link(self.state, self.source["url"], 950))
        self.assertFalse(telegram.review_state(self.state).get("link_requests"))
        for sender, chat, kind in ((9, 8, "private"), (8, 8, "group"), (8, 8, "private")):
            update = {"update_id": 991 + sender, "message": {"from": {"id": sender},
                      "chat": {"id": chat, "type": kind}, "message_id": 951,
                      "text": "/force " + self.source["url"]}}
            with patch.object(self.reviewer, "call", return_value=[update]):
                self.reviewer.poll(self.state, Mock())
            pending = telegram.review_state(self.state).get("link_requests", {})
            if sender == 8 and kind == "private":
                self.assertEqual(pending[self.key]["force_sha256"], self.card["sha256"])
            else:
                self.assertFalse(pending)

    def test_force_does_not_reopen_a_confirmed_duplicate(self):
        self.mark_short_horizontal_rejected()
        self.card.update(status="duplicate", duplicate_kind="file")
        self.reviewer.register_link(self.state, self.source["url"], 952, force=True)
        self.assertFalse(telegram.review_state(self.state).get("link_requests"))

    def prepare_horizontal(self, *, changed=False):
        self.mark_short_horizontal_rejected()
        self.reviewer.register_link(self.state, self.source["url"], 953, force=True)
        payload = b"changed media" if changed else self.path.read_bytes()
        self.path.with_name("telegram-request.mp4").write_bytes(payload)
        with patch.object(uploader, "extract_video_page_details", return_value={**self.source, "exact_mp4": True}), \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]) as download, \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 65)):
            prepared = uploader.prepare_telegram_link_requests(self.reviewer, self.state, str(self.path.parent),
                                                               time.monotonic() + 320)
        self.assertEqual(download.call_args.kwargs["exact_exception_url"], self.source["mp4_url"])
        return prepared

    def test_horizontal_command_also_works_on_first_submission(self):
        telegram.review_state(self.state)["items"].clear()
        self.state["seen_mp4s"] = []
        self.reviewer.register_link(self.state, self.source["url"], 954, force=True)
        self.path.with_name("telegram-request.mp4").write_bytes(self.path.read_bytes())
        with patch.object(uploader, "extract_video_page_details", return_value={**self.source, "exact_mp4": True}), \
             patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 65)):
            prepared = uploader.prepare_telegram_link_requests(self.reviewer, self.state, str(self.path.parent),
                                                               time.monotonic() + 320)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(telegram.force_approved_url(self.state, prepared[0]), self.source["mp4_url"])
        self.assertEqual(telegram.force_approved_url(self.state, {**prepared[0], "mp4_url": "different"}), "")
        self.state["seen_mp4s"].append(self.source["mp4_url"])
        self.assertEqual(telegram.force_approved_url(self.state, prepared[0]), "")

    def test_saved_force_timeout_retries_the_exact_file_before_approval(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                media = "https://vod.cdnboks.com/foot/exact.mp4"
                details = {**self.source, "mp4_url": media, "exact_mp4": True}
                state = {"seen_mp4s": []}
                review = telegram.review_state(state)
                self.reviewer.register_link(state, details["url"], 963, force=True)
                request = review["link_requests"][self.key]
                if legacy:
                    request["last_reason"] = uploader.DIRECT_SOURCE_DOWNLOAD_FAILED
                else:
                    with patch.object(uploader, "extract_video_page_details", return_value=details), \
                         patch.object(uploader, "download_candidate", return_value="") as fast:
                        self.assertEqual(uploader.prepare_telegram_link_requests(
                            self.reviewer, state, str(self.path.parent), time.monotonic() + 400), [])
                    self.assertEqual(fast.call_args.kwargs["exact_exception_url"], media)
                    self.assertTrue(request["source_download_failed"])
                    request["retry_at"] = 0
                self.assertNotIn(self.key, review["items"])
                representation = uploader.large_media.Representation(60 * 1024**2, '"abc"')
                def transfer(url, referer, path, rep, *, max_seconds):
                    self.assertEqual((url, referer, rep), (media, details["url"], representation))
                    self.assertLessEqual(max_seconds, 300)
                    self.assertGreater(max_seconds, 105)
                    Path(path).write_bytes(b"exact fixture")
                    return "complete"
                with patch.object(uploader, "extract_video_page_details", return_value=details), \
                     patch.object(uploader.large_media, "probe", return_value=representation), \
                     patch.object(uploader.large_media, "download", side_effect=transfer) as long, \
                     patch.object(uploader, "download_candidate") as fast, \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 353)):
                    result = uploader.prepare_telegram_link_requests(
                        self.reviewer, state, str(self.path.parent), time.monotonic() + 400)
                fast.assert_not_called()
                long.assert_called_once()
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["download_failures"], 1)
                self.assertEqual(review["items"][self.key]["request_message_id"], 963)
                self.assertEqual(telegram.force_approved_url(state, result[0]), media)
                self.assertFalse(review["link_requests"])

    def test_exact_retry_uses_bounded_streaming_only_when_range_not_supported(self):
        media = "https://vod.cdnboks.com/foot/exact.mp4"
        item = {**self.source, "mp4_url": media, "exact_mp4": True}
        representation = uploader.large_media.Representation(60 * 1024**2, '"abc"')
        with patch.object(uploader.large_media, "probe", side_effect=[None, representation]), \
             patch.object(uploader.large_media, "download", return_value="range_or_validator_changed"), \
             patch.object(uploader.media_utils, "download_file", return_value=True) as stream:
            self.assertEqual(uploader.retry_exact_source(item, str(self.path), time.monotonic() + 400), media)
            self.assertEqual(stream.call_args.kwargs["max_bytes"], uploader.large_media.MAX_BYTES)
            self.assertEqual(uploader.retry_exact_source(item, str(self.path), time.monotonic() + 400), "")
            stream.assert_called_once()
            self.assertEqual(uploader.retry_exact_source(
                {**item, "mp4_url": "https://unrelated.example/v.mp4"},
                str(self.path), time.monotonic() + 400), "")

    def test_horizontal_exception_never_transfers_to_changed_source_bytes(self):
        self.assertEqual(self.prepare_horizontal(changed=True), [])
        self.assertEqual(self.card["status"], "media_rejected")
        self.assertEqual(telegram.approval_route(self.state, self.source), "")

    def test_force_bypasses_quality_preferences_but_not_unreadable_audio(self):
        for dimensions, audio, allowed in (((1920, 1080, 65), (None, -4), True),
                                          ((1920, 1080, 65), ("missing_audio", 0), True),
                                          ((640, 360, 65), (None, -4), True),
                                          ((1920, 1080, 65), ("audio_probe_failed", None), False)):
            with self.subTest(dimensions=dimensions, audio=audio):
                self.card = telegram.prepare_card(self.source, self.source["title"], (1920, 1080, 65, False),
                                                  policy.file_sha256(self.path), "Test")
                telegram.review_state(self.state)["items"][self.key] = self.card
                prepared = self.prepare_horizontal()
                self.assertEqual(len(prepared), 1)
                self.assertEqual(telegram.force_approved_url(self.state, prepared[0]), self.source["mp4_url"])
                self.path.with_name("video.mp4").write_bytes(self.path.read_bytes())
                self.state.update(pending_queue=prepared, daily_uploads={}, uploaded_urls=[],
                                  last_run={"uploads": {}, "learning": {}, "rejected_by_reason": {}, "media_retries": {}})
                with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=dimensions), \
                     patch.object(uploader.media_utils, "inspect_audio_file", return_value=audio), \
                     patch.object(uploader, "is_duplicate_title", side_effect=AssertionError("fuzzy title check called")), \
                     patch.object(uploader, "save_state"), \
                     patch.object(uploader, "publish_candidate", return_value=True) as upload:
                    uploader.process_queue(Mock(), self.state, {}, "today", set(), set(),
                                           set(self.state["seen_mp4s"]), str(self.path.parent),
                                           time.monotonic() + 350, priority_only=True)
                self.assertEqual(upload.called, allowed)

    def test_ambiguous_or_unavailable_ai_is_visible_and_human_can_publish(self):
        for verdict in ("ai_unconfirmed", "ai_unavailable", "ai_third_party"):
            self.state["telegram_review"]["items"].clear()
            self.state["originals_waiting"] = [
                {**self.source, "originals_decision": "editorial_approval_missing",
                 "telegram_screening": "ai_unconfirmed", "telegram_screening_version": 2}
            ]
            with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
                 patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 240)), \
                 patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
                 patch.object(policy, "audit_with_ai", return_value=verdict), \
                 patch.object(policy, "file_sha256", return_value=self.card["sha256"]), \
                 patch.object(telegram, "checkpoint"), patch.object(self.reviewer, "send_card", return_value=True):
                uploader.propose_telegram_reviews(self.reviewer, self.state, str(self.path.parent),
                                                  time.monotonic() + 180)
            self.card = self.state["telegram_review"]["items"][self.key]
            self.assertIn("⚠️", self.card["card"])
            self.card["message_id"] = 99
            self.approve()
            youtube = Mock()
            youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": "reviewed"}
            self.assertTrue(self.publish(youtube, audit=verdict))

    def test_verified_programmes_are_staged_and_published_in_both_formats(self):
        for programme, name in (("VIDEOCAST", "ویدیوکست"), ("POSHTE_KHAT", "پشت خط")):
            for short in (False, True):
                self.state["telegram_review"]["items"].clear()
                self.source.update(title=f"{name} / گفتگوی این قسمت", source_published_at=time.time() - 60)
                self.state["originals_waiting"] = [
                    {**self.source, "originals_decision": "editorial_approval_missing"},
                    {**self.source, "url": "https://footballi.net/video/5678/report",
                     "title": "گزارش اختصاصی از تمرین", "originals_decision": "editorial_approval_missing"},
                ]
                dimensions = (1080, 1920, 90) if short else (1920, 1080, 240)
                with patch.object(uploader, "download_candidate", return_value=self.source["mp4_url"]), \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=dimensions), \
                     patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
                     patch.object(policy, "audit_with_ai") as audit, \
                     patch.object(policy, "file_sha256", return_value=self.card["sha256"]), \
                     patch.object(telegram, "checkpoint"), patch.object(self.reviewer, "send_card") as send:
                    self.assertEqual(uploader.propose_telegram_reviews(
                        self.reviewer, self.state, str(self.path.parent), time.monotonic() + 180, trusted_only=True), 1)
                audit.assert_not_called()
                send.assert_not_called()
                record = self.state["telegram_review"]["items"][self.key]
                self.assertEqual(record["programme"], programme)
                youtube = Mock()
                self.state["pending_queue"] = [self.source]
                previous_titles = {uploader.normalize_persian(self.source["title"]).lower()}
                with patch.object(uploader, "download_candidate", return_value="") as download, \
                     patch.object(uploader, "retain_media_retry"):
                    uploader.process_queue(youtube, self.state, {}, "today", previous_titles, set(), set(),
                                           str(self.path.parent), time.monotonic() + 120,
                                           priority_only=True, trusted_only=True)
                download.assert_called_once()
                youtube.videos.return_value.insert.return_value.next_chunk.return_value = None, {"id": "show"}
                self.assertTrue(self.publish(youtube, short=short, audit="ai_unavailable"))
                self.assertEqual(self.state["last_run"]["publication_routes"]["trusted_show"], 1)

    def test_programme_reference_in_description_is_not_enough(self):
        self.source.update(title="گزارش اختصاصی از تمرین", description="در ویدیوکست درباره تیم گفتیم",
                           source_published_at=time.time() - 60)
        self.assertEqual(uploader.trusted_episode(self.source, uploader.datetime.now(uploader.timezone.utc)), "")

    @patch.dict("os.environ", {"GEMINI_API_KEY": "mock", "ARVAN_API_KEY": "mock"})
    def test_audit_fallback_occurs_on_error_but_never_after_denial(self):
        denied = Mock()
        denied.json.return_value = {"candidates": [{"content": {"parts": [{"text":
            '{"footballi_original":false,"third_party_or_excluded":true}'}]}}]}
        fallback = Mock()
        fallback.json.return_value = {"choices": [{"message": {"content":
            '{"footballi_original":true,"third_party_or_excluded":false}'}}]}
        with patch.object(policy.requests, "post", side_effect=[policy.requests.Timeout, fallback]) as post:
            self.assertEqual(policy.audit_with_ai(self.source, {}, "evidence"), "approved")
            self.assertEqual(post.call_count, 2)
        with patch.object(policy.requests, "post", return_value=denied) as post:
            self.assertEqual(policy.audit_with_ai(self.source, {}, "evidence"), "ai_unconfirmed")
            post.assert_called_once()
