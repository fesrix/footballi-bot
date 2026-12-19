"""Offline review suggestions only. No publisher or policy reads this report."""
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import ai_outcomes as outcomes
import packaging_pilot as pilot
import telegram_review as telegram
from learning import MIN_SAMPLES, PACIFIC, timestamp


class Evidence:
    def __init__(self, now):
        self.today = now.astimezone(PACIFIC).date()
        self.approvals = Counter()
        self.undated_titles = 0
        self.cells = defaultdict(lambda: defaultdict(list))
        self.excluded = Counter()

    def approved(self, source, card):
        platform = source.split(":")[0]
        self.approvals[platform] += 1
        # A title override has no independent timestamp or saved prompt revision.
        # Do not backdate it to the approval or use any text in suggestions.
        if platform == "instagram" and telegram.approved_instagram_editorial_title(
                source, dict(card, status="approved")):
            self.undated_titles += 1

    def observe(self, source, meta, row, values, through):
        # Called only after the exact-file approval, publication, first-three-day
        # and known experiment/version/outcome checks in ai_outcomes.
        if (meta["source"] != "footballi_web" or meta["format"] != "main"
                or meta.get("category") != "VIDEO" or meta.get("priority_class")):
            self.excluded["other_scope"] += 1
            return
        start = timestamp(meta["published_at"]).astimezone(PACIFIC).date()
        seconds = meta.get("duration_seconds")
        if (through >= self.today or row.get("period_end") != through.isoformat()
                or (self.today - start).days < 3):
            self.excluded["unconfirmed_closed_period"] += 1
            return
        if type(seconds) not in (int, float) or not 0 < seconds <= 86400:
            self.excluded["unknown_duration"] += 1
            return
        if pilot.stable_arm(source) != meta["packaging_arm"]:
            self.excluded["assignment_conflict"] += 1
            return
        if not values["views"]:
            self.excluded["no_retention_denominator"] += 1
            return
        band = "under_5m" if seconds < 300 else "5_to_15m" if seconds < 900 else "15m_plus"
        self.cells[band, start][meta["packaging_arm"]].append(
            (values["views"], values["averageViewPercentage"], meta.get("packaging_outcome")))

    def comparisons(self):
        # One vote per matched Pacific release day within a duration band.
        # Keep fallbacks in treatment. Never cherry-pick successful generations.
        groups = defaultdict(Counter)
        for (band, _), arms in self.cells.items():
            counts = groups[band]
            if not (arms.get("control") and arms.get("treatment")):
                counts["unmatched_videos"] += sum(map(len, arms.values()))
                continue
            counts["matched_days"] += 1
            for arm, rows in arms.items():
                counts[arm] += len(rows)
            counts["fallback_in_treatment"] += sum(
                r[2] == "source_fallback" for r in arms["treatment"])
            delta = [median(r[i] for r in arms["treatment"]) -
                     median(r[i] for r in arms["control"]) for i in (0, 1)]
            direction = ("both_higher" if min(delta) > 0 else
                         "both_lower" if max(delta) < 0 else "mixed_or_tied")
            counts[direction] += 1

        result = {}
        for band, counts in groups.items():
            days = counts["matched_days"]
            entry = result[band] = {"counts": dict(counts), "status": "insufficient_samples"}
            if days < MIN_SAMPLES:
                continue
            if counts["both_higher"] == days or counts["both_lower"] == days:
                entry.update(status="human_review_only", test="replicate_on_held_out_days")
            else:
                entry["status"] = "insufficient_conflicting_or_tied"
        return result


def report(state, now):
    evidence = Evidence(now)
    observed = outcomes.observations(state, now, guidance=evidence)
    comments = observed["comments"]
    stages = comments["stages"]
    return {
        "report": "offline_review.v1", "as_of_utc": now.astimezone(timezone.utc).date().isoformat(),
        "window_days": 90, "excluded_by_stage": observed["excluded_by_stage"],
        "telegram_review.v1": {
            "verified_file_approvals": dict(evidence.approvals),
            "recorded_declines": observed["editorial.v1"].get("recorded_declines", 0),
            "instagram_exact_title_overrides_without_revision_or_time": evidence.undated_titles,
            "status": "insufficient_versioned_editorial_quality_labels",
        },
        "packaging": {
            "scope": "telegram_review.footballi_web.main.VIDEO",
            "experiment": pilot.PILOT_VERSION, "control": pilot.CONTROL_VERSION,
            "treatment": pilot.TREATMENT_VERSION, "analytics": observed["analytics"],
            "excluded_after_join": dict(evidence.excluded),
            "minimum_matched_days_per_band": MIN_SAMPLES,
            "measure": "First three Pacific days, treatment minus control median views and average view percentage",
            "bands": evidence.comparisons() or {"status": "insufficient_matched_data"},
            "replicate_on_held_out_days": (
                "Check both directions on at least five new matched days in the same band. "
                "Review topic and traffic differences before any proposal. "
                "No causal, model quality or editorial correctness inference."),
        },
        "youtube_comments": {
            "task": comments["task"], "utc_days": 14, "stages": stages,
            "provider_failure_count": None, "status": "insufficient_linked_quality_labels",
            "limits": ("Missing decisions include retries, not confirmed provider failures. "
                       "Model actions are proposals. Sent includes reconciled replies. "
                       "Absent counters are unknown."),
        },
    }


def main():
    state = json.loads(Path("uploaded_matches.json").read_text(encoding="utf-8"))
    print(json.dumps(report(state, datetime.now(timezone.utc)), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
