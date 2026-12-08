import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ai_seo
import footballi_uploader as uploader
import source_packaging as packaging
from telegram_fixtures import owner_card


# Synthetic caption, names, teams and reel identifier.
SOURCE = "https://www.instagram.com/reel/DemoReel001/"
FULL = ("ویدیویی جالب و دیدنی از لحظات خاطره‌انگیز و به‌یادماندنی زنده‌یاد کامیار نمونه، "
        "بازیکن اسبق سپیدار نمونه و تیم منطقه در برنامه‌های محلی")
LEGACY = FULL[:95]
CAPTION = ".\n💬" + FULL + "\n\n#فوتبالی#سپیدار_نمونه#کامیارنمونه"
EXPECTED = "لحظات خاطره‌انگیز زنده‌یاد کامیار نمونه"
ENV = {"FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_PACKAGING_PILOT": "false",
       "FOOTBALLI_TITLE_PILOT": "false", "FOOTBALLI_DESCRIPTION_PILOT": "false",
       "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
       "GEMINI_API_KEY": "fixture", "ARVAN_API_KEY": ""}


@patch.dict(os.environ, ENV)
class CompleteMetadataTests(unittest.TestCase):
    def upload(self, title, description, *, malformed=None, provider=True):
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": "local-fixture"}
        payload = b"exact instagram fixture"
        item = {"url": SOURCE, "title": title, "description": description, "mp4_url": "local.mp4",
                "source": "instagram", "source_metadata": {"ownerUsername": "footballiapp"},
                "learning_factor": 1}
        card = owner_card(item, hashlib.sha256(payload).hexdigest())
        state = {"telegram_review": {"items": {"instagram:DemoReel001": card}}, "pending_queue": [item],
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        response = Mock(status_code=200)
        choice = {"title": 0, "context": [], "hashtags": ["کامیار_نمونه"], "tags": []}
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text":
            json.dumps(choice, ensure_ascii=False)}]}}]}
        format_metadata = uploader.format_publish_metadata
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "fixture" if provider else ""}), \
             patch.object(ai_seo.requests, "post", return_value=response) as request, \
             patch.object(uploader, "format_publish_metadata", side_effect=format_metadata
                          if malformed is None else lambda *_: malformed), \
             patch.object(uploader, "save_state"), patch.object(uploader, "MediaFileUpload"), \
             patch.object(uploader, "add_video_to_playlists"), \
             patch.object(uploader.originals, "verify_upload", wraps=uploader.originals.verify_upload) as verify:
            file = Path(temp) / "video.mp4"
            file.write_bytes(payload)
            published = uploader.publish_candidate(youtube, state, {"revision": "test"}, "today", item, "SHORTS",
                                                  True, False, str(file), "", None, time.monotonic() + 120)
        return published, insert, card, request, verify

    def test_legacy_approved_instagram_ingestion_clip_is_repaired_before_model_selection(self):
        self.assertTrue(packaging.clipped_source_prefix(LEGACY, FULL))
        self.assertEqual(packaging.instagram_caption_headline(CAPTION), FULL)
        for provider in (True, False):
            with self.subTest(provider=provider):
                published, insert, card, request, verify = self.upload(LEGACY, CAPTION, provider=provider)
                self.assertTrue(published)
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], EXPECTED)
                self.assertIn("بازیکن اسبق سپیدار نمونه و تیم منطقه", snippet["description"])
                self.assertTrue(snippet["description"].startswith("توضیح منبع: "))
                self.assertIn(SOURCE, snippet["description"])
                self.assertEqual(snippet["description"].count("#Shorts"), 1)
                self.assertTrue(snippet["description"].endswith("Footballi ID: " + card["button_id"]))
                verify.assert_called_once()
                self.assertEqual(verify.call_args.args[2], {key: snippet[key] for key in ("title", "description", "tags")})
                if provider:
                    offered = json.loads(request.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"])
                    self.assertEqual(offered["titles"][0], EXPECTED)
                    self.assertNotIn(LEGACY, offered["titles"])
                    self.assertIn("#کامیار_نمونه", snippet["description"])
                else:
                    request.assert_not_called()

    def test_hashtag_only_source_uses_clear_attribution_and_keeps_existing_title(self):
        title = "گزارش‌های داور نمونه چه واکنش‌هایی داشت؟"
        published, insert, card, _, _ = self.upload(title, "#فوتبالی#سپیدار_نمونه")
        self.assertTrue(published)
        snippet = insert.call_args.kwargs["body"]["snippet"]
        self.assertEqual(snippet["title"], title)
        self.assertTrue(snippet["description"].startswith("منبع این ویدیو، صفحهٔ فوتبالی در اینستاگرام است."))
        self.assertIn(SOURCE, snippet["description"])
        self.assertIn("#Shorts", snippet["description"])
        self.assertTrue(snippet["description"].endswith("Footballi ID: " + card["button_id"]))

    def test_final_guard_defers_known_fragment_or_prose_free_payload(self):
        for metadata in (
            {"title": LEGACY, "description": "منبع ویدیو فوتبالی است.", "tags": []},
            {"title": EXPECTED, "description": "#فوتبالی\n\n#Shorts", "tags": []},
            {"title": "گ" * 101, "description": "منبع ویدیو فوتبالی است.", "tags": []},
        ):
            with self.subTest(metadata=metadata):
                published, insert, card, _, verify = self.upload(LEGACY, CAPTION, malformed=metadata)
                self.assertFalse(published)
                insert.assert_not_called()
                verify.assert_called_once()
                self.assertEqual(card["status"], "approved")

    def test_normalization_rejects_overlong_input_instead_of_slicing_it(self):
        self.assertIsNone(ai_seo.validate_seo_result(
            {"title": FULL, "description": "منبع ویدیو فوتبالی است.", "tags": []},
            FULL, "", True, title_limit=100,
        ))
