import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace
from googleapiclient.errors import HttpError
from PIL import Image

import instagram_cover as cover
import footballi_uploader as uploader
import originals_policy as policy
import telegram_review as telegram
from test_instagram_review_recovery import reel

CODE="TestDemo001"
KEY=f"instagram:{CODE}"
OLD="https://scontent.cdninstagram.com/old.jpg?oe=fixture"
NEW="https://scontent.cdninstagram.com/new.jpg?oe=fixture"
RAW="  📌مصاحبه با مدیر تیم نمونه پس از دیدار\n#تیم_نمونه  "


class IntegratedReelCoverTests(unittest.TestCase):
    def test_recovery_and_owner_link_through_approval_upload_and_processing(self):
        image=io.BytesIO()
        Image.new("RGB",(32,48),(25,51,81)).save(image,format="PNG")
        original=image.getvalue()
        for route in ("audio_refresh","explicit_link"):
            for variant in ("exact","missing","mismatch","poster_mismatch","api_denied"):
                with self.subTest(route=route,variant=variant):
                    old=reel(CODE,telegram_screening="missing_audio",poster_url=OLD,
                             instagram_cover={"source_id":KEY,"url":OLD})
                    fresh=reel(CODE,mp4_url="https://example.invalid/fresh.mp4",instagram_raw_caption=RAW,
                               poster_url=NEW,instagram_cover={"source_id":KEY,"url":NEW})
                    if variant=="missing":
                        fresh.pop("instagram_cover")
                        fresh.pop("poster_url")
                    elif variant=="mismatch":
                        fresh["instagram_cover"]["source_id"]="instagram:OtherDemo001"
                    elif variant=="poster_mismatch":
                        fresh["poster_url"]=OLD
                    has_cover=variant in {"exact","api_denied"}
                    state={"pending_queue":[],"originals_waiting":[old],"seen_mp4s":[],"uploaded_urls":[],
                           "rejected_urls":[],"uploaded_titles":[],"seen_raw_titles":[],"daily_uploads":{},
                           "last_run":{"uploads":{},"learning":{}},"telegram_review":{"items":{}}}
                    reviewer=telegram.TelegramReview("fixture",123)
                    api=Mock()
                    api.videos.return_value.insert.return_value.next_chunk.return_value=(None,{"id":"new-demo-short"})
                    def download(candidate,destination,*args,**kwargs):
                        self.assertEqual(candidate["mp4_url"],fresh["mp4_url"])
                        Path(destination).write_bytes(b"fresh synthetic media")
                        return fresh["mp4_url"]
                    def card_send(card):
                        card["message_id"]=78
                        return True
                    with tempfile.TemporaryDirectory() as directory, \
                         patch.dict(os.environ,{"FOOTBALLI_ORIGINALS_ONLY":"true","FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                             "FOOTBALLI_TELEGRAM_CHECKPOINT":"false","GEMINI_API_KEY":"","ARVAN_API_KEY":""}), \
                         patch.object(uploader,"fetch_instagram_reels",return_value=[reel("WrongDemo001"),fresh]), \
                         patch.object(uploader,"download_candidate",side_effect=download), \
                         patch.object(uploader,"get_exact_video_dimensions",return_value=(1080,1920,20)), \
                         patch.object(uploader.media_utils,"inspect_audio_file",return_value=(None,-3)), \
                         patch.object(policy,"audit_with_ai",return_value="ai_unavailable"), \
                         patch.object(uploader,"save_state"),patch.object(telegram,"checkpoint"), \
                         patch.object(reviewer,"send_card",side_effect=card_send), \
                         patch.object(uploader,"MediaFileUpload"),patch.object(uploader,"add_video_to_playlists"):
                        if route=="explicit_link":
                            self.assertIn("کارت",reviewer.register_link(state,old["url"],1))
                            staged=uploader.prepare_telegram_link_requests(reviewer,state,directory,time.monotonic()+400)
                            policy.repartition_queue(state,staged,approvals={})
                        uploader.propose_telegram_reviews(reviewer,state,directory,time.monotonic()+400)
                        card=state["telegram_review"]["items"][KEY]
                        self.assertEqual(card["status"],"waiting")
                        self.assertNotIn("request_message_id",card)
                        self.assertEqual(state["pending_queue"],[])
                        item=state["originals_waiting"][0]
                        if has_cover:
                            self.assertEqual(cover.verified(item),{"source_id":KEY,"url":NEW})
                            self.assertNotEqual(item["poster_url"],OLD)
                        else:
                            self.assertNotIn("instagram_cover",item)
                            self.assertFalse(item.get("poster_url"))
                        # Only the actual authenticated card decision admits publication.
                        reviewer.decide(state["telegram_review"],{"from":{"id":123},
                            "message":{"chat":{"id":123,"type":"private"},"message_id":78},
                            "data":"a:"+card["button_id"]})
                        policy.repartition_queue(state,approvals=telegram.approvals_for(state))
                        self.assertEqual(len(state["pending_queue"]),1)
                        item=state["pending_queue"][0]
                        item["learning_factor"]=1
                        path=str(Path(directory)/"review.mp4")
                        self.assertTrue(uploader.publish_candidate(api,state,{"revision":"test"},"today",item,
                            "SHORTS",True,False,path,"",None,time.monotonic()+150))
                        self.assertEqual(api.videos.return_value.insert.call_args.kwargs["body"]["snippet"]["description"],RAW)
                        api.thumbnails.assert_not_called()
                        pending=state.get("instagram_cover_pending",{})
                        if not has_cover:
                            self.assertFalse(pending)
                            continue
                        self.assertEqual(pending["new-demo-short"]["url"],NEW)
                        api.videos.return_value.list.return_value.execute.side_effect=[
                            {"items":[{"id":"new-demo-short","processingDetails":{"processingStatus":"processing"},"status":{"privacyStatus":"public"}}]},
                            {"items":[{"id":"new-demo-short","processingDetails":{"processingStatus":"succeeded"},"status":{"privacyStatus":"public"}}]}]
                        response=Mock(status_code=200,headers={"Content-Length":str(len(original))})
                        response.__enter__=Mock(return_value=response)
                        response.__exit__=Mock(return_value=False)
                        response.iter_content.return_value=[original]
                        if variant=="api_denied":
                            api.thumbnails.return_value.set.return_value.execute.side_effect=HttpError(
                                SimpleNamespace(status=403,reason="denied"),b"{}")
                        now=time.time()
                        with patch.object(cover.requests,"get",return_value=response) as get, \
                             patch.object(cover,"MediaFileUpload",side_effect=lambda path,**kw:Path(path).read_bytes()), \
                             patch.object(cover.time,"time",return_value=now):
                            cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
                            get.assert_not_called()
                            with patch.object(cover.time,"time",return_value=now+cover.RETRY_SECONDS+1):
                                cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
                            self.assertEqual(get.call_args.args[0],NEW)
                            self.assertEqual(api.thumbnails.return_value.set.call_args.kwargs["media_body"],original)
                            api.thumbnails.return_value.set.assert_called_once()
                            self.assertFalse(state["instagram_cover_pending"])
                            self.assertEqual(state["published_metadata"]["new-demo-short"]["thumbnail"]["outcome"],
                                             "api_rejected" if variant=="api_denied" else "accepted")
                            cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
                            api.thumbnails.return_value.set.assert_called_once()

    def test_regular_approved_media_refresh_clears_old_cover_when_new_one_is_unverified(self):
        from telegram_fixtures import owner_card
        for valid in (True,False):
            old=reel(CODE,poster_url=OLD,instagram_cover={"source_id":KEY,"url":OLD},download_failures=1)
            fresh=reel(CODE,mp4_url="https://example.invalid/fresh.mp4",poster_url=NEW)
            if valid:
                fresh["instagram_cover"]={"source_id":KEY,"url":NEW}
            card=owner_card(old,"a"*64)
            state={"seen_mp4s":[],"telegram_review":{"items":{KEY:card}}}
            with patch.object(uploader,"fetch_instagram_reels",return_value=[fresh]), \
                 patch.object(uploader.media_utils,"download_file",return_value=True):
                self.assertEqual(uploader.download_candidate(old,"fixture.mp4",state,time.monotonic()+400),fresh["mp4_url"])
            if valid:
                self.assertEqual(cover.verified(old),fresh["instagram_cover"])
            else:
                self.assertNotIn("instagram_cover",old)
                self.assertFalse(old.get("poster_url"))
