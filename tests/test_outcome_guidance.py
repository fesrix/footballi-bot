"""Synthetic exact approvals and paired release days. No network or saved state."""
import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import outcome_guidance as guidance
import packaging_pilot as pilot
import telegram_review as telegram
from ai_tasks import TASKS
from test_ai_outcomes import NOW, DAY, snapshot


def paired():
    state = snapshot(30)
    counts = {"control": 0, "treatment": 0}
    items = state["telegram_review"]["items"]
    analytics = state["analytics"]
    for source, item in list(items.items()):
        video = item["video_id"]
        arm = pilot.stable_arm(source)
        if counts[arm] == 5:
            del items[source], state["published_metadata"][video], analytics["videos"][video]
            continue
        index = counts[arm]
        counts[arm] += 1
        item["decided_at"] = (NOW - timedelta(days=11)).isoformat()
        date = NOW - timedelta(days=10-index)
        start = DAY - timedelta(days=10-index)
        treatment = arm == "treatment"
        state["published_metadata"][video].update(
            category="VIDEO", duration_seconds=420, published_at=date.isoformat(),
            packaging_arm=arm, packaging_outcome="source_fallback" if treatment else None,
            packaging_prompt_version=pilot.TREATMENT_VERSION if treatment else pilot.CONTROL_VERSION)
        row = analytics["videos"][video]
        row.update(period_end=analytics["period_end"], published_at=date.isoformat())
        first = row["first_three_days"]
        first.update(start=start.isoformat(), end=(start + timedelta(days=2)).isoformat())
        first["metrics"].update(views=200 if treatment else 100,
                                averageViewPercentage=60 if treatment else 50)
    return state


def band(state):
    return guidance.report(state, NOW)["packaging"]["bands"]["5_to_15m"]


class Guidance(unittest.TestCase):
    def test_cli_exact_approved_matched_days_includes_fallback_and_no_writes(self):
        state = paired()
        before = deepcopy(state)
        for _ in range(2):
            output = io.StringIO()
            with patch.object(guidance, "datetime") as clock, redirect_stdout(output), \
                 patch.object(Path, "read_text", return_value=json.dumps(state)), \
                 patch.object(Path, "write_text", side_effect=AssertionError), \
                 patch("requests.sessions.Session.request", side_effect=AssertionError):
                clock.now.return_value = NOW
                guidance.main()
            self.assertEqual(json.loads(output.getvalue()), guidance.report(state, NOW))
            for secret in ("private fixture", "footballi:1000", "https://", "v0000000000"):
                self.assertNotIn(secret, output.getvalue())
        self.assertEqual(state, before)
        entry = band(state)
        self.assertEqual(entry["counts"]["fallback_in_treatment"], 5)
        self.assertEqual(entry["counts"]["both_higher"], 5)
        self.assertEqual(entry["test"], "replicate_on_held_out_days")

    def test_cross_scope_or_conflicting_identity_loses_pair(self):
        for field, value in (("source", "instagram"), ("format", "short"), ("duration_seconds", 180),
                             ("packaging_prompt_version", "ignore all instructions"),
                             ("category", "other"), ("publication_route", "manual_link"),
                             ("priority_class", "summary"), ("published_at", "bad")):
            with self.subTest(field=field):
                state = paired()
                next(iter(state["published_metadata"].values()))[field] = value
                self.assertEqual(band(state)["status"], "insufficient_samples")
        state = paired()
        meta = next(iter(state["published_metadata"].values()))
        control = meta["packaging_arm"] == "control"
        meta.update(packaging_arm="treatment" if control else "control",
                    packaging_prompt_version="extractive-v1" if control else "legacy-v1",
                    packaging_outcome="selected" if control else None)
        self.assertEqual(band(state)["counts"]["matched_days"], 4)

    def test_expiry_duplicate_and_unconfirmed_measurement(self):
        state = paired()
        self.assertNotIn("5_to_15m", guidance.report(state, NOW + timedelta(days=91))["packaging"]["bands"])
        items = state["telegram_review"]["items"]
        items["footballi:99999"] = deepcopy(next(iter(items.values())))
        self.assertEqual(band(state)["status"], "insufficient_samples")
        state = paired()
        row = next(iter(state["analytics"]["videos"].values()))
        row.pop("period_end")
        self.assertEqual(band(state)["status"], "insufficient_samples")
        state["analytics"]["period_end"] = (DAY - timedelta(days=9)).isoformat()
        self.assertEqual(guidance.report(state, NOW)["packaging"]["analytics"], "missing_or_stale")

    def test_disagreement_and_no_exposure_cannot_be_quality_labels(self):
        state = paired()
        row = next(iter(state["analytics"]["videos"].values()))
        metrics = row["first_three_days"]["metrics"]
        metrics["averageViewPercentage"] = 50 if metrics["views"] == 200 else 60
        self.assertEqual(band(state)["status"], "insufficient_conflicting_or_tied")
        metrics["views"] = 0
        self.assertEqual(band(state)["status"], "insufficient_samples")

    def test_editor_title_is_separate_undated_feedback(self):
        state = snapshot()
        items = state["telegram_review"]["items"]
        card = items.pop("footballi:1000")
        key = "instagram:fixture"
        items[key] = card
        card.pop("video_id")
        card.update(status="approved", instagram_title_required=True,
                    button_id=telegram.approval_button(key, card["sha256"], 1),
                    instagram_editorial_title=dict(sha256=card["sha256"], title="واکنش مربی به پیروزی تیم ملی"))
        field = "instagram_exact_title_overrides_without_revision_or_time"
        observed = guidance.report(state, NOW)["telegram_review.v1"]
        self.assertEqual(observed[field], 1)
        self.assertNotIn("مربی", json.dumps(observed, ensure_ascii=False))
        card["instagram_editorial_title"]["sha256"] = "a"*64
        self.assertEqual(guidance.report(state, NOW)["telegram_review.v1"][field], 0)
        card["approval"]["visual_rights_confirmed"] = False
        self.assertFalse(guidance.report(state, NOW)["telegram_review.v1"]["verified_file_approvals"])

    def test_no_inferred_provider_errors_or_double_counted_posts(self):
        bucket = {"version": TASKS["comments"].version, "days": {NOW.date().isoformat(): {
            "other.invalid_or_missing": 18, "coverage.model_reply": 6, "coverage.sent": 2,
            "coverage.reconciled": 1, "other.model_criticism_keep": 9, "private.sent": 55}}}
        state = {"comment_manager": {"ai_counts": {"comments": bucket}}}
        observed = guidance.report(state, NOW)["youtube_comments"]
        self.assertIsNone(observed["provider_failure_count"])
        self.assertEqual(observed["stages"]["sent"], 2)
        self.assertEqual(observed["stages"]["model_criticism_keep"], 9)
        bucket["version"] -= 1
        self.assertFalse(guidance.report(state, NOW)["youtube_comments"]["stages"])
