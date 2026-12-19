"""Exercise real review transitions, read-only joins and frozen provider requests."""
import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import ai_outcomes as outcomes
import ai_tasks
import dynamic_playlists
import match_title_review
import scrapers
import telegram_review as tg
from learning import MIN_SAMPLES, PACIFIC

NOW = datetime(2026, 1, 21, 14, tzinfo=timezone.utc)
DAY = NOW.astimezone(PACIFIC).date()


def snapshot(count=1):
    review = {"items": {}}
    state = {"telegram_review": review, "published_metadata": {},
             "analytics": {"period_end": (DAY - timedelta(days=1)).isoformat(), "videos": {}}}
    worker = tg.TelegramReview("fixture", 7)
    for index in range(count):
        source = f"footballi:{1000+index}"
        digest = f"{index+1:064x}"
        button = tg.approval_button(source, digest, 1)
        item = review["items"][source] = dict(status="waiting", preview=False, generation=1,
                                             evidence="private fixture", sha256=digest,
                                             button_id=button, message_id=index+1)
        callback = {"from": {"id": 7}, "message": {"chat": {"id": 7, "type": "private"},
                    "message_id": index + 1}, "data": "a:" + button}
        with patch.object(tg, "preview_only", return_value=False):
            worker.decide(review, callback)
        item["decided_at"] = (NOW - timedelta(days=7)).isoformat()
        video = f"v{index:010d}"
        published = NOW - timedelta(days=6)
        start = published.astimezone(PACIFIC).date()
        tg.mark_published(item, video, is_short=False)
        state["published_metadata"][video] = dict(
            publication_route="telegram_review", source="footballi_web", format="main",
            source_url=f"https://footballi.net/video/{1000+index}", published_at=published.isoformat(),
            packaging_experiment="persian-packaging-v1", packaging_arm="treatment",
            packaging_prompt_version="extractive-v1", packaging_outcome="selected")
        state["analytics"]["videos"][video] = dict(
            video_id=video, source="footballi_web", format="main", published_at=published.isoformat(),
            first_three_days=dict(start=start.isoformat(), end=(start+timedelta(days=2)).isoformat(),
                                  metrics=dict(views=100+index, averageViewPercentage=70,
                                               estimatedMinutesWatched=90, subscribersGained=0)))
    return state


