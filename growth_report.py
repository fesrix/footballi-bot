# -*- coding: utf-8 -*-
"""Render a compact growth report from the file-based channel state."""

import json
import os
from collections import defaultdict
from pathlib import Path

from run_log import comment_lines, stage_status, video_lines


STATE_FILE = Path("uploaded_matches.json")
REPORT_FILE = Path("growth_report.md")


STAGES = {
    "analytics": "Sync YouTube Analytics",
    "video": "Process video queue",
    "comments": "Review YouTube comments",
    "playlists": "Review smart playlists",
    "large": "Process one approved large-video retry",
}


def build_report(state: dict, outcomes=None) -> str:
    analytics = state.get("analytics", {})
    videos = analytics.get("videos", {})
    by_category = defaultdict(lambda: {"videos": 0, "views": 0, "watch_minutes": 0, "subs": 0})
    for record in videos.values():
        category = record.get("category") or "UNKNOWN"
        metrics = record.get("metrics", {})
        row = by_category[category]
        row["videos"] += 1
        row["views"] += int(metrics.get("views", 0) or 0)
        row["watch_minutes"] += float(metrics.get("estimatedMinutesWatched", 0) or 0)
        row["subs"] += int(metrics.get("subscribersGained", 0) or 0)

    current = outcomes is not None
    outcomes = outcomes or {}
    show_video = not current or outcomes.get("video") == "success"
    show_comments = not current or outcomes.get("comments") == "success"
    run = state.get("last_run", {}) if show_video else {}
    comments = state.get("comment_manager", {}).get("last_run", {}) if show_comments else {}
    overview = ["## This run at a glance" if current else "## Last saved run at a glance", ""]
    if current:
        overview.extend(f"- **{label}:** {stage_status(outcomes.get(key), label)}"
                        for key, label in STAGES.items())
    if run:
        overview.extend(["", "### Videos", *(f"- {line}" for line in video_lines(run))])
    if comments:
        overview.extend(["", "### Comments", *(f"- {line}" for line in comment_lines(comments))])
    lines = [
        "# Footballi Growth Report",
        "",
        f"- Analytics window: {analytics.get('period_start', 'unknown')} → {analytics.get('period_end', 'unknown')}",
        f"- Tracked videos: {analytics.get('video_count', 0)}",
        f"- Queue size: {len(state.get('pending_queue', []))}",
        f"- Uploads today: {state.get('daily_uploads', {}).get('count', 0)}",
        "",
        *overview,
        "",
        "## Performance by category",
        "",
        "| Category | Videos | Views | Watch minutes | Subscribers gained |",
        "|---|---:|---:|---:|---:|",
    ]
    for category, row in sorted(by_category.items(), key=lambda x: -x[1]["views"]):
        lines.append(
            f"| {category} | {row['videos']} | {row['views']} | "
            f"{row['watch_minutes']:.1f} | {row['subs']} |"
        )
    daily = run.get("daily_uploads", {})
    if daily:
        lines.extend(["", "## Uploads today",
                      f"- Regular long videos: {daily.get('main', 0)}; Shorts: {daily.get('short', 0)}; "
                      f"priority uploads: {sum(daily.get(key, 0) for key in ('priority_summaries', 'priority_editorial', 'priority_match_day'))}."])
    if video_ids := run.get("end_screen_video_ids"):
        lines.extend([
            "",
            "## End screens to set in YouTube Studio",
            "",
            "In the last 20 seconds, add a Video set to **Best for viewer** and a **Subscribe** element, then save.",
            "",
        ])
        lines.extend(f"- [Open {video_id} in Studio](https://studio.youtube.com/video/{video_id}/editor)"
                     for video_id in video_ids)
    live_scores = run.get("live_scores", {})
    if live_scores:
        lines.extend([
            "",
            "## Live match priority",
            f"- Fixture source: {live_scores.get('status', 'unknown')} | Iranian fixtures: {live_scores.get('fixtures', 0)}",
            f"- Match-day candidates: {live_scores.get('match_day_candidates', 0)} | Priority approved: {live_scores.get('priority_approved', 0)}",
        ])
    policy = state.get("learning", {})
    decisions = run.get("learning", {})
    if policy:
        lines.extend(["", "## Publishing decisions from Analytics",
                      f"- Data through: {policy.get('data_through') or 'unavailable'} | Revision: {policy.get('revision')}",
                      f"- Updated profiles: {', '.join(policy.get('changes', [])) or 'none'}",
                      f"- Candidates with an Analytics adjustment: {decisions.get('queue_adjusted', 0)}"])
        for fmt, profile in policy.get("formats", {}).items():
            preferred = ", ".join(f"{m // 60:02d}:{m % 60:02d}"
                                  for m in profile.get("preferred_minutes", {}).values())
            lines.append(f"- {fmt}: {profile['samples']} mature samples, preferred Tehran times: {preferred or 'default'}")
        if decisions.get("published_tehran"):
            lines.append(f"- Published at {decisions['published_tehran']} Tehran | Title style: "
                         f"{decisions.get('title_style') or 'default'} | Queue factor: {decisions.get('selected_factor')}")
        if decisions.get("timing_deferred"):
            lines.append(f"- Timing preference deferred a {decisions['timing_deferred']} candidate.")
    smart = state.get("dynamic_playlists", {}) if not current or outcomes.get("playlists") == "success" else {}
    if summary := smart.get("summary"):
        lines.extend(["", "## Smart playlists",
                      f"- Mode: {summary['mode']} | Status: {summary['status']} | Tehran date: {summary['date']}",
                      f"- Public uploads indexed: {summary.get('scanned', 'unknown')} | "
                      f"Awaiting classification: {summary.get('unclassified', 'unknown')} | "
                      f"Reviewed against archive decisions: {summary.get('archive_reviewed', 0)} | "
                      f"Ambiguous: {summary.get('ambiguous', 0)} | "
                      f"Unverified format: {summary.get('unknown_format', 'unknown')} | "
                      f"Full inventory reviewed: {'yes' if summary.get('archive_complete') else 'pending'}",
                      f"- Memberships still to check or add: {summary.get('queued', 'unknown')}",
                      f"- Additions today: {summary['added_today']} "
                      f"({summary['archive_added_today']} archive, {summary['new_added_today']} new)"])
        if weekly := summary.get("weekly"):
            lines.append(f"- Additions this week: {weekly['archive_added']} archive, {weekly['new_added']} new")
        if summary.get("archive_analytics"):
            lines.append(f"- Archive demand check: {summary['archive_analytics']}")
        if ambiguous := summary.get("ambiguous_examples"):
            lines.append("- Examples held for ambiguous classification · " + ", ".join(
                f"[Video](https://www.youtube.com/watch?v={video_id})" for video_id in ambiguous))
        for item in summary.get("existing_targets", []):
            lines.append(f"- [Existing list](https://www.youtube.com/playlist?list={item['id']}) "
                         f"{item['title']} · {item['related']} related videos")
        for item in summary.get("proposed", []):
            if item.get("required"):
                decision = f"eligible ({item['reason']})"
            else:
                decision = item["reason"]
            lines.append(f"- {item['title']} · {item['videos']} related, {item['demand_signals']} "
                         f"publication dates with demand · {decision} · " +
                         ", ".join(f"[Video](https://www.youtube.com/watch?v={vid})"
                                   for vid in item.get("examples", [])))
        for item in summary.get("missing_examples", []):
            lines.append(f"- [Video](https://www.youtube.com/watch?v={item['video']}) → "
                         f"[Existing playlist](https://www.youtube.com/playlist?list={item['playlist']})")
        for playlist_id, item in list(smart.get("created", {}).items())[-8:]:
            lines.append(f"- [New public playlist](https://www.youtube.com/playlist?list={playlist_id}) "
                         f"{item['title']} · {item['first_public_day']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    outcomes = {key: os.getenv(f"REPORT_{key.upper()}_OUTCOME", "") for key in STAGES}
    REPORT_FILE.write_text(build_report(state, outcomes if any(outcomes.values()) else None), encoding="utf-8")
    print(f"[REPORT] Wrote {REPORT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
