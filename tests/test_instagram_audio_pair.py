import hashlib
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

import instagram_audio as tracks
import footballi_uploader as uploader
import originals_policy as policy
import scrapers
import telegram_review as telegram

SOURCE="https://www.instagram.com/reel/FixtureReel001/"
VIDEO="https://scontent.cdninstagram.com/v/fixture.mp4"
AUDIO="https://scontent.cdninstagram.com/a/fixture.mp4"


def row():
    return {"url":SOURCE,"shortCode":"FixtureReel001","ownerUsername":"footballiapp",
            "videoUrl":VIDEO,"audioUrl":AUDIO,"caption":"مصاحبه با مربی نمونه",
            "timestamp":time.time(),"musicInfo":{"artist_name":"footballiapp","song_name":"Original audio",
                "uses_original_audio":True,"should_mute_audio":False,"audio_id":"123456789"}}


def candidate():
    item=row()
    return {"url":SOURCE,"source_url":SOURCE,"source":"instagram","mp4_url":VIDEO,"is_short":True,
            "title":item["caption"],"description":item["caption"],"instagram_raw_caption":item["caption"],
            "source_metadata":{"ownerUsername":"footballiapp","musicInfo":item["musicInfo"]},
            "originals_decision":"editorial_approval_missing","source_published_at":time.time()-60,
            "instagram_audio_pair":tracks.capture(item,SOURCE)}