class Outcomes(unittest.TestCase):
    def test_report_entry_after_private_approval_is_repeatable_and_read_only(self):
        state = snapshot(MIN_SAMPLES)
        before = deepcopy(state)
        for _ in range(2):
            output = io.StringIO()
            with patch.object(outcomes, "datetime", Mock(now=Mock(return_value=NOW))), \
                 patch.object(Path, "read_text", return_value=json.dumps(state)), \
                 patch.object(Path, "write_text", side_effect=AssertionError), \
                 patch("requests.post", side_effect=AssertionError), redirect_stdout(output):
                outcomes.main()
            report = outcomes.observations(state, NOW)
            self.assertEqual(json.loads(output.getvalue()), report)
            for secret in ("private fixture", "footballi:1000", "v0000000000", "https://"):
                self.assertNotIn(secret, output.getvalue())
            self.assertEqual(report["editorial.v1"]["approved_and_published"], MIN_SAMPLES)
            self.assertEqual(report["first_three_days"]["published.main"]["medians"]["views"], 102)
        self.assertEqual(state, before)

    def test_no_pooling_between_paths_or_versions(self):
        state = snapshot(MIN_SAMPLES)
        meta = list(state["published_metadata"].values())
        meta[0]["packaging_outcome"] = "source_fallback"
        meta[1]["packaging_prompt_version"] = "untrusted text"
        report = outcomes.observations(state, NOW)["first_three_days"]
        self.assertEqual(report["persian-packaging-v1.extractive-v1.selected.main"],
                         {"status": "insufficient_samples", "n": MIN_SAMPLES-2})
        self.assertEqual(report["persian-packaging-v1.extractive-v1.fallback.main"]["n"], 1)
        self.assertNotIn("untrusted text", str(report))

    def test_expiry_invalid_cards_and_wrong_source_do_not_count(self):
        for change in ({"preview": True}, {"generation": 2}, {"button_id": "bad"},
                       {"decided_at": (NOW-timedelta(days=91)).isoformat()},
                       {"approval": {}}, {"status": "upload_uncertain"}, {"request_message_id": 1},
                       {"sha256": "a"*64}, {"status": "rejected"}):
            state = snapshot()
            state["telegram_review"]["items"]["footballi:1000"].update(change)
            self.assertFalse(outcomes.observations(state, NOW)["editorial.v1"])
        state = snapshot()
        state["published_metadata"]["v0000000000"]["source_url"] = "https://footballi.net/video/999"
        self.assertFalse(outcomes.observations(state, NOW)["editorial.v1"])

    def test_observed_decline_is_not_approval_or_model_feedback(self):
        state = snapshot()
        state["published_metadata"].clear()
        card = next(iter(state["telegram_review"]["items"].values()))
        card.pop("approval")
        card.pop("video_id")
        card["status"] = "rejected"
        self.assertEqual(outcomes.observations(state, NOW)["editorial.v1"], {"recorded_declines": 1})
        card["message_id"] = None
        self.assertEqual(outcomes.observations(state, NOW)["editorial.v1"], {})

    def test_conflicting_upload_or_digest_excludes_both(self):
        for field in ("video_id", "sha256"):
            state = snapshot(2)
            a, b = state["telegram_review"]["items"].values()
            b[field] = a[field]
            self.assertFalse(outcomes.observations(state, NOW)["first_three_days"])

    def test_stale_future_partial_wrong_format_or_nonfinite_never_imputed(self):
        for period in (DAY-timedelta(days=8), DAY+timedelta(days=1)):
            state = snapshot()
            state["analytics"]["period_end"] = period.isoformat()
            self.assertFalse(outcomes.observations(state, NOW)["first_three_days"])
        for value in (None, True, float("inf"), float("nan"), -1, "123"):
            state = snapshot()
            row = next(iter(state["analytics"]["videos"].values()))
            row["first_three_days"]["metrics"]["views"] = value
            self.assertFalse(outcomes.observations(state, NOW)["first_three_days"])
        for change in ({"format": "short"}, {"video_id": "wrong"}, {"first_three_days": {}}):
            state = snapshot()
            next(iter(state["analytics"]["videos"].values())).update(change)
            self.assertFalse(outcomes.observations(state, NOW)["first_three_days"])

    def test_comment_counts_are_not_quality_labels(self):
        bucket = {"version": ai_tasks.TASKS["comments"].version, "days": {NOW.date().isoformat(): {
            "coverage.sent": 1, "secret.sent": 9, "news.secret": 2, "result.ready": True},
            (NOW.date()-timedelta(days=14)).isoformat(): {"coverage.sent": 4}}}
        state = {"comment_manager": {"ai_counts": {"comments": bucket}}}
        report = outcomes.comment_stages(state, NOW)
        self.assertEqual(report["stages"], {"sent": 1})
        self.assertEqual(report["quality"], "not_labelled")
        bucket["version"] = 1
        self.assertEqual(outcomes.comment_stages(state, NOW)["stages"], {})


class PromptParity(unittest.TestCase):
    def test_provider_boundary_matches_pre_migration_sha256(self):
        self.addCleanup(match_title_review.ai_confirms_different_fixture.cache_clear)
        fixtures = (
            ("fixtures", "4d7504fe922312a9d59e8d572c81ade344bad69314db1b9b73b82b86ca314b8c",
             lambda: match_title_review.ai_confirms_different_fixture("استقلال - سپاهان", "پرسپولیس - تراکتور")),
            ("playlists", "ea5e1c9d4893bf4bb4c3a1be1181c039ff46e56024453a78c032ee9e308e1d3e",
             lambda: dynamic_playlists.request_classification([{"title": "نمونه"}])),
            ("curator", "8d5b584cef89f41235963d9347b3b4bc77f6351d65b0b16393015c1bf4a52a45",
             lambda: scrapers.ai_judge_videos([{"title": "مصاحبه نمونه", "url": "fixture"}])),
        )
        for task, digest, invoke in fixtures:
            for primary in (True, False):
                with self.subTest(task=task, primary=primary):
                    match_title_review.ai_confirms_different_fixture.cache_clear()
                    reply = Mock(status_code=200)
                    reply.json.return_value = {"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                                               "choices": [{"message": {"content": "{}"}}]}
                    with patch.dict(os.environ, {"GEMINI_API_KEY" if primary else "ARVAN_API_KEY": "fixture"},
                                    clear=True), patch("requests.post", return_value=reply) as post:
                        invoke()
                    self.assertTrue(post.called)
                    for call in post.call_args_list:
                        body = call.kwargs["json"]
                        prompt = (body["systemInstruction"]["parts"][0]["text"] if primary
                                  else body["messages"][0]["content"])
                        self.assertEqual(prompt, ai_tasks.TASKS[task].prompt)
                        self.assertEqual(hashlib.sha256(prompt.encode()).hexdigest(), digest)
