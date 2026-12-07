import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
import footballi_uploader as uploader
import scrapers

PRIMARY = "https://vod.cdnboks.com/foot/full.mp4"
OTHER = "https://vod.cdnboks.com/foot/related.mp4"


class ExactWebsiteReviewTests(unittest.TestCase):
    def make_page(self, source_id=1234, source_url=PRIMARY):
        data = {"news/1234/video/details": {"data": {
            "info": {"news_id": source_id, "source_url": source_url},
            "playlists": [{"news_id": 1235, "source_url": OTHER}],
        }}}
        return ('<meta property="og:title" content="نشست خبری مربی">'
                '<meta property="og:video" content="' + OTHER + '">'
                '<script id="footballi-state" type="application/json">'
                + json.dumps(data) + '</script>')

    def test_exact_record_replaces_related_media(self):
        session = Mock()
        session.get.return_value = Mock(status_code=200, text=self.make_page())
        result = scrapers.extract_video_page_details(
            "https://footballi.net/video/1234/press", session=session, allow_existing=True)
        self.assertTrue(result["exact_mp4"])
        self.assertEqual(result["mp4_url"], PRIMARY)
        self.assertEqual(result["alternate_mp4_url"], "")
        for page in [self.make_page(source_id=1235), self.make_page(source_url="https://example.com/v.mp4")]:
            self.assertEqual(scrapers.exact_footballi_mp4(BeautifulSoup(page, "html.parser"), 1234), "")

    def test_quote_title_uses_same_id_body_to_offer_manual_review_only(self):
        source_id = 1080271
        url = "https://footballi.net/video/1080271/فدایی-از-یحیی-گل-محمدی-گله-دارم"
        title = "فدایی: از یحیی گل‌محمدی گله دارم!"
        body = "نشست خبری محمد فدایی سرمربی تیم نیروی زمینی بعد از بازی با بعثت کرمانشاه"
        def page(detail_id):
            data = {f"news/{source_id}/video/details": {"data": {"info": {
                "news_id": detail_id, "source_url": PRIMARY, "body": "<p>" + body + "</p>",
            }}}}
            return (f'<meta property="og:title" content="{title}">'
                    '<meta property="og:description" content="با اپلیکیشن و سایت فوتبالی">'
                    '<meta name="keywords" content="فوتبالی,ویدئو فوتبال,خلاصه بازی,حواشی فوتبال">'
                    f'<meta property="og:video" content="{OTHER}">'
                    '<script id="footballi-state" type="application/json">'
                    + json.dumps(data) + '</script>')
        session = Mock()
        session.get.return_value = Mock(status_code=200, text=page(source_id + 1))
        unrelated = scrapers.extract_video_page_details(url, session=session, allow_existing=True)
        self.assertFalse(unrelated["source_editorial_description"])
        session.get.return_value.text = page(source_id)
        now = time.time()
        key = f"footballi:{source_id}"
        state = {"pending_queue": [], "editorial_review_migration": 2,
                 "originals_exclusions": {key: "excluded_content"},
                 "footballi_recent_publications": {str(source_id): now}}
        self.assertEqual(uploader.originals.reconsider_recent_exclusions(state, now), 1)
        with patch.object(scrapers, "browser_discover_links", return_value=[url]), \
             patch.object(scrapers, "ENTRY_URLS", []), \
             patch.object(scrapers.requests, "Session", return_value=session):
            candidates = scrapers.crawl_footballi_videos(state, originals_review=True)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["source_editorial_description"], body)
        self.assertEqual(candidate["mp4_url"], PRIMARY)
        self.assertEqual(uploader.originals.editorial_review_topic(candidate), "interview")
        for changed in (
            {"title": "گل رضا به تیم حریف"},
            {"source_editorial_description": body + " همراه با تصاویر مسابقه"},
            {"source_editorial_description": body + " | خلاصه بازی"},
            {"source_tags": ["خلاصه بازی"]},
            {"exact_mp4": False},
            {"source_url": "https://instagram.com/reel/other/"},
        ):
            with self.subTest(changed=changed):
                self.assertEqual(uploader.originals.prohibited({**candidate, **changed}), "excluded_content")
        uploader.originals.repartition_queue(state, candidates, approvals={})
        self.assertEqual(state["pending_queue"], [])
        self.assertEqual(state["originals_waiting"], [candidate])
        reviewer = Mock()
        reviewer.send_card.return_value = True
        def download(item, path, *args, **kwargs):
            self.assertEqual(item["mp4_url"], PRIMARY)
            Path(path).write_bytes(b"exact fixture")
            return PRIMARY
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(uploader, "download_candidate", side_effect=download), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 353)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
             patch.object(uploader.originals, "audit_with_ai", return_value="approved"), \
             patch.object(uploader.telegram, "checkpoint"):
            uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic() + 400)
        reviewer.send_card.assert_called_once()
        card = state["telegram_review"]["items"][key]
        self.assertEqual(card["status"], "waiting")
        self.assertNotIn("approval", card)

    def test_reopens_recent_review_using_only_exact_source(self):
        source = {"url": "https://footballi.net/video/1234/press", "video_id": 1234,
                  "source": "footballi_web", "mp4_url": PRIMARY, "alternate_mp4_url": OTHER,
                  "title": "نشست خبری مربی", "description": "نشست خبری پس از بازی",
                  "source_first_seen_at": time.time() - 1500,
                  "telegram_screening": "quality_or_format_rejected",
                  "originals_decision": "editorial_approval_missing"}
        verified = {**source, "exact_mp4": True, "alternate_mp4_url": ""}
        reviewer = Mock()
        reviewer.send_card.return_value = True
        state = {"originals_waiting": [source], "seen_mp4s": []}
        with tempfile.TemporaryDirectory() as tmp:
            def download(item, path, state, deadline, **kwargs):
                self.assertEqual(item["alternate_mp4_url"], "")
                self.assertEqual(kwargs["max_seconds"], 210)
                Path(path).write_bytes(b"exact fixture")
                return item["mp4_url"]
            with patch.object(uploader, "extract_video_page_details", return_value=verified), \
                 patch.object(uploader, "download_candidate", side_effect=download), \
                 patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 531)), \
                 patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
                 patch.object(uploader.originals, "audit_with_ai", return_value="ai_third_party"), \
                 patch.object(uploader.telegram, "checkpoint"):
                uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic() + 400)
        reviewer.send_card.assert_called_once()
        card = state["telegram_review"]["items"]["footballi:1234"]
        self.assertEqual(card["status"], "waiting")
        self.assertNotIn("approval", card)
        self.assertEqual(source["mp4_url"], PRIMARY)
        self.assertEqual(source["alternate_mp4_url"], "")
        self.assertFalse(uploader.can_recheck_exact_review(source, card, time.time()))

    def test_never_reopens_stale_or_already_decided(self):
        base = {"source": "footballi_web", "title": "نشست خبری مربی", "mp4_url": PRIMARY,
                "alternate_mp4_url": OTHER, "telegram_screening": "quality_or_format_rejected",
                "originals_decision": "editorial_approval_missing", "source_first_seen_at": time.time() - 60}
        now = time.time()
        self.assertTrue(uploader.can_recheck_exact_review(base, None, now))
        self.assertFalse(uploader.can_recheck_exact_review(base, {"status": "rejected"}, now))
        self.assertFalse(uploader.can_recheck_exact_review(base, None, now + 49 * 3600))
        self.assertFalse(uploader.can_recheck_exact_review({**base, "telegram_screening_version": 3}, None, now))

    def test_replace_changed_direct_file_despite_stale_review_screening(self):
        source = {"url": "https://footballi.net/video/1234/press", "video_id": 1234,
                  "source": "footballi_web", "mp4_url": PRIMARY, "alternate_mp4_url": OTHER,
                  "title": "نشست خبری مربی", "description": "نشست خبری پس از بازی",
                  "telegram_screening": "quality_or_format_rejected", "telegram_screening_version": 3,
                  "originals_decision": "editorial_approval_missing"}
        verified = {**source, "exact_mp4": True, "alternate_mp4_url": ""}
        old = {"status": "file_changed", "preview": False, "request_message_id": 81,
               "generation": 1, "sha256": "a" * 64, "approval": {"route": "manual_link"}}
        state = {"originals_waiting": [source], "seen_mp4s": [],
                 "telegram_review": {"items": {"footballi:1234": old}}}
        reviewer = Mock()
        reviewer.send_card.return_value = True
        with tempfile.TemporaryDirectory() as tmp:
            def download(item, path, state, deadline, **kwargs):
                self.assertEqual(item["mp4_url"], PRIMARY)
                self.assertEqual(item["alternate_mp4_url"], "")
                Path(path).write_bytes(b"changed complete version")
                return PRIMARY
            with patch.object(uploader, "extract_video_page_details", return_value=verified), \
                 patch.object(uploader, "download_candidate", side_effect=download) as fetch, \
                 patch.object(uploader, "get_exact_video_dimensions", side_effect=[(1920, 1080, 68), (1920, 1080, 531)]), \
                 patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -3)), \
                 patch.object(uploader.telegram, "checkpoint"):
                uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic() + 400)
                self.assertEqual(source["telegram_screening_generation"], 1)
                uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic() + 400)
                self.assertEqual(fetch.call_count, 1)
                source.pop("telegram_screening_generation")
                uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic() + 400)
        reviewer.send_card.assert_called_once()
        replacement = state["telegram_review"]["items"]["footballi:1234"]
        self.assertEqual(replacement["generation"], 2)
        self.assertEqual(replacement["status"], "waiting")
        self.assertNotIn("approval", replacement)
        self.assertEqual(replacement["request_message_id"], 81)
        self.assertNotEqual(replacement["sha256"], old["sha256"])
