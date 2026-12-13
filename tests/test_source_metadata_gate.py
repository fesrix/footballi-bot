import contextlib
import hashlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import originals_policy as originals
from telegram_fixtures import owner_card


TITLE = "گزارش اختصاصی فوتبالی از بازی جذاب پرسپولیس 3-1 سپاهان"
DESCRIPTION = ("تیم فوتبال پرسپولیس موفق شد در دیداری جذاب سپاهان صدرنشین را با نتیجه 3 بر 1 شکست دهد."
               "گزارش اختصاصی فوتبالی از این بازی را در این قسمت تماشا کنید.")
SOURCE = "https://footballi.net/video/123456"
SOURCE_ID = "footballi:123456"
VIDEO_URL = "https://vod.cdnboks.com/fixture.mp4"
VIDEO_BYTES = b"local fixture for exact-file approval"
DIGEST = hashlib.sha256(VIDEO_BYTES).hexdigest()
SEO = {"title": "خلاصه بازی پرسپولیس و سپاهان ۳–۱", "description": "توضیح تولیدشده",
       "tags": ["فوتبالی", "خلاصه بازی"], "title_style": "direct"}
ENV = {"FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_PROGRAMME_HOLD": "true",
       "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
       "FOOTBALLI_PACKAGING_PILOT": "false", "FOOTBALLI_TITLE_PILOT": "false",
       "FOOTBALLI_DESCRIPTION_PILOT": "false", "FOOTBALLI_LARGE_MEDIA_STAGE": "false"}


