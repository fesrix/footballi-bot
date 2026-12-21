"""Versioned task contracts and bounded counters. No free text or identifiers in memory."""
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from types import MappingProxyType

from classification_prompts import CURATOR_PROMPT, FIXTURES_PROMPT, PLAYLISTS_PROMPT
import editorial_prompts as editorial
from comment_prompt import COMMENT_PROMPT


@dataclass(frozen=True)
class Task:
    name: str
    version: int
    prompt: str
    intents: frozenset[str] = frozenset()
    events: frozenset[str] = frozenset()

    @property
    def key(self):
        return f"{self.name}.v{self.version}"


TASKS = MappingProxyType({
    "metadata": Task("metadata", 1, editorial.METADATA),
    "metadata_pilot": Task("metadata_pilot", 1, editorial.PILOT),
    "grounded-prose": Task("grounded-prose", 9, editorial.PROSE),
    "reel_recovery": Task("reel_recovery", 1, editorial.REEL_RECOVERY),
    "short_title": Task("short_title", 1, editorial.SHORT),
    "reaction_title": Task("reaction_title", 1, editorial.REACTION),
    "title_rescue": Task("title_rescue", 1, editorial.RESCUE),
    "website_title": Task("website_title", 1, editorial.FIXED),
    "exact_caption": Task("exact_caption", 1, editorial.EXACT),
    "originality_screen": Task("originality_screen", 1, editorial.SCREEN),
    "originality_final": Task("originality_final", 1, editorial.FINAL),

    "fixtures": Task("fixtures", 1, FIXTURES_PROMPT),
    "playlists": Task("playlists", 1, PLAYLISTS_PROMPT),
    "curator": Task("curator", 1, CURATOR_PROMPT),
    "comments": Task(
        "comments", 6, COMMENT_PROMPT,
        frozenset("tactics coverage reporting_feedback reporting_fact unverified_detail "
                  "disclosure news result conversation nested".split()),
        frozenset("model_reply model_delete moderation_unconfirmed review_unconfirmed review_political_context "
                  "review_performance_context model_engage model_criticism_keep model_uncertain_keep "
                  "model_banter_keep model_no_reply_needed invalid_or_missing local_recovery "
                  "no_matching_evidence insufficient_reply_quality thread_reply_not_addressable "
                  "repeated_batch_reply ready sent reconciled removed duplicate stale "
                  "draft_equivalent_anchor draft_tone draft_missing_text draft_length draft_new_club draft_mechanism draft_risk "
                  "draft_filler draft_club_only draft_fact draft_echo_or_identity draft_missing_anchor draft_anchor_mismatch "
                  "draft_reporting_scope draft_unexpected_fact write_retry unavailable edited".split()),
    ),
})


class DecisionCounts:
    """One histogram per task revision and UTC day. Counts stages, not unique viewers."""

    def __init__(self, task):
        self.task = task
        self.run = Counter()
        self.pending = Counter()

    def count(self, event, intent=None):
        if event not in self.task.events:
            return
        label = intent if isinstance(intent, str) and intent in self.task.intents else "other"
        key = f"{label}.{event}"
        self.run[key] += 1
        self.pending[key] += 1

    def flush(self, state, today: date):
        if not self.pending:
            return
        memory = state.setdefault("ai_counts", {})
        # One active revision per task. Never replay an old policy's outcomes as new.
        if not isinstance(memory, dict):
            memory = state["ai_counts"] = {}
        bucket = memory.get(self.task.name)
        if not isinstance(bucket, dict) or bucket.get("version") != self.task.version:
            bucket = memory[self.task.name] = {"version": self.task.version, "days": {}}
        days = bucket.get("days")
        keep = {(today - timedelta(days=i)).isoformat() for i in range(14)}
        if not isinstance(days, dict):
            days = {}
        days = bucket["days"] = {k: v for k, v in days.items() if k in keep and isinstance(v, dict)}
        counts = days.setdefault(today.isoformat(), {})
        for key, delta in self.pending.items():
            old = counts.get(key)
            counts[key] = (old if type(old) is int and old >= 0 else 0) + delta
        self.pending.clear()
