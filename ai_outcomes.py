"""Rebuild bounded, read-only observations from the bot's existing checkpoints."""
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import packaging_pilot as pilot
import telegram_review as telegram
from ai_tasks import TASKS
from learning import METRIC_WEIGHTS, MIN_SAMPLES, PACIFIC, is_fresh, number, timestamp
from originals_policy import source_key

WINDOW = timedelta(days=90)
VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
# Only recorded assignment / outcome pairs. No inference about which model ran.
COHORTS = {
    (pilot.PILOT_VERSION, "control", pilot.CONTROL_VERSION, None): "control",
    (pilot.PILOT_VERSION, "treatment", pilot.TREATMENT_VERSION, "selected"): "selected",
    (pilot.PILOT_VERSION, "treatment", pilot.TREATMENT_VERSION, "source_fallback"): "fallback",
}


def mapping(value):
    return value if isinstance(value, dict) else {}


def comment_stages(state, now):
    task = TASKS["comments"]
    counts = mapping(mapping(state.get("comment_manager")).get("ai_counts"))
    record = mapping(counts.get(task.name))
    totals = Counter()
    if type(record.get("version")) is int and record["version"] == task.version:
        today = now.astimezone(timezone.utc).date()
        for offset in range(14):
            day = (today - timedelta(days=offset)).isoformat()
            for key, count in mapping(mapping(record.get("days")).get(day)).items():
                intent, _, event = key.partition(".")
                if (intent in task.intents or intent == "other") and event in task.events:
                    if type(count) is int and 0 < count <= 100_000:
                        totals[event] += count
    return {"task": task.key, "stages": dict(totals), "quality": "not_labelled"}


def card_valid(source, card):
    digest = card.get("sha256")
    generation = card.get("generation")
    message = card.get("message_id")
    return (re.fullmatch(r"footballi:[0-9]+|instagram:[a-zA-Z0-9_-]+", source)
            and card.get("preview") is False and card.get("request_message_id") is None
            and type(message) is int and message > 0
            and type(generation) is int and generation > 0
            and isinstance(digest, str) and re.fullmatch("[a-fA-F0-9]{64}", digest)
            and card.get("button_id") == telegram.approval_button(source, digest, generation))


def metrics_for(row, video, meta, through):
    published = timestamp(row.get("published_at"))
    first = mapping(row.get("first_three_days"))
    if (row.get("source") != meta["source"] or row.get("video_id") != video
            or row.get("format") != meta["format"] or not published
            or row.get("period_end") not in (None, through.isoformat())):
        return None
    start = published.astimezone(PACIFIC).date()
    end = start + timedelta(days=2)
    if (start != timestamp(meta["published_at"]).astimezone(PACIFIC).date()
            or end > through or first.get("start") != start.isoformat()
            or first.get("end") != end.isoformat()):
        return None
    metrics = mapping(first.get("metrics"))
    values = {}
    for key in METRIC_WEIGHTS:
        raw = metrics.get(key)
        if type(raw) not in (int, float) or not 0 <= raw <= 1e15 or number(raw, None) is None:
            return None
        values[key] = raw
    return values


def observations(state, now, *, guidance=None):
    """Each source, file and upload counts at most once. Never append on rerun."""
    items = mapping(mapping(state.get("telegram_review")).get("items"))
    metadata = mapping(state.get("published_metadata"))
    analytics = mapping(state.get("analytics"))
    videos = mapping(analytics.get("videos"))
    period = analytics.get("period_end")
    through = date.fromisoformat(period) if is_fresh(period, now) else None
    cards = [mapping(item) for item in items.values()]
    files = Counter(c["sha256"].lower() for c in cards if isinstance(c.get("sha256"), str))
    uploads = Counter(c["video_id"] for c in cards if isinstance(c.get("video_id"), str))
    sources = Counter(source_key(m["source_url"]) for m in metadata.values()
                      if isinstance(m, dict) and isinstance(m.get("source_url"), str))
    editorial, excluded = Counter(), Counter()
    cohorts = defaultdict(list)
    for source, item in items.items():
        card = mapping(item)
        decided = timestamp(card.get("decided_at"))
        if not decided or not timedelta(0) <= now - decided <= WINDOW:
            continue
        if not card_valid(source, card):
            excluded["unverified_or_other_route"] += 1
            continue
        if files[card["sha256"].lower()] != 1:
            excluded["file_conflict"] += 1
            continue
        status = card.get("status")
        if status == "rejected" and "approval" not in card and "video_id" not in card and not sources[source]:
            editorial["recorded_declines"] += 1
            continue
        if status not in ("published", "approved"):
            excluded["unresolved_or_conflicting"] += 1
            continue
        # mark_published replaces the decision status. Validate the original
        # attestation on a disposable projection only, never authorize an upload.
        approval = telegram.owner_approval(source, dict(card, status="approved"))
        if not approval or approval["route"] != "telegram_review":
            excluded["unverified_or_other_route"] += 1
            continue
        video = card.get("video_id")
        if status == "approved" and not video and not sources[source]:
            if guidance is not None:
                guidance.approved(source, card)
            editorial["approved_only"] += 1
            continue
        if status != "published" or not isinstance(video, str) or not VIDEO.fullmatch(video) or uploads[video] != 1:
            excluded["unresolved_or_conflicting"] += 1
            continue
        meta = mapping(metadata.get(video))
        published = timestamp(meta.get("published_at"))
        fmt = meta.get("format")
        expected_source = "instagram" if source.startswith("instagram:") else "footballi_web"
        if (meta.get("source") != expected_source or not published or not decided <= published <= now or fmt not in ("short", "main")
                or meta.get("publication_route") != "telegram_review" or sources[source] != 1
                or not isinstance(meta.get("source_url"), str) or source_key(meta["source_url"]) != source):
            excluded["publication_mismatch"] += 1
            continue
        if guidance is not None:
            guidance.approved(source, card)
        editorial["approved_and_published"] += 1
        values = metrics_for(mapping(videos.get(video)), video, meta, through) if through else None
        if values is None:
            excluded["missing_stale_or_incomplete_metrics"] += 1
            continue
        cohorts["published." + fmt].append(values)
        fields = tuple(meta.get(k) for k in ("packaging_experiment", "packaging_arm",
                                             "packaging_prompt_version", "packaging_outcome"))
        if all(v is None or isinstance(v, str) for v in fields) and fields in COHORTS:
            if guidance is not None:
                guidance.observe(source, meta, videos[video], values, through)
            cohorts[f"{pilot.PILOT_VERSION}.{fields[2]}.{COHORTS[fields]}.{fmt}"].append(values)

    summary = {}
    for key, rows in cohorts.items():
        entry = summary[key] = {"n": len(rows), "status": "insufficient_samples"}
        if len(rows) >= MIN_SAMPLES:
            entry.update(status="descriptive_only", medians={
                k: round(median(row[k] for row in rows), 2) for k in METRIC_WEIGHTS})
    return {"comments": comment_stages(state, now), "editorial.v1": dict(editorial),
            "analytics": "fresh" if through else "missing_or_stale",
            "excluded_by_stage": dict(excluded), "first_three_days": summary}


def main():
    state = json.loads(Path("uploaded_matches.json").read_text(encoding="utf-8"))
    print(json.dumps(observations(state, datetime.now(timezone.utc)), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
