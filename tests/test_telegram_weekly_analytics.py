import os
import unittest
from collections import defaultdict
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

import telegram_weekly_analytics as weekly

NOW = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)
VID = "MainVideo01"
DATE = date(2026, 11, 30)
READY = ({(VID, "browse"): [800, 32, 800]}, {DATE, date(2026, 12, 1), date(2026, 12, 2)})
HEADER = f"date,channel_id,video_id,traffic_source_type,traffic_source_detail,{weekly.IMPS},{weekly.CTR}\n"


def video(fmt="main"):
    return {"format": fmt, "title": "Original interview", "published_at": "2026-11-30T16:00:00Z",
            "first_three_days": {"start": "2026-11-30", "end": "2026-12-02",
                                 "metrics": {"views": 500, "estimatedMinutesWatched": 120}}}


class WeeklyTests(unittest.TestCase):
    def test_schedule_waits_until_nine_tehran_on_monday(self):
        before = datetime(2026, 12, 7, 5, tzinfo=timezone.utc)
        self.assertIsNone(weekly.report_period(before))
        self.assertEqual(weekly.report_period(NOW),
                         ("2026-12-07", date(2026, 11, 25), date(2026, 12, 1)))

    def test_home_is_subset_of_browse_and_ctr_is_impression_weighted(self):
        rows = (f"20261130,{weekly.CHANNEL},{VID},3,what-to-watch,100,0.10\n"
                f"20261130,{weekly.CHANNEL},{VID},3,my-subscriptions,300,0.02\n"
                f"20261130,{weekly.CHANNEL},{VID},7,,900,0.30\n"
                f"20261130,other-channel,{VID},3,what-to-watch,900,0.24\n")
        counts = defaultdict(lambda: [0, 0., 0])
        weekly.parse_reach(HEADER + rows, DATE, {VID: DATE}, counts)
        covers = {DATE, date(2026, 12, 1), date(2026, 12, 2)}
        item = (VID, "", DATE, {})
        self.assertEqual(weekly.reach_label(item, "browse", counts, covers), "400 / 4.0%")
        self.assertEqual(weekly.reach_label(item, "home", counts, covers), "100 / 10.0%")
        self.assertEqual(weekly.reach_label(item, "home", counts, {DATE}), "n/a")

    def test_preview_mode_never_sends_or_creates_reporting_job(self):
        telegram, reach = Mock(), Mock()
        with patch.dict(os.environ, {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "true"}):
            self.assertFalse(weekly.run({}, Mock(), now=NOW, telegram=telegram, get_reach=reach))
        telegram.call.assert_not_called()
        reach.assert_not_called()

    def test_only_sends_to_configured_owner_and_does_not_send_twice(self):
        state = {"analytics": {"videos": {VID: video(), "ShortClip01": video("short")}}}
        telegram, save, reach = Mock(owner=42), Mock(), Mock(return_value=READY)
        with patch.dict(os.environ, {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}):
            self.assertTrue(weekly.run(state, save, now=NOW, telegram=telegram, get_reach=reach))
            self.assertFalse(weekly.run(state, save, now=NOW, telegram=telegram, get_reach=reach))
        telegram.call.assert_called_once()
        data = telegram.call.call_args.kwargs
        self.assertEqual(data["chat_id"], 42)
        self.assertIn("500 views", data["text"])
        self.assertIn("2.0h watched", data["text"])
        self.assertIn("Home n/a", data["text"])
        self.assertNotIn("ShortClip01", data["text"])
        self.assertEqual(state["telegram_weekly_analytics"]["status"], "sent")

    def test_ambiguous_delivery_is_not_retried(self):
        telegram = Mock(owner=42)
        telegram.call.return_value = None
        state = {"analytics": {"videos": {VID: video()}}}
        with patch.dict(os.environ, {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}):
            for _ in range(2):
                self.assertFalse(weekly.run(state, Mock(), now=NOW, telegram=telegram,
                                            get_reach=Mock(return_value=READY)))
        telegram.call.assert_called_once()
        self.assertEqual(state["telegram_weekly_analytics"]["status"], "attempted")

    def test_missing_reach_data_defers_and_throttles_reporting_calls(self):
        state = {"analytics": {"videos": {VID: video()}}}
        telegram, reach = Mock(owner=42), Mock(return_value=({}, set()))
        with patch.dict(os.environ, {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"}):
            self.assertFalse(weekly.run(state, Mock(), now=NOW, telegram=telegram, get_reach=reach))
            self.assertFalse(weekly.run(state, Mock(), now=NOW, telegram=telegram, get_reach=reach))
        telegram.call.assert_not_called()
        reach.assert_called_once()
        self.assertNotIn("week", state["telegram_weekly_analytics"])

    def test_rejects_non_google_download_before_authorizing_request(self):
        client = Mock()
        with self.assertRaises(ValueError):
            weekly.report_download(client, "https://not-google.example/v1/media/report")
        client.get.assert_not_called()
