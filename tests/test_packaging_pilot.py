import csv
import os
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import ai_seo
import footballi_uploader as uploader
import packaging_pilot as pilot
import packaging_report as report


START = date(2026, 12, 2)
TITLE = "واکنش حسن روشن به استقلال"
HOOK = "حسن روشن درباره بازی استقلال از عملکرد خط دفاع انتقاد کرد"
PILOT_ENV = {"FOOTBALLI_PACKAGING_PILOT": "true", "FOOTBALLI_PACKAGING_START": START.isoformat()}


class PackagingPilotTests(unittest.TestCase):
    def test_assignment_survives_retries_and_expires(self):
        args = dict(is_short=False, priority_class="", route="", today=START)
        with patch.dict(os.environ, PILOT_ENV):
            ids = [f"footballi:{1076500 + n}" for n in range(40)]
            self.assertEqual({pilot.assignment(key, **args) for key in ids}, {"control", "treatment"})
            self.assertEqual(pilot.assignment(ids[0], **args),
                             pilot.assignment(ids[0], **(args | {"today": START + timedelta(days=1)})))
            for override in ({"is_short": True}, {"priority_class": "summary"}, {"route": "manual_link"},
                             {"today": START - timedelta(days=1)}, {"today": START + timedelta(weeks=8)}):
                self.assertIsNone(pilot.assignment(ids[0], **(args | override)))
        with patch.dict(os.environ, {"FOOTBALLI_PACKAGING_PILOT": "false"}):
            self.assertIsNone(pilot.assignment(ids[0], **args))

    def test_copies_verified_hook_and_rejects_unverified_claims(self):
        selected = pilot.build_metadata({"title": HOOK, "description": ""}, TITLE, HOOK, "VIDEO")
        self.assertEqual(selected["title"], HOOK)
        self.assertEqual(selected["packaging_outcome"], "selected")
        for invented in ("حسن روشن جدایی از استقلال را تایید کرد", "حسن روشن گفت «برد قطعی است»",
                         "مهدی تارتار به استقلال پیوست"):
            result = pilot.build_metadata({"title": invented, "description": ""}, TITLE, HOOK, "VIDEO")
            self.assertEqual(result["title"], TITLE)
            self.assertEqual(result["packaging_outcome"], "source_fallback")

    def test_missing_and_conflicting_scores_and_qualified_source(self):
        for title, description in (
            ("خلاصه دیدار استقلال و فولاد", "استقلال و فولاد در لیگ برتر به مصاف هم رفتند"),
            ("خلاصه دیدار استقلال ۲-۱ فولاد", "نتیجه استقلال ۳-۱ فولاد"),
        ):
            result = pilot.build_metadata({"title": "خلاصه بازی استقلال ۴-۰ فولاد", "description": ""},
                                          title, description, "SUMMARY")
            self.assertEqual(result["title"], "خلاصه بازی استقلال فولاد" if "۲" in title
                             else "خلاصه بازی استقلال و فولاد")
            self.assertNotRegex(result["title"], r"\d")
        qualified = "احتمال جدایی بازیکن استقلال به گفته خبرنگار"
        result = pilot.build_metadata({"title": "جدایی بازیکن استقلال قطعی است", "description": ""},
                                      qualified, "جدایی بازیکن استقلال قطعی است", "VIDEO")
        self.assertEqual(result["title"], qualified)
        self.assertNotIn("قطعی", result["description"])

    def test_malformed_provider_data_falls_back_to_source(self):
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text": "{broken"}]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test", "ARVAN_API_KEY": ""}), \
             patch.object(ai_seo.requests, "post", return_value=response):
            result = ai_seo.generate_seo_metadata(TITLE, HOOK, packaging_arm="treatment")
        self.assertEqual((result["title"], result["packaging_outcome"]), (TITLE, "source_fallback"))

    def test_uploader_records_treatment_and_keeps_failed_thumbnail_on_same_video(self):
        now = datetime.combine(START, datetime.min.time(), ZoneInfo("Asia/Tehran"))
        with patch.dict(os.environ, PILOT_ENV):
            source = next(f"footballi:{i}" for i in range(1076500, 1076600)
                          if pilot.assignment(f"footballi:{i}", is_short=False, priority_class="",
                                              route="", today=START) == "treatment")
        url = f"https://footballi.net/video/{source.split(':')[1]}"
        item = {"url": url, "mp4_url": "media.mp4", "title": TITLE, "description": HOOK,
                "learning_factor": 1, "duration_seconds": 200, "source_published_at": now.isoformat()}
        state = {"pending_queue": [item], "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [],
                 "seen_raw_titles": [], "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = (None, {"id": "abcdefghijk"})
        attach = youtube.thumbnails.return_value.set
        attach.return_value.execute.side_effect = RuntimeError("attachment failed")

        def thumbnail(*args, measurement):
            measurement["attempted_source"] = "video_frame"
            return __file__

        with patch.dict(os.environ, PILOT_ENV | {"GEMINI_API_KEY": "", "ARVAN_API_KEY": ""}), \
             patch.object(uploader.originals, "originals_only", return_value=False), \
             patch.object(uploader, "save_state"), patch.object(uploader, "MediaFileUpload"), \
             patch.object(uploader, "add_video_to_playlists"), \
             patch.object(uploader, "call_prepare_thumbnail", side_effect=thumbnail):
            published = uploader.publish_candidate(youtube, state, {"revision": "test"}, "today", item,
                                                   "VIDEO", False, False, "video.mp4", "thumb.jpg",
                                                   now, time.monotonic() + 120)
        self.assertTrue(published)
        insert.assert_called_once()
        self.assertEqual(attach.call_args.kwargs["videoId"], "abcdefghijk")
        attach.return_value.execute.assert_called_once_with(num_retries=1)
        record = state["published_metadata"]["abcdefghijk"]
        self.assertEqual((record["packaging_arm"], record["packaging_outcome"], record["duration_seconds"]),
                         ("treatment", "source_fallback", 200))
        self.assertEqual(record["thumbnail"]["outcome"], "attachment_failed")
        self.assertIn(url, insert.call_args.kwargs["body"]["snippet"]["description"])
        self.assertEqual(state["pending_queue"], [])


class PackagingReportTests(unittest.TestCase):
    def test_studio_missing_metrics_are_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "studio.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as stream:
                csv.writer(stream).writerows([
                    ["Content", "Views", "Impressions", "Impressions click-through rate (%)"],
                    ["Total", "10", "", ""], ["abcdefghijk", "10", "—", "3.5%"],
                ])
            data = report.read_studio_csv(path)
        self.assertEqual(data, {"abcdefghijk": {"views": 10, "impressions": None, "ctr": 3.5}})

    def test_only_complete_pacific_days_are_queried(self):
        records = {"abcdefghijk": {"published_at": "2026-12-03T02:00:00Z"}}
        service = Mock()
        query = service.reports.return_value.query
        query.return_value.execute.return_value = {
            "columnHeaders": [{"name": key} for key in
                              ("video", "views", "estimatedMinutesWatched", "averageViewPercentage")],
            "rows": [["abcdefghijk", 8, 24, 42]],
        }
        data = report.fetch_complete_days(records, service, date(2026, 12, 6))
        self.assertEqual((query.call_args.kwargs["startDate"], query.call_args.kwargs["endDate"]),
                         ("2026-12-03", "2026-12-05"))
        self.assertEqual(data[7], {})
        self.assertEqual(data[3]["abcdefghijk"]["views"], 8)

    def test_gate_requires_mature_samples_and_exact_15_percent_counts(self):
        records, first_day = {}, {}
        for suffix, arm, views in (("a", "control", 100), ("b", "treatment", 115)):
            for n in range(20):
                key = f"{n:010}{suffix}"
                records[key] = {"published_at": "2026-12-03T02:00:00Z", "packaging_arm": arm}
                first_day[key] = {"views": views}
        complete = {3: {}, 7: {}}
        self.assertEqual(report.summarize(records, first_day, complete, START, START)["first_day_gate"],
                         "collect_more_data")
        result = report.summarize(records, first_day, complete, START, START + timedelta(weeks=4))
        self.assertEqual(result["first_day_gate"], "review_seven_day_guardrails")
        self.assertEqual(result["cohorts"]["control"]["first_7_complete_days_watch_minutes"]["n"], 0)
        self.assertEqual(result["cohorts"]["treatment"]["first_24h_views_median_excluding_top_two"], 115)
