import io
import time
import unittest
from unittest.mock import Mock, patch
from PIL import Image

import instagram_cover as cover
import footballi_uploader as uploader
from test_editorial_description import editorial_upload

SOURCE="https://www.instagram.com/reel/LongDemo001/"
POSTER="https://scontent.cdninstagram.com/image.jpg?oe=fixture"


def candidate_cover():
    return {"poster_url":POSTER, "instagram_cover": {"source_id":"instagram:LongDemo001","url":POSTER}}


class OriginalCoverTests(unittest.TestCase):
    def test_capture_requires_same_id_official_owner_and_allowed_cdn(self):
        row={"url":SOURCE,"shortCode":"LongDemo001","ownerUsername":"footballiapp","displayUrl":POSTER}
        self.assertEqual(cover.capture(row,SOURCE),candidate_cover()["instagram_cover"])
        for changed in ({"shortCode":"Other"}, {"ownerUsername":"other"},
                        {"displayUrl":"https://cdninstagram.com.evil.invalid/a.jpg"},
                        {"displayUrl":"https://scontent.cdninstagram.com/a.jpg?access_token=x"}):
            self.assertIsNone(cover.capture(dict(row,**changed),SOURCE))

    def test_actual_approved_upload_stages_cover_but_no_other_route_does(self):
        for instagram,short,fields,expect in (
            (True,True,candidate_cover(),True), (True,True,{},False),
            (True,True,dict(candidate_cover(),instagram_cover={"source_id":"instagram:Other","url":POSTER}),False),
            (False,True,candidate_cover(),False), (True,False,candidate_cover(),False)):
            with self.subTest(instagram=instagram,short=short,fields=fields), \
                 patch.object(cover,"schedule",wraps=cover.schedule) as schedule:
                ok,insert,card,_,_,thumb=editorial_upload("بازیکن نمونه درباره مسابقه صحبت کرد","",
                    instagram=instagram,short=short,website_fields=fields)
                self.assertTrue(ok)
                self.assertEqual(schedule.call_count, int(expect))
                if expect:
                    state=schedule.call_args.args[0]
                    self.assertIn("local-fixture",state["instagram_cover_pending"])
                    self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["description"],"بازیکن نمونه درباره مسابقه صحبت کرد")
                    thumb.assert_not_called()

    def test_delayed_processing_writes_exact_bytes_once_and_never_reencodes(self):
        import tempfile
        from pathlib import Path
        import telegram_review as telegram
        from telegram_fixtures import owner_card
        image=io.BytesIO()
        Image.new("RGB",(32,48),(31,105,240)).save(image,format="JPEG",quality=73)
        original=image.getvalue()
        item={"source":"instagram","url":SOURCE,"title":"نمونه","source_metadata":{"ownerUsername":"footballiapp"},**candidate_cover()}
        card=owner_card(item,"a"*64)
        telegram.mark_published(card,"new-short")
        state={"published_metadata":{"new-short":{"format":"short","source":"instagram","source_url":SOURCE,
                    "publication_route":"telegram_review"}},
               "telegram_review":{"items":{"instagram:LongDemo001":card}}}
        self.assertTrue(cover.schedule(state,"new-short",item,card))
        api=Mock()
        def listing(status):
            return {"items":[{"id":"new-short","processingDetails":{"processingStatus":status},
                              "status":{"privacyStatus":"public"}}]}
        api.videos.return_value.list.return_value.execute.side_effect=[listing("processing"),listing("succeeded")]
        response=Mock(status_code=200,headers={"Content-Length":str(len(original))})
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        response.iter_content.return_value=[original[:17],original[17:]]
        now=time.time()
        with tempfile.TemporaryDirectory() as directory, patch.object(cover.requests,"get",return_value=response) as get, \
             patch.object(cover,"MediaFileUpload",side_effect=lambda path,**kw:
                           (Path(path).read_bytes(),kw)) as media, patch.object(cover.time,"time",return_value=now):
            save=Mock(); checkpoint=Mock()
            cover.process(api,state,directory,time.monotonic()+120,save,checkpoint)
            self.assertFalse(get.called)
            api.thumbnails.assert_not_called()
            cover.process(api,state,directory,time.monotonic()+120,save,checkpoint)
            self.assertEqual(api.videos.return_value.list.call_count,1)
            with patch.object(cover.time,"time",return_value=now+cover.RETRY_SECONDS+1):
                cover.process(api,state,directory,time.monotonic()+120,save,checkpoint)
            self.assertEqual(api.thumbnails.return_value.set.call_args.kwargs["media_body"],
                             (original,{"mimetype":"image/jpeg","resumable":False}))
            self.assertEqual(api.thumbnails.return_value.set.call_args.kwargs["videoId"],"new-short")
            self.assertEqual(get.call_args.kwargs["allow_redirects"],False)
            checkpoint.assert_called_once()
            self.assertFalse(state["instagram_cover_pending"])
            self.assertEqual(state["published_metadata"]["new-short"]["thumbnail"]["outcome"],"accepted")
            cover.process(api,state,directory,time.monotonic()+120,save,checkpoint)
            api.thumbnails.return_value.set.assert_called_once()

    def test_denied_api_and_unconfirmed_write_do_not_retry(self):
        import tempfile
        from types import SimpleNamespace
        from googleapiclient.errors import HttpError
        from telegram_fixtures import owner_card
        from telegram_review import mark_published
        item={"source":"instagram","url":SOURCE,"title":"نمونه","source_metadata":{"ownerUsername":"footballiapp"},**candidate_cover()}
        for error,outcome in ((HttpError(SimpleNamespace(status=403,reason="denied"),b"{}"),"api_rejected"),
                              (TimeoutError(),"write_unconfirmed")):
            card=owner_card(item,"a"*64);mark_published(card,"new-short")
            state={"published_metadata":{"new-short":{"format":"short","source":"instagram","source_url":SOURCE,
                        "publication_route":"telegram_review"}},
                   "telegram_review":{"items":{"instagram:LongDemo001":card}}}
            self.assertTrue(cover.schedule(state,"new-short",item,card))
            api=Mock()
            api.videos.return_value.list.return_value.execute.return_value={"items":[{"id":"new-short",
                "processingDetails":{"processingStatus":"succeeded"},"status":{"privacyStatus":"public"}}]}
            api.thumbnails.return_value.set.return_value.execute.side_effect=error
            with tempfile.TemporaryDirectory() as directory, patch.object(cover,"_download",return_value=("image/png","")), \
                 patch.object(cover,"MediaFileUpload",return_value="bytes"):
                cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
                cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
            api.thumbnails.return_value.set.assert_called_once()
            self.assertEqual(state["published_metadata"]["new-short"]["thumbnail"]["outcome"],outcome)
            self.assertFalse(state["instagram_cover_pending"])

    def test_unsupported_formats_and_invalid_data_never_pass_download(self):
        import tempfile
        from pathlib import Path
        for fmt, expected in (("PNG","image/png"),("GIF",None),("WEBP",None),(None,None)):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as directory:
                if fmt:
                    data=io.BytesIO()
                    Image.new("RGB",(16,24)).save(data,format=fmt)
                    raw=data.getvalue()
                else:
                    raw=b"<html>not an image</html>"
                response=Mock(status_code=200,headers={"Content-Length":str(len(raw))})
                response.__enter__=Mock(return_value=response)
                response.__exit__=Mock(return_value=False)
                response.iter_content.return_value=[raw]
                with patch.object(cover.requests,"get",return_value=response):
                    path=str(Path(directory)/"fixture.bin")
                    mimetype,_=cover._download(POSTER,path,time.monotonic()+30)
                    self.assertEqual(mimetype,expected)
                    self.assertEqual(Path(path).read_bytes(),raw)

    def test_falsely_bound_pending_record_and_old_short_are_not_written(self):
        import tempfile
        from telegram_fixtures import owner_card
        from telegram_review import mark_published
        item={"source":"instagram","url":SOURCE,"title":"نمونه","source_metadata":{"ownerUsername":"footballiapp"},**candidate_cover()}
        card=owner_card(item,"a"*64);mark_published(card,"new-short")
        state={"published_metadata":{"new-short":{"format":"short","source":"instagram","source_url":SOURCE,
                    "publication_route":"telegram_review"},"old-short":{"format":"short","source":"instagram"}},
               "telegram_review":{"items":{"instagram:LongDemo001":card}}}
        self.assertTrue(cover.schedule(state,"new-short",item,card))
        state["instagram_cover_pending"]["new-short"]["sha256"]="b"*64
        api=Mock()
        with tempfile.TemporaryDirectory() as directory:
            cover.process(api,state,directory,time.monotonic()+120,Mock(),Mock())
        api.videos.assert_not_called()
        api.thumbnails.assert_not_called()
        self.assertNotIn("thumbnail",state["published_metadata"]["old-short"])

    def test_actual_scraper_binds_display_url_to_provider_row(self):
        import os
        from datetime import datetime, timezone
        import scrapers
        row={"url":SOURCE,"shortCode":"LongDemo001","ownerUsername":"footballiapp","displayUrl":POSTER,
             "videoUrl":"https://example.invalid/video.mp4","caption":"مصاحبه نمونه",
             "timestamp":datetime.now(timezone.utc).isoformat()}
        client=Mock()
        client.actor.return_value.call.return_value={"defaultDatasetId":"fixture"}
        client.dataset.return_value.iterate_items.return_value=[row,dict(row,url="https://www.instagram.com/reel/OtherDemo001/")]
        with patch.dict(os.environ,{"APIFY_TOKEN":"fixture"}),patch("apify_client.ApifyClient.with_custom_http_client",return_value=client):
            items=scrapers.fetch_instagram_reels({},originals_review=True)
        self.assertEqual(cover.verified(items[0]),candidate_cover()["instagram_cover"])
        self.assertEqual(len(items), 1)  # A URL/shortCode mismatch is not an authentic row.

    def test_reconciliation_only_stages_new_feature_marked_short(self):
        from telegram_fixtures import owner_card
        item={"source":"instagram","url":SOURCE,"title":"مصاحبه نمونه","source_metadata":{"ownerUsername":"footballiapp"},
              "mp4_url":"fixture.mp4","is_short":True,**candidate_cover()}
        for marked in (True,False):
            current=dict(item)
            if marked:
                current["pending_publication_measurement"]={"thumbnail":{"source":"instagram_original","outcome":"pending"},
                                                           "format":"short"}
            card=owner_card(current,"a"*64)
            card["status"]="upload_uncertain"
            card["upload_reconciliation"]=uploader.INSTAGRAM_TAG_RECONCILIATION
            state={"pending_queue":[current],"published_metadata":{},"uploaded_urls":[],"seen_mp4s":[],
                   "uploaded_titles":[],"seen_raw_titles":[],"telegram_review":{"items":{"instagram:LongDemo001":card}}}
            uploader.reconcile_telegram_uploads(state,[{"video_id":"new-short","title":"مصاحبه نمونه",
                "public":True,"owner_tag_scan_complete":True,"reconciliation_tags":[uploader.instagram_reconciliation_tag(card)]}])
            self.assertEqual(card["status"],"published")
            self.assertEqual(bool(state.get("instagram_cover_pending")),marked)
