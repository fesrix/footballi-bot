import hashlib
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import source_packaging as packaging
from telegram_fixtures import owner_card

# Synthetic attributed claims, matching the grammar and length of the real hold.
TITLE = "نوید نمونه خطاب به مدیر تیم: هفته پنجم به‌ دنبال سرمربی ایتالیایی رفتید، چون به مربی جوان اعتقاد نداشتید!"
EXPECTED = "نوید نمونه خطاب به مدیر تیم: هفته ۵ به دنبال سرمربی ایتالیایی رفتید، چون به مربی جوان اعتقاد نداشتید"
DATA = b"synthetic exact approved video"

class InstagramTitleRecoveryTests(unittest.TestCase):
    def run_queue(self, title=TITLE, caption=None, *, status="approved", changed=False,
                  tamper=False, manual="", repeat=1, hold=True):
        raw = caption if caption is not None else title + "\n\n#تیم_نمونه"
        item = {"url": "https://www.instagram.com/reel/TitleFixture01/", "title": title,
                "description": raw, "instagram_raw_caption": raw, "source": "instagram",
                "source_metadata": {"ownerUsername": "footballiapp"}, "mp4_url": "fixture.mp4",
                "is_short": True, "verified_is_short": True, "learning_factor": 1}
        key = uploader.telegram.source_id(item)
        card = owner_card(item, hashlib.sha256(DATA).hexdigest())
        card["status"] = status
        if hold:
            item["instagram_title_hold"] = True
            card["instagram_title_required"] = True
        if tamper:
            card["approval"]["visual_rights_confirmed"] = False
        if manual:
            card["instagram_editorial_title"] = {"title": manual, "sha256": card["sha256"]}
        state = {"pending_queue": [item], "telegram_review": {"items": {key: card}},
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        api = Mock()
        insert = api.videos.return_value.insert
        insert.return_value.next_chunk.return_value = (None, {"id": "synthetic-short"})
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            Path(tmp, "video.mp4").write_bytes(b"changed" if changed else DATA)
            stack.enter_context(patch.dict(os.environ, {"FOOTBALLI_ORIGINALS_ONLY": "true",
                "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
                "FOOTBALLI_PACKAGING_PILOT": "false", "GEMINI_API_KEY": "fixture", "ARVAN_API_KEY": ""}))
            for name in ("save_state", "MediaFileUpload", "add_video_to_playlists"):
                stack.enter_context(patch.object(uploader, name))
            for name, result in {"publication_block": "", "get_exact_video_dimensions": (1080,1920,16),
                                 "download_candidate": item["mp4_url"], "call_prepare_thumbnail": None}.items():
                stack.enter_context(patch.object(uploader, name, return_value=result))
            stack.enter_context(patch.object(uploader.media_utils, "inspect_audio_file", return_value=("",-1.4)))
            post = stack.enter_context(patch.object(uploader.ai_seo.requests, "post", side_effect=AssertionError("No provider call")))
            for _ in range(repeat):
                uploader.process_queue(api, state, {"revision": "test"}, "today", set(), set(), set(),
                    tmp, time.monotonic()+180, priority_only=True)
            return item, card, insert, uploader.download_candidate.call_count, post.call_count, raw

    def test_held_attributed_negative_claim_recovers_without_ai(self):
        for hold in (True, False):
            with self.subTest(hold=hold):
                item, card, insert, downloads, calls, raw = self.run_queue(hold=hold)
                insert.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], EXPECTED)
                self.assertEqual(snippet["description"], raw)
                self.assertEqual(card["status"],"published")
                self.assertEqual((downloads,calls),(1,0))

    def test_sparse_and_invalid_hold_never_publish(self):
        for params in ({"title":"ویدیوی فوتبالی","caption":"#نمونه","repeat":3},
                       {"tamper":True},{"changed":True},{"status":"published"},{"status":"upload_uncertain"}):
            with self.subTest(params=params):
                item,card,insert,downloads,calls,_=self.run_queue(**params)
                insert.assert_not_called()
                self.assertEqual(calls,0)
                if not params.get("changed"):
                    self.assertEqual(downloads,0)

    def test_manual_title_keeps_priority(self):
        manual="صحبت‌های مربی تیم نمونه درباره آماده‌سازی بازیکنان"
        _,card,insert,_,calls,raw=self.run_queue(manual=manual)
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"],manual)
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["description"],raw)
        self.assertEqual(calls,0)

    def test_other_topic_and_legacy_held_event(self):
        for title, expected in (
            ("سرمربی نمونه: اگر شرایط مهیا نشود، در هفته چهارم از بازیکنان جوان تیم ملی والیبال استفاده نخواهیم کرد!",
             "سرمربی نمونه: اگر شرایط مهیا نشود، در هفته ۴ از بازیکنان جوان تیم ملی والیبال استفاده نخواهیم کرد"),
            ("صحبت‌های سرمربی تیم شنا پس از مسابقات انتخابی؛ او درباره شرایط تمرین و آمادگی ورزشکاران در هفته‌های گذشته توضیح داد!",
             "صحبت‌های سرمربی تیم شنا پس از مسابقات انتخابی"),
        ):
            with self.subTest(title=title):
                _,card,insert,_,calls,raw=self.run_queue(title=title)
                insert.assert_called_once()
                snippet=insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"],expected)
                self.assertEqual(snippet["description"],raw)
                self.assertEqual(calls,0)

    def test_compaction_never_detaches_correction_or_slices_unfittable_claim(self):
        for raw in (TITLE+"\nاما این ادعا بعداً تکذیب شد.", TITLE+"\nاین جمله شوخی بود.",
                    "او گفت: "+("عبارت مهم با جزئیات تأییدشده و احتمال تغییر برنامه " * 5)+"تمام شد!",
                    TITLE+"…", TITLE.replace("مربی جوان", "#مربی_جوان")):
            with self.subTest(raw=raw):
                lead=packaging.instagram_caption_headline(raw)
                self.assertEqual(packaging.compact_instagram_caption(lead,raw),"")
