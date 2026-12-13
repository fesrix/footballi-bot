import unittest
from unittest.mock import patch

import source_packaging as packaging
import footballi_uploader as uploader
from test_editorial_description import editorial_upload


class InstagramEventTitleTests(unittest.TestCase):
    def test_long_editorial_intro_before_semicolon_retains_role_and_event(self):
        cases=(
            ("صحبت‌های جنجالی مدیرعامل تیم سپیدار بعد از بازی با تیم باران؛ او برای خودش ابراز تاسف کرد که در این فوتبال حضور دارد!",
             "ابراز تاسف مدیرعامل تیم سپیدار بعد از بازی با تیم باران"),
            ("صحبت‌های شنیدنی سرمربی تیم نمونه پیش از رقابت با تیم پارس؛ او درباره مسائل مختلف تمرین و آمادگی ورزشکاران توضیح داد!",
             "صحبت‌های سرمربی تیم نمونه پیش از رقابت با تیم پارس"),
            ("گفت‌وگوی اختصاصی مربی تیم شنا پس از مسابقات انتخابی؛ او درباره شرایط تمرین و آمادگی ورزشکاران در هفته‌های گذشته توضیح داد!",
             "گفت‌وگوی اختصاصی مربی تیم شنا پس از مسابقات انتخابی"),
        )
        for title,expected in cases:
            raw=".\n"+title+" \n\n#تیم_سپیدار"
            for reply in (None,{"refusal":"fixture"},{"title":0,"context":[],"hashtags":[],"tags":[],"written_title":"مربی تیم دیگری اخراج شد"}):
                with self.subTest(expected=expected,reply=reply):
                    ok,insert,card,_,verify,_=editorial_upload(title,"",instagram=True,short=True,caption=raw,
                        raw_caption=raw,reply=reply)
                    self.assertTrue(ok)
                    snippet=insert.call_args.kwargs["body"]["snippet"]
                    self.assertEqual(snippet["title"],expected)
                    self.assertEqual(snippet["description"],raw)
                    self.assertLessEqual(len(expected),100)
                    verify.assert_called_once()

    def test_generic_label_is_not_a_public_title_and_valid_original_is_preserved(self):
        ok,insert,card,_,_,_=editorial_upload("ویدیوی فوتبالی","",instagram=True,short=True,
                                               caption="#فوتبالی",raw_caption="#فوتبالی")
        self.assertFalse(ok)
        insert.assert_not_called()
        self.assertEqual(card["status"],"approved")
        self.assertTrue(card.get("instagram_title_required"))
        title="مربی تیم نمونه: هنوز نتیجه بررسی مشخص نیست"
        ok,insert,*_=editorial_upload(title,"",instagram=True,short=True,caption="#فوتبالی",raw_caption="#فوتبالی")
        self.assertTrue(ok)
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"],title)

    def test_only_authorized_owner_title_releases_exact_approved_hold(self):
        import hashlib
        import os
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import Mock
        import telegram_review as telegram
        from telegram_fixtures import owner_card
        item={"url":"https://www.instagram.com/reel/SparseDemo001/","title":"ویدیوی فوتبالی",
              "description":"#تیم_نمونه","instagram_raw_caption":"#تیم_نمونه",
              "source":"instagram","source_metadata":{"ownerUsername":"footballiapp"},"mp4_url":"fixture.mp4",
              "learning_factor":1,"is_short":True}
        key=telegram.source_id(item)
        data=b"synthetic approved file"
        card=owner_card(item,hashlib.sha256(data).hexdigest())
        state={"telegram_review":{"items":{key:card},"offset":0},"pending_queue":[item],
               "uploaded_urls":[],"seen_mp4s":[],"uploaded_titles":[],"seen_raw_titles":[],
               "daily_uploads":{},"last_run":{"uploads":{},"learning":{}}}
        reviewer=telegram.TelegramReview("fixture",91)
        api=Mock()
        api.videos.return_value.insert.return_value.next_chunk.return_value=(None,{"id":"fixture-short"})
        title="نشست خبری مربی تیم نمونه پس از مسابقه"
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ,{"FOOTBALLI_ORIGINALS_ONLY":"true","FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                "FOOTBALLI_TELEGRAM_CHECKPOINT":"false","GEMINI_API_KEY":"","ARVAN_API_KEY":""}), \
             patch.object(uploader,"save_state"),patch.object(telegram,"checkpoint"), \
             patch.object(uploader,"MediaFileUpload"),patch.object(uploader,"add_video_to_playlists"):
            path=Path(directory)/"video.mp4";path.write_bytes(data)
            def publish():
                return uploader.publish_candidate(api,state,{"revision":"test"},"today",item,"SHORTS",
                    True,False,str(path),"",None,time.monotonic()+150)
            self.assertFalse(publish())
            self.assertTrue(card["instagram_title_required"])
            code=card["button_id"][:12].upper()
            def update(n,owner,provided):
                return {"update_id":n,"message":{"message_id":n,"from":{"id":owner},
                        "chat":{"id":owner,"type":"private"},"text":f"/title {code} {provided}"}}
            with patch.object(reviewer,"call",return_value=[update(1,92,title),update(2,91,"موضوع ویدیو: تیم نمونه")]):
                reviewer.poll(state,Mock())
            self.assertFalse(telegram.approved_instagram_editorial_title(key,card))
            with patch.object(reviewer,"call",return_value=[update(3,91,title)]):
                reviewer.poll(state,Mock())
            self.assertEqual(telegram.approved_instagram_editorial_title(key,card),title)
            self.assertTrue(publish())
            api.videos.return_value.insert.assert_called_once()
            self.assertEqual(api.videos.return_value.insert.call_args.kwargs["body"]["snippet"]["title"],title)
            self.assertEqual(api.videos.return_value.insert.call_args.kwargs["body"]["snippet"]["description"],"#تیم_نمونه")
            self.assertFalse(telegram.approved_instagram_editorial_title(key,card))

    def test_valid_model_can_select_second_safe_source_title_and_raw_caption_is_authoritative(self):
        title="صحبت‌های جنجالی مدیرعامل تیم سپیدار بعد از بازی با تیم باران؛ او برای خودش ابراز تاسف کرد که در این فوتبال حضور دارد!"
        raw=".\n"+title+"\n\n#تیم_سپیدار"
        for reply,expected in (
            ({"title":1,"context":[],"hashtags":[],"tags":[]}, "صحبت‌های مدیرعامل تیم سپیدار بعد از بازی با تیم باران"),
            ({"title":99,"context":[],"hashtags":[],"tags":[],"written_title":"مربی اخراج شد"}, "ابراز تاسف مدیرعامل تیم سپیدار بعد از بازی با تیم باران")):
            ok,insert,_,_,_,_=editorial_upload("موضوع ویدیو: تیم سپیدار","",instagram=True,short=True,
                caption="موضوع ویدیو: تیم سپیدار",raw_caption=raw,reply=reply)
            self.assertTrue(ok)
            self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"],expected)
            self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["description"],raw)

    def test_independent_intro_never_assigns_a_pronoun_to_multiple_speakers_or_a_topic_person(self):
        for lead in (
            "صحبت‌های مدیرعامل سپیدار و سرمربی تیم باران بعد از بازی",
            "صحبت‌های مدیرعامل سپیدار درباره مربی تیم باران",
        ):
            raw=lead+"؛ او برای خودش ابراز تاسف کرد که در این فوتبال حضور دارد!"
            result=packaging.short_caption_title_evidence(raw,raw)
            self.assertNotIn("ابراز تاسف", " ".join(result.get("titles",[])))
