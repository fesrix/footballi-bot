import hashlib
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
from telegram_fixtures import owner_card
import packaging_pilot as pilot
import telegram_weekly_analytics as weekly


SOURCES = " ".join(f"footballi:{1076500 + n}" for n in range(6))
ENV = {"FOOTBALLI_TITLE_PILOT": "true", "FOOTBALLI_TITLE_PILOT_SOURCES": SOURCES,
       "FOOTBALLI_DESCRIPTION_PILOT": "", "FOOTBALLI_DESCRIPTION_PILOT_SOURCES": "",
       "FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
       "FOOTBALLI_TELEGRAM_CHECKPOINT": "false", "FOOTBALLI_PACKAGING_PILOT": "true",
       "FOOTBALLI_PACKAGING_START": "2026-12-01"}
HEADLINE = "واکنش سرمربی فرد البرز به تساوی ۳-۳ مقابل مس رفسنجان"
PROPOSED = "سرمربی فرد البرز | واکنش به تساوی ۳-۳ مقابل مس رفسنجان"
NOW = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
VIDEO_ID = "abcdefghijk"


@patch.dict(os.environ, ENV)
class TitlePilotTests(unittest.TestCase):
    def test_stable_balanced_roster_and_exclusions(self):
        roster = pilot.trial_roster(SOURCES)
        options = {"is_short": False, "priority_class": "", "route": "telegram_review", "category": "VIDEO"}
        for arm, keys in (("control", roster[:3]), ("treatment", roster[3:])):
            for key in keys:
                self.assertEqual(pilot.trial_assignment({}, key, **options), (pilot.TITLE_PILOT_VERSION, roster, arm))
        with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT_SOURCES": " ".join(reversed(roster))}):
            self.assertEqual(pilot.trial_assignment({}, roster[-1], **options), (pilot.TITLE_PILOT_VERSION, roster, "treatment"))
        for overrides in ({"is_short": True}, {"priority_class": "match_day"},
                          {"route": "manual_link"}, {"route": "trusted_show"}, {"category": "SUMMARY"}):
            self.assertEqual(pilot.trial_assignment({}, roster[-1], **(options | overrides)), (None, (), None))
        self.assertEqual(pilot.trial_assignment({}, "footballi:9999999", **options), (None, (), None))
        changed = " ".join([*roster[1:], "footballi:9999999"])
        with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT_SOURCES": changed}):
            self.assertEqual(pilot.trial_assignment({"title_pilot_sources": list(roster)}, roster[-1],
                                                    **options), (None, (), None))
        for value in (SOURCES + " footballi:9", SOURCES.replace(roster[0], roster[-1]),
                      SOURCES.replace("footballi:", "instagram:", 1)):
            with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT_SOURCES": value}):
                self.assertEqual(pilot.trial_assignment({}, roster[-1], **options), (None, (), None))
        with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT": ""}):
            self.assertEqual(pilot.trial_assignment({}, roster[-1], **options), (None, (), None))

    def test_preview_preserves_questions_attribution_uncertainty_and_scores(self):
        self.assertEqual(pilot.source_title_variant(HEADLINE), (PROPOSED, "person_team_first"))
        question = "آیا استقلال به فینال می‌رسد؟"
        self.assertEqual(pilot.source_title_variant("ببینید: " + question), (question, "event_question_first"))
        quote = "رحمتی: احتمال دارد بازیکن به بازی نرسد"
        self.assertEqual(pilot.source_title_variant(quote), (quote, "person_team_first"))
        qualified = "واکنش سرمربی استقلال به شایعه جدایی بازیکن"
        self.assertEqual(pilot.source_title_variant(qualified), (qualified, "source_headline"))
        modified = "واکنش شدید حسن روشن به خبر جدایی"
        self.assertEqual(pilot.source_title_variant(modified), (modified, "source_headline"))
        self.assertIsNone(pilot.source_title_variant("پخش زنده استقلال"))

    def publish(self, key, *, approved=True, valid_file=True):
        payload = b"local fixture"
        item = {"url": "https://footballi.net/video/" + key.split(":")[1], "title": HEADLINE,
                "description": "گزارش فوتبالی", "mp4_url": "media.mp4", "learning_factor": 1}
        digest = hashlib.sha256(payload if valid_file else b"other").hexdigest()
        card = owner_card(item, digest, approved=approved)
        state = {"telegram_review": {"items": {key: card}}, "pending_queue": [item],
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        youtube, clock = Mock(), Mock()
        clock.monotonic.return_value = 100
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id": VIDEO_ID}
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(payload)
            with patch.object(uploader, "save_state"), patch.object(uploader, "MediaFileUpload"), \
                 patch.object(uploader, "call_generate_seo", return_value={
                     "title": "عنوان معمول فوتبالی", "description": "شرح معمول", "tags": ["فوتبالی"],
                 }) as seo, patch.object(uploader, "time", clock):
                result = uploader.publish_candidate(youtube, state, {"revision": "test"}, "today", item, "VIDEO",
                                                    False, False, str(video), "", NOW, 110)
        return result, state, insert, seo

    def test_normal_publish_path_uses_held_out_metadata_and_records_applied_title(self):
        roster = pilot.trial_roster(SOURCES)
        results = {}
        for arm, key in (("control", roster[0]), ("treatment", roster[-1])):
            ok, state, insert, seo = self.publish(key)
            self.assertTrue(ok)
            seo.assert_called_once()
            record = state["published_metadata"][VIDEO_ID]
            self.assertEqual(record["packaging_experiment"], pilot.TITLE_PILOT_VERSION)
            self.assertEqual(record["packaging_arm"], arm)
            self.assertEqual(record["packaging_outcome"], "applied" if arm == "treatment" else "baseline")
            self.assertEqual(state["title_pilot_sources"], list(roster))
            results[arm] = insert.call_args.kwargs["body"]["snippet"]
        self.assertEqual(results["treatment"]["title"], PROPOSED)
        self.assertEqual(results["control"]["title"], "عنوان معمول فوتبالی")
        self.assertEqual(results["treatment"]["tags"], results["control"]["tags"])
        for arm, key in (("control", roster[0]), ("treatment", roster[-1])):
            source_url = "https://footballi.net/video/" + key.split(":")[1]
            self.assertEqual(results[arm]["description"].splitlines(),
                             ["شرح معمول", "", f"در سایت فوتبالی ببینید: {source_url}", "",
                              "Footballi ID: " + uploader.telegram.approval_button(
                                  key, hashlib.sha256(b"local fixture").hexdigest(), 1)])

    def test_approval_and_exact_file_checks_block_trial_publication(self):
        key = pilot.trial_roster(SOURCES)[-1]
        for options in ({"approved": False}, {"valid_file": False}):
            ok, state, insert, _ = self.publish(key, **options)
            self.assertFalse(ok)
            self.assertNotIn("title_pilot_sources", state)
            insert.assert_not_called()


class TrialDigestTests(unittest.TestCase):
    def test_trial_report_uses_matching_windows_and_leaves_missing_values_blank(self):
        control = "control0001"
        dates = (date(2026, 12, 1), date(2026, 12, 3))
        records = {}
        analytics = {}
        for video_id, arm, day, start, end in (
            (control, "control", dates[0], "2026-12-02", "2026-12-04"),
            (VIDEO_ID, "treatment", dates[1], "2026-12-03", "2026-12-05"),
        ):
            records[video_id] = {
                "format": "main", "published_at": f"{day}T18:00:00Z",
                "packaging_experiment": pilot.TITLE_PILOT_VERSION, "packaging_arm": arm,
                "packaging_variant": "baseline" if arm == "control" else "event_question_first",
                "packaging_outcome": "baseline" if arm == "control" else "applied",
            }
            analytics[video_id] = {"first_three_days": {"start": start, "end": end,
                                                       "metrics": {"estimatedMinutesWatched": 42}}}
        state = {"published_metadata": records, "analytics": {"videos": analytics}}
        rows = weekly.cohorts(state, dates[1], dates[1])
        counts = {(VIDEO_ID, "browse"): [800, 32, 800]}
        covered = {date(2026, 12, n) for n in (3, 4, 5)}
        report = weekly.format_report(rows, dates[1], dates[1], counts, covered, records)[0]
        self.assertIn("Title trial control • baseline (baseline) • 2026-12-01 10:00 Pacific • watch time n/a",
                      report)
        self.assertIn("Title trial treatment • event_question_first (applied) • 2026-12-03 10:00 Pacific • 42 min watched",
                      report)
        self.assertIn("Browse 800 / 4.0% • Home n/a", report)
