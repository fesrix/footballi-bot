import hashlib
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import telegram_review as telegram
from telegram_fixtures import owner_card


FILENAME = "https://vod.cdnboks.com/review-fixture.mp4"
PAYLOAD = b"same exact bytes at review and publication"


class LongDurationReviewTests(unittest.TestCase):
    def exercise_review_and_queue(self, width, height, seconds, *, permitted, short=False):
        item = {"url": "https://footballi.net/video/123456",
                "mp4_url": FILENAME, "source": "footballi_web",
                "source_website_description": "مربی تیم سپیدار درباره تمرین بازیکنان توضیح داد.",
                "title": "گفتگو با مربی تیم سپیدار", "description": "", "exact_mp4": True,
                "originals_decision": "editorial_approval_missing", "is_short": False,
                "learning_factor": 1}
        key = telegram.source_id(item)
        state = {"pending_queue": [], "originals_waiting": [item], "telegram_review": {"items": {}},
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "rejected_urls": [], "daily_uploads": {},
                 "last_run": {"uploads": {}, "learning": {}, "media_retries": {}, "rejected_by_reason": {}}}
        reviewer = telegram.TelegramReview("fixture", 91)
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": "offline-duration-fixture"}

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            Path(tmp, "video.mp4").write_bytes(PAYLOAD)
            Path(tmp, "review.mp4").write_bytes(PAYLOAD)
            stack.enter_context(patch.dict(os.environ, {"FOOTBALLI_ORIGINALS_ONLY": "true",
                "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
                "FOOTBALLI_PACKAGING_PILOT": "false", "GEMINI_API_KEY": "", "ARVAN_API_KEY": ""}))
            for name in ("save_state", "MediaFileUpload", "add_video_to_playlists"):
                stack.enter_context(patch.object(uploader, name))
            for name, result in {"get_exact_video_dimensions": (width, height, seconds),
                                 "download_candidate": FILENAME, "publication_block": "",
                                 "call_prepare_thumbnail": None}.items():
                stack.enter_context(patch.object(uploader, name, return_value=result))
            stack.enter_context(patch.object(uploader.originals, "audit_with_ai", return_value="ai_unavailable"))
            stack.enter_context(patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -4.0)))
            send_card = stack.enter_context(patch.object(reviewer, "send_card", return_value=True))
            stack.enter_context(patch.object(reviewer, "send_preview_probe"))

            def process():
                uploader.process_queue(youtube, state, {"revision": "fixture"}, "today",
                                       set(), set(), set(), tmp, time.monotonic()+300, priority_only=True)

            uploader.propose_telegram_reviews(reviewer, state, tmp, time.monotonic()+300)
            cards = state["telegram_review"]["items"]
            if permitted:
                send_card.assert_called_once()
                card = cards[key]
                self.assertEqual(card["status"], "waiting")
                self.assertIn(f"{'شورت' if short else 'ویدیوی اصلی'} | {seconds} ثانیه", card["card"])
                self.assertFalse(telegram.approvals_for(state))
                process()
                insert.assert_not_called()
                card["message_id"] = 72
                reviewer.decide(state["telegram_review"], {
                    "from": {"id": 91},
                    "message": {"chat": {"id": 91, "type": "private"}, "message_id": 72},
                    "data": f"a:{card['button_id']}",
                })
            else:
                send_card.assert_not_called()
                self.assertNotIn(key, cards)
                # A previously approved file must still pass the current
                # media requirements at upload time.
                card = cards[key] = owner_card(item, hashlib.sha256(PAYLOAD).hexdigest())

            self.assertEqual(card["status"], "approved")
            uploader.originals.repartition_queue(state, approvals=telegram.approvals_for(state))
            process()
            if permitted:
                insert.assert_called_once()
                self.assertEqual(card["status"], "published")
                self.assertIs(item["verified_is_short"], short)
            else:
                insert.assert_not_called()
                self.assertEqual(card["status"], "media_rejected")
                self.assertEqual(state["last_run"]["rejected_by_reason"], {"horizontal_under_two_minutes": 1})

    def test_landscape_duration_boundaries_for_proposals_and_approved_uploads(self):
        for seconds in (119, 120, 179, 180):
            with self.subTest(seconds=seconds):
                self.exercise_review_and_queue(1920, 1080, seconds, permitted=seconds >= 120)

    def test_vertical_and_square_through_180_seconds_remain_shorts(self):
        for width, height, seconds in ((1080, 1920, 119), (1080, 1920, 180), (1080, 1080, 180)):
            with self.subTest(width=width, height=height, seconds=seconds):
                self.exercise_review_and_queue(width, height, seconds, permitted=True, short=True)
