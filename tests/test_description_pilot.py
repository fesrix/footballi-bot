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


VERSION = pilot.DESCRIPTION_PILOT_VERSION
SOURCES = " ".join(f"footballi:{1076600 + n}" for n in range(6))
ROSTER = pilot.trial_roster(SOURCES, VERSION)
POSTER = "https://cdn.oddrun.ir/official-poster.jpg"
TITLE = "واکنش سرمربی فرد البرز به تساوی"
CONTEXT = "این مصاحبه پس از پایان بازی در ورزشگاه انقلاب کرج ضبط شد."
NOW = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
VID = "abcdefghijk"
ENV = {"FOOTBALLI_DESCRIPTION_PILOT": "true", "FOOTBALLI_DESCRIPTION_PILOT_SOURCES": SOURCES,
       "FOOTBALLI_TITLE_PILOT": "", "FOOTBALLI_TITLE_PILOT_SOURCES": "",
       "FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
       "FOOTBALLI_TELEGRAM_CHECKPOINT": "false", "FOOTBALLI_PACKAGING_PILOT": "true",
       "FOOTBALLI_PACKAGING_START": "2026-12-01"}


@patch.dict(os.environ, ENV)
class DescriptionPilotTests(unittest.TestCase):
    def test_assignments_are_balanced_and_exclusive_even_across_separate_runs(self):
        eligible = dict(is_short=False, priority_class="", route="telegram_review", category="VIDEO")
        for key, arm in zip(ROSTER, ["control"] * 3 + ["treatment"] * 3):
            self.assertEqual(pilot.trial_assignment({}, key, **eligible), (VERSION, ROSTER, arm))

        def assignment(state=None, **changes):
            return pilot.trial_assignment(state or {}, ROSTER[0], **(eligible | changes))

        inactive = (None, (), None)
        for changes in (dict(is_short=True), dict(priority_class="match_day"), dict(route="manual_link"),
                        dict(route="trusted_show"), dict(category="SUMMARY")):
            self.assertEqual(assignment(**changes), inactive)
        self.assertEqual(assignment({"title_pilot_sources": [ROSTER[-1]]}), inactive)
        self.assertEqual(assignment({"description_pilot_sources": list(reversed(ROSTER))}), inactive)
        with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT": "true"}):
            self.assertEqual(assignment(), inactive)
        with patch.dict(os.environ, {"FOOTBALLI_TITLE_PILOT_SOURCES": SOURCES}):
            self.assertEqual(assignment(), inactive)
        with patch.dict(os.environ, {"FOOTBALLI_DESCRIPTION_PILOT": "", "FOOTBALLI_TITLE_PILOT": "true",
                                     "FOOTBALLI_TITLE_PILOT_SOURCES": SOURCES,
                                     "FOOTBALLI_DESCRIPTION_PILOT_SOURCES": ""}):
            self.assertEqual(assignment({"description_pilot_sources": list(ROSTER)}), inactive)
        with patch.dict(os.environ, {"FOOTBALLI_DESCRIPTION_PILOT": ""}):
            self.assertEqual(assignment(), inactive)

    def test_context_copies_complete_sentences_preserving_qualification(self):
        attribution = "به گفته پزشک تیم، احتمال دارد مهاجم در تمرین سه‌شنبه حاضر شود."
        qualification = "باشگاه استقلال هنوز زمان قطعی بازگشت او را اعلام نکرده است."
        text = f"{attribution} {qualification}"
        self.assertEqual(pilot.source_description_variant(TITLE, TITLE, text), (text, "source_context"))
        for context, reason in (
            ("", "no_new_context"),
            (TITLE + ".", "no_new_context"),
            (CONTEXT + " " + TITLE + ".", "no_new_context"),
            (CONTEXT.removesuffix(".") + "…", "unsafe_source_context"),
            ('او درباره داوری گفت «تیم ما بهتر بازی کرد».', "unsafe_source_context"),
            (CONTEXT + " خبرهای دیگر پس از نشست منتشر شد. تمرین فردا در تهران است.", "unsafe_source_context"),
        ):
            with self.subTest(context=context):
                self.assertEqual(pilot.source_description_variant(TITLE, TITLE, context), (None, reason))
        for title, context in (
            ("گمانه‌زنی درباره زمان بازگشت مهاجم", "مهاجم سه‌شنبه به تمرین استقلال بازمی‌گردد."),
            ("واکنش به تساوی ۲-۲", "تیم در پایان مسابقه با نتیجه ۳-۳ به رختکن رفت."),
        ):
            self.assertEqual(pilot.source_description_variant(title, title, context), (None, "unsafe_source_context"))

    def publish(self, key, context=CONTEXT, *, hash_matches=True, programme_held=False):
        payload = b"approved media fixture"
        item = {"url": "https://footballi.net/video/" + key.split(":")[1], "title": TITLE,
                "description": context, "mp4_url": "media.mp4", "poster_url": POSTER, "learning_factor": 1}
        digest = hashlib.sha256(payload if hash_matches else b"changed").hexdigest()
        card = owner_card(item, digest)
        state = {"telegram_review": {"items": {key: card}}, "pending_queue": [item],
                 "uploaded_urls": [], "seen_mp4s": [], "uploaded_titles": [], "seen_raw_titles": [],
                 "daily_uploads": {}, "last_run": {"uploads": {}, "learning": {}}}
        youtube, clock = Mock(), Mock()
        clock.monotonic.return_value = 100
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = (None, {"id": VID})
        attach = youtube.thumbnails.return_value.set
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(payload)
            media = Mock(side_effect=lambda path, **_kwargs: Path(path).name)
            programme = "football_bartar" if programme_held else ""
            with patch.object(uploader, "save_state"), patch.object(uploader, "MediaFileUpload", media), \
                 patch.object(uploader, "call_prepare_thumbnail", return_value=str(video)) as thumbnail, \
                 patch.object(uploader, "blocked_candidate_programme", return_value=programme), \
                 patch.object(uploader, "add_video_to_playlists"), patch.object(uploader, "time", clock), \
                 patch.object(uploader, "call_generate_seo", return_value={
                     "title": TITLE, "description": "شرح معمول فوتبالی", "tags": ["فوتبالی"], "title_style": "direct",
                 }):
                ok = uploader.publish_candidate(youtube, state, {"revision": "test"}, "today", item, "VIDEO",
                                                False, False, str(video), "output.jpg", NOW, 200)
        if not ok:
            insert.assert_not_called()
            thumbnail.assert_not_called()
            self.assertNotIn("description_pilot_sources", state)
            return None, state
        self.assertEqual((thumbnail.call_args.args[1], thumbnail.call_args.args[2]), (POSTER, "output.jpg"))
        attach.assert_called_once_with(videoId=VID, media_body=video.name)
        return insert.call_args.kwargs["body"]["snippet"], state

    def test_uploader_holds_title_tags_and_official_poster_fixed(self):
        for arm, key, text in (("control", ROSTER[0], "شرح معمول فوتبالی"),
                               ("treatment", ROSTER[-1], CONTEXT)):
            with self.subTest(arm=arm):
                snippet, state = self.publish(key)
                self.assertEqual(snippet["title"], TITLE)
                self.assertEqual(snippet["tags"], ["فوتبالی"])
                self.assertEqual(snippet["description"].splitlines(), [
                    text, "", "در سایت فوتبالی ببینید: https://footballi.net/video/" + key.split(":")[1],
                    "", "Footballi ID: " + uploader.telegram.approval_button(
                        key, hashlib.sha256(b"approved media fixture").hexdigest(), 1),
                ])
                record = state["published_metadata"][VID]
                self.assertEqual(record["packaging_experiment"], VERSION)
                self.assertEqual(record["packaging_arm"], arm)
                self.assertEqual(record["packaging_outcome"], "applied" if arm == "treatment" else "baseline")
                self.assertEqual(record["title_style"], "direct")
                self.assertEqual(state["description_pilot_sources"], list(ROSTER))

    def test_uploader_keeps_baseline_on_fallback_and_respects_publication_checks(self):
        snippet, state = self.publish(ROSTER[-1], TITLE)
        self.assertTrue(snippet["description"].startswith("شرح معمول فوتبالی\n\n"))
        record = state["published_metadata"][VID]
        self.assertEqual((record["packaging_arm"], record["packaging_outcome"]), ("treatment", "no_new_context"))
        for overrides in ({"hash_matches": False}, {"programme_held": True}):
            self.assertIsNone(self.publish(ROSTER[-1], **overrides)[0])


class DescriptionDigestTests(unittest.TestCase):
    def test_trial_label_keeps_partial_or_unavailable_metrics_missing(self):
        day = date(2026, 12, 3)
        published = {VID: {"format": "main", "published_at": NOW.isoformat(),
                           "packaging_experiment": VERSION, "packaging_arm": "treatment",
                           "packaging_variant": "baseline", "packaging_outcome": "no_new_context"}}
        rows = weekly.cohorts({"published_metadata": published, "analytics": {"videos": {VID: {
            "first_three_days": {"start": "2026-12-03", "end": "2026-12-04",
                                 "metrics": {"views": 99, "estimatedMinutesWatched": 42}},
        }}}}, day, day)
        report = weekly.format_report(rows, day, day, {(VID, "browse"): [800, 32, 800]}, {day}, published)[0]
        self.assertIn("Description trial treatment • baseline (no_new_context)", report)
        self.assertIn("views n/a • Browse n/a • Home n/a", report)
        self.assertIn("watch time n/a", report)
        self.assertNotIn("42 min", report)
