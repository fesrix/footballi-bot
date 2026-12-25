import copy
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from apify_client.http_clients import ImpitHttpClient

import footballi_uploader as uploader
import originals_policy as originals
import scrapers
import telegram_review as telegram

URL = "https://www.instagram.com/reel/FixtureReel01/"
SECOND = "https://www.instagram.com/reel/FixtureReel02/"
RUN = {"id": "run-fixture", "actId": "actor-fixture", "userId": "user-fixture",
       "startedAt": "2026-12-15T20:00:00Z", "status": "SUCCEEDED", "meta": {"origin": "API"},
       "stats": {}, "options": {"build": "latest", "timeoutSecs": 90, "memoryMbytes": 256, "diskMbytes": 256},
       "buildId": "build-fixture", "defaultKeyValueStoreId": "kv-fixture",
       "defaultDatasetId": "dataset-fixture", "defaultRequestQueueId": "queue-fixture"}


def response(payload, *, status=200, headers=None, text=""):
    result = Mock(status_code=status, headers=headers or {}, text=text)
    result.json.return_value = payload
    return result


def fake_apify(now, *, limited=False):
    rows = [{"url": URL, "shortCode": "FixtureReel01", "ownerUsername": "footballiapp",
             "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
             "videoUrl": "https://example.invalid/synthetic.mp4", "caption": " کپشن اصلی\n #نمونه "}]

    def send(**args):
        url = urlsplit(args["url"])
        assert url.hostname == "api.apify.com", url.hostname
        if args["method"] == "POST":
            assert url.path.endswith("/actors/apify~instagram-reel-scraper/runs"), url.path
            assert args["timeout"] == 100, args["timeout"]
            if limited:
                return response({"error": {"type": "rate-limit-exceeded"}}, status=429,
                                headers={"Retry-After": "9000"})
            return response({"data": RUN}, status=201)
        if url.path.endswith("/actor-runs/run-fixture"):
            return response({"data": RUN})
        if url.path.endswith("/datasets/dataset-fixture/items"):
            assert args["timeout"] == 8, args["timeout"]
            query = parse_qs(url.query)
            offset = query["offset"][0]
            page = rows if offset == "0" else []
            headers = {f"x-apify-pagination-{key}": value for key, value in
                       {"total": "1", "count": str(len(page)), "offset": offset,
                        "limit": query["limit"][0], "desc": "false"}.items()}
            return response(page, headers=headers)
        if url.path.endswith("/logs/run-fixture"):
            assert args["timeout"] == 8, args["timeout"]
            return response(None, text='Final request statistics: {"requestsFinished":1,"requestsFailed":0}')
        raise AssertionError(f"Unexpected mocked path {url.path}")

    return send


class InstagramLinkRetryTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.state = {"pending_queue": [], "originals_waiting": [], "telegram_review": {"items": {}}}
        self.owner = telegram.TelegramReview("fixture", 321)
        self.key = originals.source_key(URL)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"APIFY_TOKEN": "fixture", "FOOTBALLI_ORIGINALS_ONLY": "true",
                                "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}).start()
        self.owner.register_link(self.state, URL, 1)
        self.owner.register_link(self.state, SECOND, 2)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def prepare(self):
        return uploader.prepare_telegram_link_requests(self.owner, self.state, self.directory.name,
                                                       time.monotonic() + 300)

    def test_real_sdk_actor_dataset_log_and_private_intake(self):
        snapshots = []
        with patch.object(ImpitHttpClient, "send_request", side_effect=fake_apify(self.now)) as transport, \
             patch.object(telegram, "checkpoint", side_effect=lambda s, _: snapshots.append(copy.deepcopy(s))):
            prepared = self.prepare()
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]["instagram_raw_caption"], " کپشن اصلی\n #نمونه ")
        self.assertTrue(prepared[0]["instagram_private_review_required"])
        self.assertEqual(transport.call_count, 5)
        at_checkpoint = snapshots[0]["telegram_review"]["link_requests"][self.key]
        self.assertEqual(at_checkpoint["attempts"], 1)
        self.assertIn("retry_at", at_checkpoint)
        self.assertNotIn(self.key, self.state["telegram_review"]["link_requests"])
        self.assertIn(originals.source_key(SECOND), self.state["telegram_review"]["link_requests"])
        originals.repartition_queue(self.state, prepared, approvals={})
        self.assertEqual(self.state["pending_queue"], [])
        self.assertFalse(telegram.approvals_for(self.state))

    def test_direct_reel_gets_private_card_during_youtube_quota_pause(self):
        file = Path(self.directory.name) / "state.json"
        with patch.object(uploader, "STATE_FILE", str(file)):
            state = uploader.load_state()
            self.owner.register_link(state, URL, 1)
            web_url = "https://footballi.net/video/1084887/example"
            self.owner.register_link(state, web_url, 3)
            state["quota_exhausted_date"] = uploader.get_quota_reset_key()
            uploader.save_state(state)
            def fetch(current, **kw):
                if kw.get("refresh_url"):
                    return scrapers.fetch_instagram_reels(current, **kw)
                return []
            def download(item, path, *_args, **kwargs):
                Path(path).write_bytes(b"review fixture")
                return item["mp4_url"]
            def send(record):
                record["message_id"] = 55
                return 1
            with patch.object(uploader.telegram.TelegramReview,"from_env",return_value=self.owner), \
                 patch.object(self.owner,"poll"), patch.object(self.owner,"flush_receipts"), \
                 patch.object(self.owner,"flush_notices"), patch.object(self.owner,"refresh_keyboard"), \
                 patch.object(self.owner,"send_preview_probe"), patch.object(self.owner,"send_card",side_effect=send) as card_sent, \
                 patch.object(ImpitHttpClient,"send_request",side_effect=fake_apify(time.time())) as transport, \
                 patch.object(uploader,"fetch_instagram_reels",side_effect=fetch), \
                 patch.object(uploader,"get_youtube_client",side_effect=AssertionError("quota-blocked API")) as youtube, \
                 patch.object(uploader,"extract_video_page_details",side_effect=AssertionError("website publication request")), \
                 patch.object(uploader,"fetch_live_fixtures",return_value=[]), \
                 patch.object(uploader,"crawl_footballi_videos",return_value=[]), \
                 patch.object(uploader,"download_candidate",side_effect=download), \
                 patch.object(uploader,"get_exact_video_dimensions",return_value=(1080,1920,60)), \
                 patch.object(uploader.media_utils,"inspect_audio_file",return_value=(None,-4)), \
                 patch.object(uploader.originals,"audit_with_ai",return_value="approved"):
                uploader.main()
                saved = uploader.load_state()
            youtube.assert_not_called()
            card_sent.assert_called_once()
            self.assertEqual(transport.call_count,5)
            self.assertEqual(saved["telegram_review"]["items"][self.key]["status"],"waiting")
            self.assertEqual(saved["telegram_review"]["items"][self.key]["message_id"],55)
            self.assertIn(originals.source_key(web_url),saved["telegram_review"]["link_requests"])
            self.assertNotIn(self.key,saved["telegram_review"]["link_requests"])
            self.assertFalse(telegram.approvals_for(saved))

    def test_real_sdk_rate_limit_retains_both_authenticated_links(self):
        with patch.object(ImpitHttpClient, "send_request", side_effect=fake_apify(self.now, limited=True)) as transport, \
             patch.object(telegram, "checkpoint"):
            self.assertEqual(self.prepare(), [])
            self.assertEqual(self.prepare(), [])
        self.assertEqual(transport.call_count, 1)
        links = self.state["telegram_review"]["link_requests"]
        self.assertEqual(links[self.key]["attempts"], 1)
        self.assertNotIn("attempts", links[originals.source_key(SECOND)])
        self.assertGreaterEqual(self.state["instagram_discovery"]["retry_at"], self.now + 9000)
        self.assertFalse(self.state["telegram_review"].get("receipts"))

    def test_legacy_request_retries_and_terminal_expiry_without_provider_call(self):
        links = self.state["telegram_review"]["link_requests"]
        del links[self.key]["received_at"]
        del links[originals.source_key(SECOND)]
        with patch.object(uploader, "fetch_instagram_reels", return_value=[]) as fetch, \
             patch.object(telegram, "checkpoint"):
            self.assertFalse(self.prepare())
            self.assertFalse(self.prepare())
            fetch.assert_called_once()
            self.assertEqual(links[self.key]["attempts"], 1)
            links[self.key]["received_at"] = self.now - uploader.INSTAGRAM_LINK_EXPIRY - 1
            self.assertFalse(self.prepare())
            fetch.assert_called_once()
        self.assertNotIn(self.key, links)
        self.assertIn("مهلت", self.state["telegram_review"]["receipts"]["1"])

    def test_attempt_cap_and_existing_review_do_not_fetch(self):
        links = self.state["telegram_review"]["link_requests"]
        links[self.key]["attempts"] = uploader.INSTAGRAM_LINK_MAX_ATTEMPTS - 1
        self.state["telegram_review"]["items"][originals.source_key(SECOND)] = {"status": "waiting"}
        with patch.object(uploader, "fetch_instagram_reels", return_value=[]) as fetch, \
             patch.object(telegram, "checkpoint"):
            self.assertFalse(self.prepare())
            self.assertFalse(self.prepare())
        fetch.assert_called_once()
        self.assertFalse(links)
        self.assertIn("تلاش", self.state["telegram_review"]["receipts"]["1"])

    def test_regular_discovery_uses_same_real_codec_and_sets_success(self):
        with patch.object(ImpitHttpClient, "send_request", side_effect=fake_apify(self.now)):
            results = scrapers.fetch_instagram_reels(self.state, originals_review=True)
        self.assertEqual(len(results), 1)
        self.assertGreaterEqual(self.state["last_apify_check"], self.now)