@patch.dict(os.environ, ENV)
class SourceMetadataGateTests(unittest.TestCase):
    def candidate(self, **fields):
        return {"url": SOURCE, "title": TITLE, "description": DESCRIPTION, "mp4_url": VIDEO_URL,
                "source": "footballi_web", "category": "VIDEO", "is_short": False,
                "verified_is_short": False, "duration_seconds": 460.343,
                "originals_decision": "excluded_content", "learning_factor": 1,
                "source_tags": [originals.FOOTBALLI_DEFAULT_KEYWORDS] * 2, **fields}

    def queue_publish(self, *, prefetched=False, source_extra=None, changed_file=False,
                      duplicate=False, route="telegram_review", card_changes=None, seo=None,
                      direct_entry=False, static_approval=False):
        item = self.candidate(**(source_extra or {}))
        card = owner_card(item, DIGEST, route=route)
        if route == "trusted_show":
            card["approval"]["route"] = route
            card["programme"] = "VIDEOCAST"
            item["download_failures"] = 2
        if route == "manual_link":
            item["download_failures"] = 2
        card.update(card_changes or {})
        items = {} if static_approval else {SOURCE_ID: card}
        static = {SOURCE_ID: {"sha256": DIGEST, "production_evidence": "fixture"}} if static_approval else {}
        state = {"pending_queue": [item], "telegram_review": {"items": items},
                 "uploaded_urls": [SOURCE] if duplicate else [], "seen_mp4s": [], "uploaded_titles": [],
                 "seen_raw_titles": [], "rejected_urls": [], "daily_uploads": {},
                 "last_run": {"uploads": {}, "learning": {}, "media_retries": {}, "rejected_by_reason": {}}}
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": "local-only"}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(output):
            media = Path(directory) / "video.mp4"
            media.write_bytes(b"different fixture" if changed_file else VIDEO_BYTES)
            with patch.object(uploader, "save_state"), patch.object(uploader, "MediaFileUpload"), \
                 patch.object(uploader, "download_candidate", return_value=VIDEO_URL) as ordinary_download, \
                 patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 460.343)), \
                 patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -4)), \
                 patch.object(uploader, "call_generate_seo", return_value=seo or SEO), \
                 patch.object(uploader, "call_ai_copyright_audit", return_value=True), \
                 patch.object(originals, "load_approvals", return_value=static), \
                 patch.object(originals, "audit_with_ai", return_value="ai_third_party"), \
                 patch.object(uploader, "call_prepare_thumbnail", return_value=None), \
                 patch.object(uploader, "add_video_to_playlists"):
                deadline = time.monotonic() + 150
                if direct_entry:
                    uploader.publish_candidate(youtube, state, {"revision": "test"}, "today", item,
                                               "VIDEO", False, False, str(media), "", None, deadline)
                else:
                    uploader.process_queue(youtube, state, {"revision": "test"}, "today", set(),
                                           set(state["uploaded_urls"]), set(), directory, deadline,
                                           priority_only=True, prefetched=(SOURCE_ID, VIDEO_URL) if prefetched else None)
            if prefetched:
                ordinary_download.assert_not_called()
        return insert, item, card, state, output.getvalue()

    def test_owner_positive_decision_supersedes_generated_title_and_tags_both_paths(self):
        item = self.candidate()
        self.assertIsNone(item.get("download_failures"))
        self.assertEqual(originals.prohibited(item), "")
        self.assertEqual(originals.exclusion_fields(item, SEO, "video.mp4", "excluded_content"), "title,tags")
        for prefetched in (False, True):
            with self.subTest(prefetched=prefetched):
                insert, item, card, state, output = self.queue_publish(prefetched=prefetched)
                insert.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], TITLE)
                self.assertIn(DESCRIPTION.split(".گزارش")[0] + ".", snippet["description"])
                self.assertIn(SOURCE, snippet["description"])
                self.assertTrue(snippet["description"].endswith(SOURCE))
                self.assertIn(uploader.instagram_reconciliation_tag(card), snippet["tags"])
                self.assertEqual(state["published_metadata"]["local-only"]["packaging_outcome"],
                                 "vetted_source_fallback")
                self.assertIsNone(state["published_metadata"]["local-only"]["title_style"])
                self.assertEqual(card["approval"]["route"], "telegram_review")
                self.assertNotIn(SEO["title"], output)
                self.assertNotIn(SEO["description"], output)

    def test_owner_decision_keeps_truthful_broadcast_disclosure_and_programme_hold(self):
        disclosure = "گزارش همراه با تصاویر بازی با مجوز صاحب اثر."
        self.assertEqual(originals.prohibited(self.candidate(description=disclosure)), "excluded_content")
        insert, _, _, _, _ = self.queue_publish(source_extra={"description": disclosure})
        insert.assert_called_once()
        self.assertIn(disclosure, insert.call_args.kwargs["body"]["snippet"]["description"])
        for fields in ({"title": "برنامه فوتبال برتر و گزارش این مسابقه"},
                       {"programme_hold": "football_bartar"}):
            with self.subTest(fields=fields):
                insert, _, _, _, _ = self.queue_publish(source_extra=fields)
                insert.assert_not_called()

    def test_manual_and_regular_exact_file_and_duplicate_checks_are_unchanged(self):
        for route in ("telegram_review", "manual_link"):
            with self.subTest(route=route):
                insert, _, card, _, _ = self.queue_publish(changed_file=True, route=route)
                insert.assert_not_called()
                self.assertEqual(card["status"], "file_changed")
                insert, item, card, _, _ = self.queue_publish(changed_file=True, route=route, direct_entry=True)
                insert.assert_not_called()
                self.assertEqual(item["originals_decision"], "file_hash_mismatch")
                self.assertEqual(card["status"], "file_changed")
                insert, _, card, _, _ = self.queue_publish(route=route, duplicate=True)
                insert.assert_not_called()
                self.assertEqual(card["status"], "duplicate")

    def test_only_private_verified_owner_card_can_grant_override(self):
        candidate = self.candidate()
        valid = owner_card(candidate, DIGEST)
        self.assertIsNotNone(uploader.telegram.owner_approval(SOURCE_ID, valid))
        self.assertIsNone(uploader.telegram.owner_approval("footballi:99999", valid))
        for incomplete in ({"button_id": "forged"}, {"decided_at": None}, {"status": "waiting"},
                           {"status": "rejected"}, {"preview": True},
                           {"approval": {**valid["approval"], "audio_rights_confirmed": False}}):
            with self.subTest(incomplete=incomplete):
                insert, _, _, _, _ = self.queue_publish(card_changes=incomplete)
                insert.assert_not_called()
        waiting = owner_card(candidate, DIGEST, approved=False)
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        reviewer.decide({"items": {SOURCE_ID: waiting}}, {
            "from": {"id": 92}, "message": {"chat": {"id": 91, "type": "private"}, "message_id": 72},
            "data": f"a:{waiting['button_id']}",
        })
        self.assertEqual(waiting["status"], "waiting")
        forged = {"approval": valid["approval"], "review": valid}
        insert, _, _, _, _ = self.queue_publish(source_extra={"source_metadata": forged},
                                                 card_changes={"status": "waiting"})
        insert.assert_not_called()

    def test_trusted_show_static_allowlist_and_global_preview_keep_existing_gates(self):
        for opts in ({"route": "trusted_show"}, {"static_approval": True}):
            with self.subTest(opts=opts):
                insert, item, _, _, output = self.queue_publish(**opts)
                insert.assert_not_called()
                self.assertEqual(item["originals_decision"], "excluded_content")
                self.assertIn("inputs=tags", output)
                self.assertNotIn("Using source metadata", output)
        with patch.dict(os.environ, {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "true"}):
            insert, _, _, _, _ = self.queue_publish()
            insert.assert_not_called()

    def test_existing_soft_archive_is_reopened_only_for_an_explicit_owner_approval(self):
        item = self.candidate()
        card = owner_card(item, DIGEST)
        for reason, approved, reopen in (("excluded_content", True, True),
                                          ("excluded_programme", True, False),
                                          ("excluded_content", False, False)):
            state = {"pending_queue": [item.copy()], "telegram_review": {"items": {SOURCE_ID: card.copy()}},
                     "originals_exclusions": {SOURCE_ID: reason}}
            if not approved:
                state["telegram_review"]["items"][SOURCE_ID]["decided_at"] = None
            originals.repartition_queue(state, approvals=uploader.telegram.approvals_for(state))
            self.assertEqual(bool(state["pending_queue"]), reopen)
            self.assertEqual(SOURCE_ID not in state["originals_exclusions"], reopen)

    def test_provider_wrapper_fallback_still_uses_source_copy(self):
        with patch.multiple(uploader.ai_seo, generate_seo_metadata=None, ai_generate_seo_metadata=None,
                            build_seo_package=None):
            fallback = uploader.call_generate_seo(TITLE, DESCRIPTION, "VIDEO", False)
        self.assertEqual(originals.prohibited(self.candidate(), fallback, "video.mp4"), "")
        self.assertEqual(fallback["title"], TITLE)
