import time
import unittest
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import telegram_review as telegram
from telegram_fixtures import owner_card
from test_editorial_description import editorial_upload


class LongAdsReceiptTests(unittest.TestCase):
    def test_actual_published_long_receipt_adds_studio_link_shorts_unchanged(self):
        title="صحبت‌های مربی تیم نمونه بعد از مسابقه"
        for route in ("telegram_review","manual_link","trusted_show"):
            with self.subTest(route=route):
                ok,insert,card,*_=editorial_upload(title,"",route=route,
                    programme="VIDEOCAST" if route=="trusted_show" else None)
                self.assertTrue(ok)
                self.assertEqual(card["status"],"published")
                self.assertIn("https://www.youtube.com/watch?v=local-fixture",card["notice"])
                self.assertIn("https://studio.youtube.com/video/local-fixture/monetization",card["notice"])
                self.assertEqual(card["notice"].count("https://studio.youtube.com/"),1)
                self.assertIn("بررسی",card["notice"])
                self.assertIn("در صورت",card["notice"])
                body=insert.call_args.kwargs["body"]
                self.assertEqual(body["status"],{"privacyStatus":"public","selfDeclaredMadeForKids":False})
        ok,insert,card,*_=editorial_upload(title,"",short=True)
        self.assertTrue(ok)
        self.assertEqual(card["notice"],"منتشر شد: https://www.youtube.com/watch?v=local-fixture")

    def test_existing_notice_delivery_retries_and_does_not_duplicate(self):
        item={"status":"approved","message_id":12,"card":"پیشنهاد"}
        telegram.mark_published(item,"Fixture1234",is_short=False)
        state={"telegram_review":{"items":{"footballi:1":item}}}
        reviewer=telegram.TelegramReview("fixture",17)
        with patch.object(reviewer,"call",side_effect=[None,True]) as call:
            reviewer.flush_notices(state,time.monotonic()+100)
            self.assertIn("notice",item)
            reviewer.flush_notices(state,time.monotonic()+100)
            self.assertNotIn("notice",item)
            telegram.mark_published(item,"Fixture1234",is_short=False)
            reviewer.flush_notices(state,time.monotonic()+100)
        self.assertEqual(call.call_count,2)
        self.assertEqual(call.call_args_list[0],call.call_args_list[1])
        self.assertIn("monetization",call.call_args.kwargs["text"])

    def test_unique_reconciliation_uses_verified_format_and_skips_unknown_or_short(self):
        for fmt,expect in (("main",True),("short",False),(None,False)):
            with self.subTest(fmt=fmt):
                item={"title":"مصاحبه نمونه","url":"https://footballi.net/video/1234",
                      "mp4_url":"fixture.mp4","source":"footballi_web"}
                if fmt:
                    item["pending_publication_measurement"]={"format":fmt}
                key=telegram.source_id(item)
                card=owner_card(item,"a"*64)
                card["status"]="upload_uncertain"
                card["upload_reconciliation"]=uploader.WEBSITE_TAG_RECONCILIATION
                state={"pending_queue":[item],"uploaded_urls":[],"seen_mp4s":[],"uploaded_titles":[],
                       "seen_raw_titles":[],"published_metadata":{},"telegram_review":{"items":{key:card}}}
                row={"video_id":"Fixture1234","title":item["title"],"public":True,
                     "owner_tag_scan_complete":True,"reconciliation_tags":[uploader.instagram_reconciliation_tag(card)]}
                uploader.reconcile_telegram_uploads(state,[row,row])
                self.assertEqual(card["status"],"upload_uncertain")
                self.assertNotIn("studio.youtube.com",card["notice"])
                uploader.reconcile_telegram_uploads(state,[row])
                self.assertEqual(card["status"],"published")
                self.assertEqual("studio.youtube.com" in card["notice"],expect)
                old=card["notice"]
                uploader.reconcile_telegram_uploads(state,[row])
                self.assertEqual(card["notice"],old)

    def test_manual_link_and_trusted_show_use_existing_private_receipt_channel(self):
        for fields in ({"request_message_id":19},{"approval":{"route":"trusted_show"}}):
            with self.subTest(fields=fields):
                item={"status":"approved",**fields}
                telegram.mark_published(item,"Fixture1234",is_short=False)
                state={"telegram_review":{"items":{"footballi:1":item}}}
                reviewer=telegram.TelegramReview("fixture",17)
                with patch.object(reviewer,"call",return_value=True) as call:
                    reviewer.flush_notices(state,time.monotonic()+100)
                    reviewer.flush_notices(state,time.monotonic()+100)
                call.assert_called_once()
                self.assertEqual(call.call_args.args,("sendMessage",))
                self.assertEqual(call.call_args.kwargs["chat_id"],17)
                self.assertEqual(call.call_args.kwargs["text"].count("studio.youtube.com"),1)
                self.assertNotIn("notice",item)
