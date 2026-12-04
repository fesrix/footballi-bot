import json
import time
import unittest
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import match_title_review as review


NEW = "کارشناسی داوری پرسپولیس - سپاهان با حیدر سلیمانی"
OLD = "کارشناسی داوری پرسپولیس و پیکان با حیدر سلیمانی"
AMBIGUOUS = "کارشناسی داوری پرسپولیس، سپاهان با حیدر سلیمانی"


class MatchTitleReviewTests(unittest.TestCase):
    def setUp(self):
        review.ai_confirms_different_fixture.cache_clear()
        self.addCleanup(review.ai_confirms_different_fixture.cache_clear)

    def test_reported_false_positive_is_fixed_without_ai(self):
        classify = Mock()
        self.assertFalse(uploader.is_duplicate_title(NEW, {OLD}, review_fixture=classify))
        classify.assert_not_called()

    def test_same_fixture_or_exact_match_is_still_duplicate(self):
        classify = Mock(return_value=True)
        for previous in (NEW, NEW.replace(" - ", " و ") + " | فوتبال ایران",
                         NEW.replace("پرسپولیس - سپاهان", "سپاهان - پرسپولیس")):
            with self.subTest(previous=previous):
                if previous.startswith("کارشناسی داوری سپاهان"):
                    self.assertEqual(review.explicit_pair(NEW), review.explicit_pair(previous))
                else:
                    self.assertTrue(uploader.is_duplicate_title(NEW, {OLD, previous}, review_fixture=classify))
        classify.assert_not_called()

    def test_club_aliases_and_longer_names(self):
        self.assertEqual(review.explicit_pair("داوری استقلال خوزستان – گل‌گهر"),
                         {"استقلال خوزستان", "گل گهر"})
        self.assertEqual(review.explicit_pair("نتیجه پرسپولیس مقابل فجر سپاسی"),
                         {"پرسپولیس", "فجرسپاسی"})
        self.assertEqual(review.explicit_pair("ملوان - آلومینیوم"), {"ملوان", "آلومینیوم اراک"})

    def test_unclear_comparison_needs_affirmative_ai_at_publication(self):
        self.assertTrue(uploader.is_duplicate_title(AMBIGUOUS, {OLD}))
        self.assertFalse(uploader.is_duplicate_title(AMBIGUOUS, {OLD}, defer_ambiguous=True))
        classify = Mock(return_value=False)
        self.assertTrue(uploader.is_duplicate_title(AMBIGUOUS, {OLD}, review_fixture=classify))
        classify.assert_called_once_with(AMBIGUOUS, OLD)
        classify.return_value = True
        self.assertFalse(uploader.is_duplicate_title(AMBIGUOUS, {OLD}, review_fixture=classify))

    @patch.dict("os.environ", {"GEMINI_API_KEY": "test", "ARVAN_API_KEY": "test"})
    def test_gemini_timeout_uses_arvan_and_validates_grounding(self):
        answer = {"different_fixtures": True, "first_teams": ["پرسپولیس", "سپاهان"],
                  "second_teams": ["پرسپولیس", "پیکان"]}
        response = Mock()
        response.json.return_value = {"choices": [{"message": {"content": json.dumps(answer)}}]}
        with patch.object(review.requests, "post", side_effect=[review.requests.Timeout(), response]) as post:
            self.assertTrue(review.ai_confirms_different_fixture(AMBIGUOUS, OLD))
            self.assertEqual(post.call_args.args[0], f"{review.ARVAN_BASE_URL}/chat/completions")
        review.ai_confirms_different_fixture.cache_clear()
        answer["first_teams"][1] = "ملوان"
        response.json.return_value = {"choices": [{"message": {"content": json.dumps(answer)}}]}
        with patch.object(review.requests, "post", side_effect=[review.requests.Timeout(), response]):
            self.assertFalse(review.ai_confirms_different_fixture(AMBIGUOUS, OLD))

    @patch.dict("os.environ", {}, clear=True)
    def test_unavailable_ai_keeps_unclear_titles_blocked(self):
        self.assertTrue(uploader.is_duplicate_title(
            AMBIGUOUS, {OLD}, review_fixture=review.ai_confirms_different_fixture))

    @patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY": "true"})
    def test_queue_never_consults_ai_for_known_source_or_file(self):
        top = {"url": "https://footballi.net/video/1079581/report", "title": AMBIGUOUS,
               "mp4_url": "https://example.test/a.mp4", "is_short": False}
        for kind, known_urls, known_files in (
            ("source", {"https://footballi.net/video/1079581/older-slug"}, set()),
            ("file", set(), {top["mp4_url"]}),
        ):
            with self.subTest(kind=kind):
                card = {"status": "approved", "preview": False}
                state = {"pending_queue": [top], "telegram_review": {"items": {"footballi:1079581": card}}}
                with patch.object(review, "ai_confirms_different_fixture") as ai, \
                     patch.object(uploader, "download_candidate") as download:
                    uploader.process_queue(Mock(), state, {}, "today", {OLD}, known_urls, known_files,
                                           "/unused", time.monotonic() + 180, priority_only=True)
                self.assertEqual(card["duplicate_kind"], kind)
                self.assertEqual(state["pending_queue"], [])
                ai.assert_not_called()
                download.assert_not_called()

    @patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY": "true"})
    def test_reported_clip_reaches_file_verification_not_duplicate_removal(self):
        top = {"url": "https://footballi.net/video/1079581/report", "title": NEW,
               "mp4_url": "https://example.test/a.mp4", "is_short": False}
        card = {"status": "approved", "preview": False}
        state = {"pending_queue": [top], "telegram_review": {"items": {"footballi:1079581": card}}}
        with patch.object(uploader, "publication_block", return_value=""), \
             patch.object(uploader, "download_candidate", return_value="") as download, \
             patch.object(uploader, "retain_media_retry"):
            uploader.process_queue(Mock(), state, {}, "today", {OLD}, set(), set(),
                                   "/unused", time.monotonic() + 180, priority_only=True)
        download.assert_called_once()
        self.assertEqual(card["status"], "approved")
