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


TITLE = "گزارش اختصاصی فوتبالی از بازی جذاب پرسپولیس 3-1 سپاهان"
DESCRIPTION = ("تیم فوتبال پرسپولیس موفق شد در دیداری جذاب سپاهان صدرنشین را با نتیجه 3 بر 1 شکست دهد."
               "گزارش اختصاصی فوتبالی از این بازی را در این قسمت تماشا کنید.")
SOURCE = "https://footballi.net/video/123456"
SOURCE_ID = "footballi:123456"
VIDEO_URL = "https://vod.cdnboks.com/fixture.mp4"
VIDEO_BYTES = b"local fixture for exact-file approval"
MEDIA = {"title": TITLE, "description": DESCRIPTION, "tags": ["فوتبالی", "خلاصه بازی"]}
ENV = {"FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
       "FOOTBALLI_TELEGRAM_CHECKPOINT": "false", "FOOTBALLI_PACKAGING_PILOT": "false",
       "FOOTBALLI_TITLE_PILOT": "false", "FOOTBALLI_DESCRIPTION_PILOT": "false",
       "FOOTBALLI_LARGE_MEDIA_STAGE": "false"}


@patch.dict(os.environ, ENV)
class SourceMetadataGateTests(unittest.TestCase):
    def queue_publish(self, *, prefetched, final=None, source_extra=None, changed_file=False, duplicate=False,
                      direct_entry=False):
        item = {"url": SOURCE, "title": TITLE, "description": DESCRIPTION, "mp4_url": VIDEO_URL,
                "source": "footballi_web", "category": "VIDEO", "is_short": False,
                "download_failures": 2, "learning_factor": 1,
                "source_tags": [originals.FOOTBALLI_DEFAULT_KEYWORDS] * 2}
        item.update(source_extra or {})
        digest = hashlib.sha256(VIDEO_BYTES).hexdigest()
        card = {"status": "approved", "preview": False, "sha256": digest, "button_id": "marker",
                "approval": {"route": "telegram_review", "sha256": digest, "visual_rights_confirmed": True,
                             "audio_rights_confirmed": True}}
        state = {"pending_queue": [item], "telegram_review": {"items": {SOURCE_ID: card}},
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
                 patch.object(uploader, "call_generate_seo", return_value=MEDIA if final is None else final), \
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
            elif not duplicate and not source_extra:
                ordinary_download.assert_called_once()
        return insert, item, card, output.getvalue()

    def test_provider_wrapper_fallback_no_longer_inserts_broadcast_boilerplate(self):
        item = {"url": SOURCE, "title": TITLE, "description": DESCRIPTION, "category": "VIDEO",
                "source_tags": [originals.FOOTBALLI_DEFAULT_KEYWORDS] * 2}
        with patch.multiple(uploader.ai_seo, generate_seo_metadata=None, ai_generate_seo_metadata=None,
                            build_seo_package=None):
            fallback = uploader.call_generate_seo(TITLE, DESCRIPTION, "VIDEO", False)
            summary = uploader.call_generate_seo("خلاصه دیدار پرسپولیس و سپاهان", "", "SUMMARY", False)
        self.assertEqual(originals.review_source_tags(item), [])
        self.assertEqual(originals.prohibited(item, fallback, "video.mp4"), "")
        self.assertEqual(fallback["title"], TITLE)
        self.assertNotIn("خلاصه بازی", fallback["description"])
        self.assertTrue(summary["title"].startswith("خلاصه بازی"))

    def test_standalone_tag_does_not_block_matching_file_in_either_queue_path(self):
        for prefetched in (True, False):
            with self.subTest(prefetched=prefetched):
                insert, item, card, output = self.queue_publish(prefetched=prefetched)
                insert.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], TITLE)
                self.assertEqual(snippet["tags"], ["فوتبالی"])
                self.assertIn("Footballi ID: marker", snippet["description"])
                self.assertEqual(item["originals_decision"], "approved")
                self.assertEqual(card["approval"]["route"], "telegram_review")
                self.assertIn("Removed an unsupported generic SEO summary tag", output)

    def test_source_footage_or_file_hash_change_cannot_be_overridden(self):
        for evidence in (
            {"source_metadata": {"description": "این گزارش حاوی تصاویر پخش مسابقه است."}},
            {"source_tags": [originals.FOOTBALLI_DEFAULT_KEYWORDS, "خلاصه بازی"]},
        ):
            with self.subTest(evidence=evidence):
                insert, _, _, output = self.queue_publish(prefetched=True, source_extra=evidence)
                insert.assert_not_called()
                self.assertNotIn("Removed an unsupported", output)
        insert, _, card, _ = self.queue_publish(prefetched=True, changed_file=True)
        insert.assert_not_called()
        self.assertEqual(card["status"], "file_changed")

    def test_generated_footage_claims_remain_blocked_and_only_field_names_logged(self):
        scenarios = [
            ({"description": "این گزارش حاوی تصاویر پخش مسابقه است."}, "description,tags"),
            ({"title": "خلاصه بازی پرسپولیس و سپاهان"}, "title,tags"),
            ({"tags": ["فوتبالی", "خلاصه بازی", "گزارش همراه با تصاویر بازی"]}, "tags"),
        ]
        for change, fields in scenarios:
            with self.subTest(change=change):
                insert, item, _, output = self.queue_publish(prefetched=True, final={**MEDIA, **change})
                insert.assert_not_called()
                self.assertEqual(item["originals_decision"], "excluded_content")
                self.assertIn(f"| inputs={fields}", output)
                self.assertNotIn("Removed an unsupported", output)

    def test_metadata_retry_rechecks_exact_hash_and_keeps_duplicates_blocked(self):
        insert, item, card, output = self.queue_publish(prefetched=True, changed_file=True, direct_entry=True)
        insert.assert_not_called()
        self.assertIn("Removed an unsupported", output)
        self.assertEqual(item["originals_decision"], "file_hash_mismatch")
        self.assertEqual(card["status"], "file_changed")
        insert, _, card, _ = self.queue_publish(prefetched=True, duplicate=True)
        insert.assert_not_called()
        self.assertEqual(card["status"], "duplicate")