class ExactPairTests(unittest.TestCase):
    def test_same_row_only_and_no_auth_or_mute(self):
        item=row()
        self.assertTrue(tracks.capture(item,SOURCE))
        for changed in ({"shortCode":"Other"},{"ownerUsername":"other"},{"audioUrl":"https://evil.invalid/audio.mp4"},
                        {"audioUrl":VIDEO},{"audioUrl":AUDIO+"?access_token=secret"},
                        {"musicInfo":dict(item["musicInfo"],should_mute_audio=True)},
                        {"musicInfo":dict(item["musicInfo"],artist_name="thirdparty")}):
            self.assertIsNone(tracks.capture(dict(item,**changed),SOURCE))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg required")
    def test_actual_review_and_repeat_exact_bytes_from_same_row_tracks(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            video=root/"v.mp4"; audio=root/"a.m4a"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=c=blue:s=720x1280:r=5",
                "-t","2","-c:v","mpeg4",str(video)],check=True,timeout=20)
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=f=420:r=44100",
                "-t","2","-c:a","aac",str(audio)],check=True,timeout=20)
            payloads={VIDEO:video.read_bytes(),AUDIO:audio.read_bytes()}
            fetched=[]
            def get(url,**kwargs):
                fetched.append(url)
                result=MagicMock(status_code=200,headers={"Content-Length":str(len(payloads[url]))})
                result.__enter__.return_value=result
                result.iter_content.return_value=[payloads[url]]
                return result
            session=MagicMock()
            session.__enter__.return_value.get.side_effect=get
            item=candidate()
            key=telegram.source_id(item)
            state={"pending_queue":[],"originals_waiting":[item],"seen_mp4s":[],
                   "uploaded_urls":[],"rejected_urls":[],"uploaded_titles":[],"seen_raw_titles":[],
                   "daily_uploads":{},"last_run":{"uploads":{},"learning":{}},
                   "telegram_review":{"items":{}}}
            reviewer=telegram.TelegramReview("fixture",123)
            def send_card(card):
                card["message_id"]=78
                return True
            with patch.object(tracks.requests,"Session",return_value=session),patch.object(policy,"audit_with_ai",return_value="ai_unavailable"), \
                 patch.object(telegram,"checkpoint"),patch.object(reviewer,"send_card",side_effect=send_card), \
                 patch.dict(os.environ,{"FOOTBALLI_ORIGINALS_ONLY":"true","FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                      "GEMINI_API_KEY":"","ARVAN_API_KEY":"","FOOTBALLI_TELEGRAM_CHECKPOINT":"false"}):
                uploader.propose_telegram_reviews(reviewer,state,directory,time.monotonic()+400)
                approved_bytes=(root/"review.mp4").read_bytes()
                self.assertEqual(state["telegram_review"]["items"][key]["sha256"],hashlib.sha256(approved_bytes).hexdigest())
                self.assertEqual(state["telegram_review"]["items"][key]["status"],"waiting")
                self.assertTrue(item["instagram_audio_muxed"])
                self.assertEqual(fetched,[VIDEO,AUDIO])
                second=root/"second.mp4"
                self.assertEqual(uploader.download_candidate(item,str(second),state,time.monotonic()+400),VIDEO)
                self.assertEqual(second.read_bytes(),approved_bytes)
                self.assertEqual(uploader.media_utils.inspect_audio_file(str(second))[0],None)
                card=state["telegram_review"]["items"][key]
                reviewer.decide(state["telegram_review"],{"from":{"id":123},
                    "message":{"chat":{"id":123,"type":"private"},"message_id":78},"data":"a:"+card["button_id"]})
                policy.repartition_queue(state,approvals=telegram.approvals_for(state))
                self.assertEqual(len(state["pending_queue"]),1)
                item["learning_factor"]=1
                api=Mock()
                api.videos.return_value.insert.return_value.next_chunk.return_value=(None,{"id":"fixture-short"})
                with patch.object(uploader,"save_state"),patch.object(uploader,"MediaFileUpload"),patch.object(uploader,"add_video_to_playlists"):
                    self.assertTrue(uploader.publish_candidate(api,state,{"revision":"test"},"today",item,
                        "SHORTS",True,False,str(second),"",None,time.monotonic()+150))
                self.assertEqual(api.videos.return_value.insert.call_args.kwargs["body"]["snippet"]["description"],item["instagram_raw_caption"])
                self.assertEqual(card["status"],"published")

    def test_actual_scraper_captures_audio_url_without_paid_download_or_transcript(self):
        client=Mock()
        client.actor.return_value.call.return_value={"defaultDatasetId":"fixture"}
        client.dataset.return_value.iterate_items.return_value=[row(),dict(row(),shortCode="wrong",url=SOURCE+"other")]
        with patch.dict(os.environ,{"APIFY_TOKEN":"fixture"}),patch("apify_client.ApifyClient.with_custom_http_client",return_value=client):
            items=scrapers.fetch_instagram_reels({},originals_review=True)
        self.assertEqual(tracks.verified(items[0]),tracks.capture(row(),SOURCE))
        args=client.actor.return_value.call.call_args.kwargs["run_input"]
        self.assertNotIn("includeDownloadedVideo",args)
        self.assertNotIn("includeTranscript",args)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg required")
    def test_mismatched_duration_and_no_audio_response_do_not_modify_picture(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            video=root/"picture.mp4"; audio=root/"short.m4a"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=c=red:s=720x1280:r=5",
                "-t","3","-c:v","mpeg4",str(video)],check=True,timeout=20)
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=f=420:r=44100",
                "-t","1","-c:a","aac",str(audio)],check=True,timeout=20)
            before=video.read_bytes()
            def copy_audio(url,path,*args):
                Path(path).write_bytes(audio.read_bytes())
                return True
            with patch.object(tracks,"download_track",side_effect=copy_audio):
                self.assertEqual(tracks.recover_picture(str(video),tracks.capture(row(),SOURCE),time.monotonic()+100),"audio_timing_mismatch")
            self.assertEqual(video.read_bytes(),before)
            with patch.object(tracks,"download_track",return_value=False):
                self.assertEqual(tracks.recover_picture(str(video),tracks.capture(row(),SOURCE),time.monotonic()+100),"audio_download_failed")
            self.assertEqual(video.read_bytes(),before)
            self.assertEqual(uploader.media_utils.inspect_audio_file(str(video))[0],"missing_audio")

    def test_track_http_rejects_redirect_partial_and_truncated_response(self):
        for status,length,chunks in ((302,"2000",[b"x"*2000]),(206,"2000",[b"x"*2000]),(200,"2000",[b"x"*1100])):
            with self.subTest(status=status,length=length),tempfile.TemporaryDirectory() as directory:
                response=MagicMock(status_code=status,headers={"Content-Length":length})
                response.__enter__.return_value=response
                response.iter_content.return_value=chunks
                session=MagicMock()
                session.__enter__.return_value.get.return_value=response
                target=str(Path(directory)/"track.mp4")
                with patch.object(tracks.requests,"Session",return_value=session):
                    self.assertFalse(tracks.download_track(AUDIO,target,time.monotonic()+20,tracks.MAX_AUDIO))
                self.assertFalse(Path(target).exists())
                self.assertFalse(session.__enter__.return_value.get.call_args.kwargs["allow_redirects"])
