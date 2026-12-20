import json
import os
import unittest
from unittest.mock import Mock, patch

import new_upload_playlists as fresh
from test_archive_playlist_worker import api, record, SOURCE


CLUB = "مصاحبه با سرمربی صنعت نفت آبادان پس از تمرین"
MEMORY = "مرور خاطرات یک بازیکن از فوتبال ایران"
AMBIGUOUS = "مصاحبه با سرمربی صنعت نفت آبادان درباره استقلال و سپاهان"
PRESS = "نشست خبری پورموسوی سرمربی صنعت نفت پس از تساوی با ذوب آهن"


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
        spec["coach_press"] = {"title": fresh.COACH_PRESS_TITLE}
        spec["futsal"] = {"title": fresh.FUTSAL_TITLE}
        return api(owned=owner, videos=[record(SOURCE, "Video", public=public)], playlists=[
            record(playlist_id, (list_title or spec[key]["title"]) if key == "abadan" else spec[key]["title"],
                   public=list_public)
            for key, playlist_id in fresh.DESTINATIONS.items()
        ])

    def test_workflow_entry_clear_press_role_without_model_or_duplicate(self):
        for title in (PRESS, "مصاحبه با کاپیتان صنعت نفت آبادان پیش از دیدار با استقلال"):
            self.state.clear()
            self.assertEqual(fresh.topic_evidence(title), ([], ["abadan"]))
            self.enqueue(title)
            service = self.youtube()
            with patch.dict(os.environ, {"ARVAN_API_KEY": "", "GEMINI_API_KEY": ""}), \
                 patch("footballi_uploader.load_state", return_value=self.state), \
                 patch("footballi_uploader.save_state") as save, \
                 patch("footballi_uploader.get_youtube_client", return_value=service), \
                 patch.object(fresh.classifier, "request_classification") as model:
                fresh.main()
                fresh.main()
                model.assert_not_called()
                save.assert_called()
            insert = service.playlistItems.return_value.insert
            self.assertEqual([c.kwargs["body"]["snippet"]["playlistId"] for c in insert.call_args_list],
                             [fresh.DESTINATIONS["abadan"]] + ([fresh.COACH_PRESS_ID] if title == PRESS else []))
            snippet = insert.call_args_list[0].kwargs["body"]["snippet"]
            self.assertEqual(snippet["playlistId"], fresh.DESTINATIONS["abadan"])
            self.assertEqual(snippet["resourceId"]["videoId"], SOURCE)
            self.assertFalse(self.state["new_upload_playlists"])

    def test_opponent_is_not_the_interview_subject(self):
        for title in ("نشست خبری سرمربی ذوب آهن درباره سرمربی صنعت نفت پس از تساوی با سپاهان",
                      "نشست خبری صنعت نفت و گاز", "مصاحبه با مدیرعامل صنعت نفت و گاز"):
            self.enqueue(title)
            self.assertFalse(self.state)
        for title in (AMBIGUOUS, PRESS + " و استقلال", PRESS.replace("ذوب آهن", "سرمربی ذوب آهن")):
            self.assertFalse(fresh.attributed_opponent(title))

    def test_diagnostics_are_bounded_and_distinguish_deferrals(self):
        for title, options, enabled, reason in (
            (PRESS, {"public": False}, False, "video_missing_private_or_unowned"),
            (PRESS, {"list_title": "صنعت نفت آبادان | مصاحبه و هواشی"}, True, "title_mismatch"),
            (PRESS, {"list_public": False}, True, "private_or_unowned"),
            (AMBIGUOUS, {}, False, "ambiguous_ai_disabled"),
            (AMBIGUOUS, {}, True, "ambiguous_ai_unavailable"),
        ):
            self.state.clear()
            self.enqueue(title)
            service = self.youtube(**options)
            with patch.dict(os.environ, {"ARVAN_API_KEY": "test" if enabled else "", "GEMINI_API_KEY": ""}), \
                 patch.object(fresh.classifier, "request_classification", return_value=None) as model, \
                 patch("builtins.print") as logs:
                fresh.process(self.state, lambda: service, Mock(), now=0)
            self.assertIn(reason, str(logs.call_args_list))
            self.assertNotIn(title, str(logs.call_args_list))
            self.assertNotIn(SOURCE, str(logs.call_args_list))
            self.assertEqual(model.call_count, int(reason == "ambiguous_ai_unavailable"))
            self.assertEqual(self.state["new_upload_playlists"][SOURCE]["attempts"], 1)
            for call in service.playlistItems.return_value.insert.call_args_list:
                self.assertEqual(call.kwargs["body"]["snippet"]["playlistId"], fresh.COACH_PRESS_ID)

    def test_similar_name_different_playlist_id_never_writes(self):
        self.enqueue(CLUB)
        service = self.youtube()
        rows = service.playlists.return_value.list.return_value.execute.return_value["items"]
        rows[0]["id"] = "wrong"
        with patch("builtins.print") as logs:
            fresh.process(self.state, lambda: service, Mock(), now=0)
        self.assertIn("missing_or_duplicate_id", str(logs.call_args_list))
        service.playlistItems.return_value.insert.assert_not_called()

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
        for title, key in ((CLUB, "abadan"), (MEMORY, "memories"), ("نشست خبری لیگ برتر فوتسال", "futsal")):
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

    def test_futsal_scope(self):
        for title in ("نشست خبری سرمربی تیم ملی فوتسال ایران", "نتایج لیگ برتر فوتسال",
                      "مصاحبه پس از دیدار گهرزمین و گیتی‌پسند", "فوتسال ایران"):
            self.assertTrue(fresh.iran_futsal(title), title)
        for title in ("تمرین تیم ملی فوتبال ایران | فوتسال ایران", "گزارش روز | فوتسال ایران", "حضور وحید شمسایی در مسابقات فوتسال محلی شبستری", "صحبت‌های وحید شمسایی",
                      "بازی تیم ملی فوتبال ایران", "لیگ برتر فوتسال اسپانیا", "گیتی پسند و گهر زمین",
                      "تورنمنت محلی با حضور مربی تیم ملی فوتسال ایران", "تیم ملی فوتسال برزیل"):
            self.assertFalse(fresh.iran_futsal(title), title)

    def test_reconciliation_only_after_unique_tag_and_verified_channel(self):
        import footballi_uploader as u
        from telegram_fixtures import owner_card
        item = {"title": "نشست خبری سرمربی تیم ملی فوتسال ایران", "url": "https://footballi.net/video/1234",
                "mp4_url": "fixture.mp4", "source": "footballi_web", "pending_publication_measurement": {"format": "main"}}
        card = owner_card(item, "a"*64)
        card.update(status="upload_uncertain", upload_reconciliation=u.WEBSITE_TAG_RECONCILIATION)
        self.state.update(pending_queue=[item], uploaded_urls=[], seen_mp4s=[], uploaded_titles=[],
                          seen_raw_titles=[], published_metadata={}, telegram_review={"items": {"footballi:1234": card}})
        row = {"video_id": SOURCE, "title": item["title"], "public": True,
               "owner_tag_scan_complete": True, "reconciliation_tags": [u.instagram_reconciliation_tag(card)]}
        u.reconcile_telegram_uploads(self.state, [row, row])
        self.assertNotIn("new_upload_playlists", self.state)
        u.reconcile_telegram_uploads(self.state, [row])
        service = api(videos=[record(SOURCE, "test")], playlists=[record("PLTpDdHE7GA5A", fresh.FUTSAL_TITLE)])
        with patch("footballi_uploader.load_state", return_value=self.state), \
             patch("footballi_uploader.save_state"), patch("footballi_uploader.get_youtube_client", return_value=service):
            fresh.main()
            fresh.main()
        insert = service.playlistItems.return_value.insert
        insert.assert_called_once()
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["playlistId"], "PLTpDdHE7GA5A")

    def test_futsal_requires_verified_id_and_public_exact_title(self):
        for bad in (record("other", fresh.FUTSAL_TITLE), record(fresh.FUTSAL_ID, "فوتسال ایران"),
                    record(fresh.FUTSAL_ID, fresh.FUTSAL_TITLE, public=False),
                    record(fresh.FUTSAL_ID, fresh.FUTSAL_TITLE, channel="wrong")):
            self.state.clear()
            self.enqueue("نشست خبری سرمربی تیم ملی فوتسال ایران")
            service = api(videos=[record(SOURCE, "test")], playlists=[bad])
            fresh.process(self.state, lambda: service, Mock(), now=0)
            service.playlistItems.return_value.insert.assert_not_called()
            self.assertIn(SOURCE, self.state["new_upload_playlists"])

    def test_actual_conference_only(self):
        lead = "نشست خبری مربی تیم نمونه قبل از بازی با تیم میزبان"
        self.assertEqual(fresh.coach_press(lead, ""), lead)
        for title, body in (("صحبت درباره نشست خبری مربی قبل از بازی", ""),
                            ("واکنش به نشست خبری مربی", lead), ("پُشتِ خَط | واکنش مربی", lead),
                            ("ویدیوکست فوتبالی", lead), ("نشست خبری مربی فوتسال بعد از بازی", ""),
                            ("گزارش", "نشست خبری بازیکن پس از مسابقه"), ("مصاحبه با مربی بعد از بازی", ""),
                            ("نشست خبری سرمربی در آغاز فصل", ""), ("لغو نشست خبری", lead)):
            self.assertFalse(fresh.coach_press(title, body), title)
        self.enqueue(lead, programme=True)
        self.assertFalse(self.state)
