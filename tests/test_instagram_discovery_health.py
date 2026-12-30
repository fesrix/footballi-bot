import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import scrapers

URL = "https://www.instagram.com/reel/FixtureReel01/"
ROW = {"url": URL, "ownerUsername": "footballiapp", "timestamp": "2026-12-15T20:00:00Z",
       "videoUrl": "https://example.invalid/video.mp4", "caption": "کپشن دقیق\n #نمونه "}
RUN = {"id": "fixture", "status": "SUCCEEDED", "defaultDatasetId": "fixture-data"}
NOW = 1797365700


def run_log(finished=2, failed=0, *, block=False):
    error = "Request failed and reached maximum retries. Error: Request got blocked\n" if block else ""
    return error + f'INFO Final request statistics: {{"requestsFinished":{finished},"requestsFailed":{failed}}}'


class InstagramDiscoveryHealthTests(unittest.TestCase):
    def scan(self, state, rows=(), log=None, *, run=None, force=False, exact="", error=None, review=True):
        client = Mock()
        client.actor.return_value.call.return_value = RUN if run is None else run
        client.actor.return_value.call.side_effect = error
        client.log.return_value.get.return_value = log
        client.dataset.return_value.iterate_items.return_value = rows
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.dict("os.environ", {
            "APIFY_TOKEN": "fixture", "APIFY_FORCE_CHECK": str(force)
        }), patch("apify_client.ApifyClient.with_custom_http_client", return_value=client), patch.object(scrapers.time, "time", return_value=NOW):
            result = scrapers.fetch_instagram_reels(state, originals_review=review, refresh_url=exact)
        return result, client, output.getvalue()

    def test_shuffled_full_windows_are_not_evidence_of_freshness(self):
        rows = [dict(ROW, url=URL.replace("01", f"{i:02}"), timestamp=f"2026-12-15T{clock}:00Z")
                for i, clock in enumerate(("18:12", "17:22", "20:08", "17:11", "17:18", "18:01"))]
        state = {"uploaded_urls": [r["url"] for r in rows]}
        for order, repeated in ((range(6), False), ([0, 2, 5, 3, 1, 4], True)):
            items, client, log = self.scan(state, [rows[i] for i in order], run_log(), force=True)
            self.assertFalse(items)
            client.actor.return_value.call.assert_called_once()
            args = client.actor.return_value.call.call_args.kwargs["run_input"]
            self.assertEqual(args, {"username": ["footballiapp"], "resultsLimit": 6,
                                    "onlyPostsNewerThan": "2026-12-13T20:14:00", "skipPinnedPosts": False})
            self.assertIn(f"latest=2026-12-15T20:08Z repeated={repeated} capped=True", log)
            self.assertIn("freshness unconfirmed", log)
        self.scan(state, rows, run_log())[1].actor.assert_not_called()
        before = state["instagram_profile_window"]
        self.scan(state, rows[:1], run_log(1, 1), force=True)
        self.assertEqual(state["instagram_profile_window"], before)
        items, _, _ = self.scan({}, rows, run_log())
        self.assertEqual([r["url"] for r in items], [rows[i]["url"] for i in (2, 0, 5, 1, 4, 3)])

    def test_terminal_failure_overrides_succeeded_and_force_cannot_bypass_block(self):
        state = {"last_apify_check": NOW - 3600}
        items, client, log = self.scan(state, [], run_log(1, 1, block=True), force=True)
        self.assertFalse(items)
        client.log.assert_called_once_with("fixture")
        self.assertIn("source failed", log)
        self.assertEqual(state["last_apify_check"], NOW - 3600)
        self.assertEqual(state["instagram_discovery"]["retry_at"], NOW + 7200)
        for exact in ("", URL):
            _, client, log = self.scan(state, [ROW], run_log(), force=True, exact=exact)
            client.actor.assert_not_called()
            self.assertIn("backoff", log)

    def test_partial_official_rows_preserved_and_errors_and_foreign_rows_filtered(self):
        state = {}
        items, _, log = self.scan(state, [ROW, {"error": "no_items", "requestErrorMessages": ["blocked"]},
                                         {**ROW, "url": URL.replace("01", "02"), "ownerUsername": "other"}],
                                  run_log(1, 1, block=True))
        self.assertEqual([item["instagram_raw_caption"] for item in items], [ROW["caption"]])
        self.assertIn("scan partial", log)
        self.assertNotIn("last_apify_check", state)

    def test_indeterminate_and_definite_empty_are_different(self):
        for rows, log in (([], None), ([], run_log(1, 0)),
                          ([{"error": "no_items"}], run_log()), (["malformed"], run_log())):
            with self.subTest(rows=rows, log=log):
                state = {}
                self.assertIn("indeterminate", self.scan(state, rows, log)[2])
                self.assertNotIn("last_apify_check", state)
        state = {}
        items, _, log = self.scan(state, [ROW], None)
        self.assertEqual(len(items), 1)
        self.assertIn("scan indeterminate", log)
        self.assertNotIn("last_apify_check", state)
        state = {}
        self.assertIn("scan complete", self.scan(state, [], run_log())[2])
        self.assertEqual(state["last_apify_check"], NOW)

    def test_success_is_independent_of_known_rows_or_curator_and_clears_outage(self):
        for state in ({"uploaded_urls": [URL]}, {"instagram_discovery": {
            "failures": 2, "retry_at": NOW - 1, "notice_pending": True}}):
            with self.subTest(state=state):
                with patch.object(scrapers, "ai_judge_videos", return_value=[]):
                    items, _, log = self.scan(state, [ROW], run_log(), review=False)
                self.assertFalse(items)
                self.assertIn("scan complete", log)
                self.assertNotIn("instagram_discovery", state)
                self.assertEqual(state["last_apify_check"], NOW)
                _, client, log = self.scan(state, [ROW], run_log())
                client.actor.assert_not_called()
                self.assertIn("Cooldown active", log)

    def test_read_interruption_preserves_authentic_rows(self):
        def broken_dataset():
            yield ROW
            raise OSError("synthetic dataset read error")
        state = {}
        items, _, log = self.scan(state, broken_dataset(), run_log())
        self.assertEqual(len(items), 1)
        self.assertIn("scan partial", log)
        self.assertNotIn("last_apify_check", state)

    def test_actor_exhaustion_and_retry_after_and_notice_transition(self):
        from apify_client.http_clients import ImpitHttpClient

        class Limited(Exception):
            status_code = 429

        def limited(*, token, http_client):
            client = Mock()

            def call(**kwargs):
                http_client.send_request(method="POST", url="https://api.apify.com/test")
                raise Limited()

            client.actor.return_value.call.side_effect = call
            return client

        state = {}
        with patch("apify_client.ApifyClient.with_custom_http_client", side_effect=limited), \
             patch.object(ImpitHttpClient, "send_request",
                          return_value=Mock(status_code=429, headers={"Retry-After": "90000"})), \
             patch.dict("os.environ", {"APIFY_TOKEN": "fixture"}), \
             patch.object(scrapers.time, "time", return_value=NOW):
            self.assertFalse(scrapers.fetch_instagram_reels(state, originals_review=True))
        self.assertEqual(state["instagram_discovery"]["retry_at"], NOW + 90000)
        self.assertTrue(state["instagram_discovery"]["notice_pending"])
        state["instagram_discovery"].update(retry_at=NOW - 1, notice_pending=False)
        self.scan(state, log=None, run={**RUN, "status": "FAILED"})
        self.assertFalse(state["instagram_discovery"]["notice_pending"])
        self.assertEqual(state["instagram_discovery"]["failures"], 2)
        self.assertNotIn("last_apify_check", state)


    def test_uploader_main_persists_outage_and_alerts_private_owner_once(self):
        client, reviewer = Mock(), Mock(owner=17)
        client.actor.return_value.call.return_value = RUN
        client.dataset.return_value.iterate_items.return_value = []
        client.log.return_value.get.return_value = run_log(1, 1, block=True)

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(uploader, "STATE_FILE", str(Path(directory) / "state.json")), \
             patch.object(uploader, "get_youtube_client", return_value=None), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(uploader, "fetch_live_fixtures", return_value=[]), \
             patch.object(uploader, "crawl_footballi_videos", return_value=[]), \
             patch.object(uploader, "propose_telegram_reviews", return_value=0), \
             patch("apify_client.ApifyClient.with_custom_http_client", return_value=client), \
             patch.dict(os.environ, {"APIFY_TOKEN": "fixture", "APIFY_FORCE_CHECK": "true",
                                    "FOOTBALLI_ORIGINALS_ONLY": "true",
                                    "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}), \
             contextlib.redirect_stdout(io.StringIO()):
            uploader.main()
            uploader.main()
            state = json.loads(Path(uploader.STATE_FILE).read_text(encoding="utf-8"))

        client.actor.return_value.call.assert_called_once()
        reviewer.call.assert_called_once()
        self.assertEqual(reviewer.call.call_args.args, ("sendMessage",))
        self.assertEqual(reviewer.call.call_args.kwargs["chat_id"], 17)
        self.assertEqual(state["last_apify_check"], 0)
        self.assertTrue(state["instagram_discovery"]["provider_block"])
        self.assertFalse(state["instagram_discovery"]["notice_pending"])

    def test_profile_window_does_not_stop_at_old_or_known_rows(self):
        def row(n):
            return dict(ROW, url=f"https://www.instagram.com/reel/FixtureId0{n}/",
                        videoUrl=f"https://example.invalid/v{n}?signature=secret",
                        ownerFullName="private name", caption="private caption")
        state = {"uploaded_urls": [row(2)["url"].replace("/reel/", "/p/")],
                 "originals_waiting": [row(3)], "originals_exclusions": {"instagram:FixtureId04": "excluded_programme"}}
        rows = [dict(row(1), timestamp=NOW-49*3600, isPinned=True), row(2), row(3), row(4), row(5), row(5)]
        items, client, log = self.scan(state, rows, run_log())
        self.assertEqual([i["url"] for i in items], [row(5)["url"]])
        self.assertEqual(client.actor.return_value.call.call_args.kwargs["run_input"]["resultsLimit"], 6)
        for reason in ("older_than_48h", "uploaded", "queued", "archived", "candidate", "duplicate_row"):
            self.assertIn("decision=" + reason, log)
        self.assertIn("FixtureId05", log)
        self.assertNotRegex(log, "signature|secret|private|https://")

    def test_force_scans_once_before_crawl_and_reaches_private_review(self):
        self._run_card("نظر هواداران تیم نمونه درباره بازی امروز")

    def test_ambiguous_scan_sends_one_private_warning_without_ai(self):
        card, calls = self._run_card("جشن سکوها در شهر ما\nخانواده‌ها تا پیش از گل تیم میزبان هم تشویق می‌کردند")
        self.assertIn("مبهم", card["evidence"])
        self.assertEqual(card["status"], "waiting")
        self.assertEqual(calls, 0)

    def _run_card(self, caption):
        client, reviewer, log = Mock(), Mock(), io.StringIO()
        client.actor.return_value.call.return_value = RUN
        client.log.return_value.get.return_value = run_log()
        instant = scrapers._APIFY_TRIAL_START + 4000
        client.dataset.return_value.iterate_items.return_value = [
            dict(ROW, timestamp=instant-60, url="https://www.instagram.com/reel/FixtureId07/",
                 caption=caption)]
        def crawl(state, **kwargs):
            client.actor.return_value.call.assert_called_once()
            self.assertEqual(state["last_apify_check"], instant)
            self.assertEqual(len(state["originals_waiting"]), 1)
            return []
        def download(item, path, *_args, **kwargs):
            Path(path).write_bytes(b"fixture")
            return item["mp4_url"]
        def send(record):
            record["message_id"] = 3
            return True
        reviewer.send_card.side_effect = send
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(uploader, "STATE_FILE", str(Path(directory) / "state.json")), \
             patch.object(uploader, "get_youtube_client", return_value=None), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(uploader, "fetch_live_fixtures", return_value=[]), \
             patch.object(uploader, "crawl_footballi_videos", side_effect=crawl), \
             patch.object(uploader, "download_candidate", side_effect=download), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1080,1920,115)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None,-4)), \
             patch.object(uploader.originals, "audit_with_ai", return_value="ai_unavailable") as audit, \
             patch("apify_client.ApifyClient.with_custom_http_client", return_value=client), \
             patch.object(scrapers.time, "time", return_value=instant), \
             patch.dict(os.environ, {"APIFY_TOKEN": "fixture", "APIFY_FORCE_CHECK": "true",
                                     "FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_CHECKPOINT": "false",
                                     "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}), contextlib.redirect_stdout(log):
            uploader.main()
            state = uploader.load_state()
            self.assertEqual(state["last_run"]["new_instagram_candidates"], 1)
            self.assertFalse(state["pending_queue"])
            os.environ["APIFY_FORCE_CHECK"] = "false"
            uploader.main()
        reviewer.send_card.assert_called_once()
        client.actor.return_value.call.assert_called_once()
        self.assertIn("decision=card_sent", log.getvalue())
        self.assertIn("Cooldown active (4.0h", log.getvalue())
        return reviewer.send_card.call_args.args[0], audit.call_count
