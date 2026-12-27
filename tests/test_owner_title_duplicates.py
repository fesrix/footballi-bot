import hashlib
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
from telegram_fixtures import owner_card


SOURCE = "https://footballi.net/video/1081562"
TITLE = "کارشناسی داوری استقلال - شمس آذر با غلامرضا جباری"
PREVIOUS = "کارشناسی داوری استقلال - نفتچی با غلامرضا جباری"
OFFICIAL = "غلامرضا جباری تصمیم‌های داوری دیدار استقلال و شمس‌آذر را بررسی کرد."
MEDIA = "https://vod.cdnboks.com/review.mp4"
BYTES = b"official file fixture"
DIGEST = hashlib.sha256(BYTES).hexdigest()


class OwnerTitleDuplicateTests(unittest.TestCase):
    def run_queue(self, *, status="approved", tamper=False, changed=False, kind=None,
                  route="telegram_review", factor=1, missing_learning=False):
        item = {"url": SOURCE, "title": TITLE, "description": OFFICIAL,
                "source_editorial_description": OFFICIAL, "mp4_url": MEDIA, "source": "footballi_web",
                "exact_mp4": True, "is_short": False, "learning_factor": factor}
        card = owner_card(item, DIGEST, route=route, approved=status != "waiting")
        card["status"] = status
        if tamper:
            card["approval"]["visual_rights_confirmed"] = False
        key = uploader.telegram.source_id(item)
        items = {key: card}
        if kind in {"published_hash", "uncertain_hash"}:
            items["footballi:1070000"] = {"status": "published" if kind == "published_hash"
                                        else "upload_uncertain", "preview": False, "sha256": DIGEST}
        state = {"pending_queue": [item], "telegram_review": {"items": items},
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        if missing_learning:
            state["last_run"].pop("learning")
        urls = {SOURCE + "/other-slug"} if kind == "source" else set()
        files = {MEDIA if kind == "file" else MEDIA + "?resolved=1"} if kind in {"file", "resolved"} else set()
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": "offline-only"}
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            Path(tmp, "video.mp4").write_bytes(BYTES if not changed else b"changed")
            stack.enter_context(patch.dict(os.environ, {"FOOTBALLI_ORIGINALS_ONLY": "true",
                "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
                "FOOTBALLI_PACKAGING_PILOT": "false", "GEMINI_API_KEY": "", "ARVAN_API_KEY": ""}))
            for name in ("save_state", "MediaFileUpload", "add_video_to_playlists"):
                stack.enter_context(patch.object(uploader, name))
            for name, result in {
                "call_prepare_thumbnail": None, "publication_block": "",
                "get_exact_video_dimensions": (1920, 1080, 379),
                "download_candidate": MEDIA + "?resolved=1" if kind == "resolved" else MEDIA,
            }.items():
                stack.enter_context(patch.object(uploader, name, return_value=result))
            stack.enter_context(patch.object(uploader.media_utils, "inspect_audio_file",
                                            return_value=("", -0.5)))
            uploader.process_queue(youtube, state, {"revision": "test"}, "today", {uploader.normalize_persian(PREVIOUS).lower()},
                                   urls, files, tmp, time.monotonic() + 180, priority_only=True)
            return card, insert, state, uploader.download_candidate.call_count

    def test_exact_verified_distinct_footage_is_not_blocked_by_archive_title(self):
        for route in ("telegram_review", "manual_link"):
            with self.subTest(route=route):
                card, insert, _, _ = self.run_queue(route=route)
                insert.assert_called_once()
                self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"], TITLE)
                self.assertEqual(card["status"], "published")

    def test_learning_telemetry_preserves_valid_ranking_and_neutralizes_invalid_values(self):
        for factor, expected in ((1.15, 1.15), (.8, .8), (None, 1.0),
                                 (float("nan"), 1.0), (float("inf"), 1.0),
                                 (True, 1.0), ("1.1", 1.0), (-1, 1.0)):
            with self.subTest(factor=factor):
                card, insert, state, _ = self.run_queue(factor=factor)
                insert.assert_called_once()
                self.assertEqual(card["status"], "published")
                self.assertEqual(state["last_run"]["learning"]["selected_factor"], expected)

    def test_missing_learning_summary_does_not_interrupt_confirmed_publication(self):
        card, insert, state, _ = self.run_queue(missing_learning=True)
        insert.assert_called_once()
        self.assertEqual(card["status"], "published")
        self.assertEqual(state["last_run"]["learning"]["selected_factor"], 1)

    def test_stronger_duplicate_signals_still_block(self):
        for kind, reason, downloads in (("source", "source", 0), ("file", "file", 0),
                                         ("resolved", "file", 1), ("published_hash", "hash", 1),
                                         ("uncertain_hash", "hash", 1)):
            with self.subTest(kind=kind):
                card, insert, _, count = self.run_queue(kind=kind)
                insert.assert_not_called()
                self.assertEqual((card["status"], card["duplicate_kind"], count),
                                 ("duplicate", reason, downloads))

    def test_changed_bytes_and_invalid_approval_never_reach_insert(self):
        for options, status in (({"changed": True}, "file_changed"),
                                ({"tamper": True}, "duplicate"),
                                ({"status": "waiting"}, "waiting"),
                                ({"status": "upload_uncertain"}, "upload_uncertain"),
                                ({"status": "published"}, "published")):
            with self.subTest(options=options):
                card, insert, _, _ = self.run_queue(**options)
                insert.assert_not_called()
                self.assertEqual(card["status"], status)

    def test_old_title_only_skip_can_be_reconsidered_by_a_new_link_not_hard_duplicate(self):
        for kind in ("title", "source", "file", "hash"):
            self.assertEqual(uploader.telegram.link_request_can_reopen({
                "status": "duplicate", "duplicate_kind": kind,
            }), kind == "title")
