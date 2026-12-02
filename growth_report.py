# -*- coding: utf-8 -*-
"""Render a compact growth report from the file-based channel state."""

import json
from collections import defaultdict
from pathlib import Path


STATE_FILE = Path("uploaded_matches.json")
REPORT_FILE = Path("growth_report.md")


def build_report(state: dict) -> str:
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

    lines = [
        "# Footballi Growth Report",
        "",
        f"- Analytics window: {analytics.get('period_start', 'unknown')} → {analytics.get('period_end', 'unknown')}",
        f"- Tracked videos: {analytics.get('video_count', 0)}",
        f"- Queue size: {len(state.get('pending_queue', []))}",
        f"- Uploads today: {state.get('daily_uploads', {}).get('count', 0)}",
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
    lines.extend([
        "",
        "## Last run",
        "",
        f"- New web candidates: {state.get('last_run', {}).get('new_web_candidates', 0)}",
        f"- New Instagram candidates: {state.get('last_run', {}).get('new_instagram_candidates', 0)}",
        f"- Rejections: {state.get('last_run', {}).get('rejected_by_reason', {})}",
    ])
    run = state.get("last_run", {})
    for label, key in (("Published this run", "uploads"), ("Published today by format", "daily_uploads")):
        counts = run.get(key)
        if counts:
            lines.append(f"- {label}: {counts.get('main', 0)} main, {counts.get('short', 0)} Shorts, "
                          f"{counts.get('priority_summaries', 0)} priority highlights")
    if run.get("media_retries"):
        lines.append(f"- Retained media failures: {run['media_retries']}")
    if "telegram_proposals" in run:
        proposals = run["telegram_proposals"]
        routes = run.get("publication_routes", {})
        lines.extend(["", "## Publication routes",
                      f"- Telegram cards sent: {proposals['sent']}",
                      f"- Waiting by reason: {proposals['waiting_by_reason']}",
                      f"- Trusted programme uploads: {routes.get('trusted_show', 0)}",
                      f"- Telegram-approved uploads: {routes.get('telegram_review', 0)}",
                      f"- Direct-link uploads: {routes.get('manual_link', 0)}"])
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
    comments = state.get("comment_manager", {}).get("last_run", {})
    if comments:
        rechecked = comments.get("rechecked", 0)
        reviewed = comments.get("reviewed", 0)
        lines.extend(["", "## Comment review",
                      f"- Discovered: {comments['discovered']} | New or edited comments reviewed: {reviewed - rechecked} | Rechecked: {rechecked}",
                      f"- Kept without reply: {comments['reviewed_no_reply']} | Replied: {comments['replied']} | Removed: {comments['deleted']}",
                      f"- In queue: {comments['remaining']} | Recheck items queued: {comments.get('recheck_remaining', 0)} | Replies queued: {comments.get('replies_remaining', 0)} | Threads awaiting a reply scan: {comments['reply_threads_remaining']}",
                      f"- Errors: {comments['errors']} | Retried: {comments.get('retries', 0)} | Deferred: {', '.join(comments.get('deferred', [])) or 'none'}",
                      f"- Archive pages processed: {comments['archive_pages']} | Read quota: {comments['read_units']} | Write quota: {comments['write_units']}"])
    policy = state.get("learning", {})
    decisions = state.get("last_run", {}).get("learning", {})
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
    smart = state.get("dynamic_playlists", {})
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
    REPORT_FILE.write_text(build_report(state), encoding="utf-8")
    print(f"[REPORT] Wrote {REPORT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
