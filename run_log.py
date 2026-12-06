"""Plain English progress lines shared by the console and the run report."""

COMMENT_REASONS = {
    "ai_unavailable": "The AI did not return usable decisions. Affected comments stay queued for retry.",
    "time": "This run reached its time limit. The next run can continue from the saved queue.",
    "daily_write_budget": "The bot reached its daily action budget. Pending actions stay queued.",
    "daily_read_budget": "The bot reached its daily reading budget. It will resume after the budget resets.",
    "daily_moderation_budget": "The bot reached its daily moderation budget. Pending moderation stays queued.",
    "youtube_daily_quota": "YouTube reported that its daily API quota was exhausted.",
    "queue_capacity": "The review queue is full. Discovery pauses until there is room.",
    "reply_limit": "The bot reached its reply limit for this run. Remaining replies stay queued.",
    "reply pagination changed": "YouTube changed the reply list while it was being read. The bot will rescan it.",
}

VIDEO_REASONS = {
    "editorial_approval_missing": "Waiting for editorial approval.",
    "quality_or_format_rejected": "The file did not pass the video quality or format checks.",
    "excluded_content": "Not eligible under the channel's content rules.",
    "telegram_rejected": "Declined during Telegram review.",
    "duplicate": "Already published or matched a previously published video.",
    "awaiting_file_and_ai": "Waiting for file and editorial checks.",
    "download_failed": "The source download did not finish. The video stayed queued for retry.",
    "large_download_failed": "The large-file download did not finish. The video stayed queued for retry.",
    "review_download_failed": "The file could not be downloaded for review. The video stayed queued.",
}


def reason_text(reason, known, fallback):
    if reason in known:
        return known[reason]
    # Show understandable labels for internal reason codes, never arbitrary content.
    if isinstance(reason, str) and reason.isascii() and reason.isidentifier() and len(reason) <= 64:
        return reason.replace("_", " ").capitalize() + "."
    return fallback


def comment_lines(stats):
    reviewed = stats.get("reviewed", 0)
    return [
        f"Found {stats.get('discovered', 0)} new comments; reviewed {reviewed}.",
        f"Sent {stats.get('replied', 0)} replies, removed {stats.get('deleted', 0)} comments, "
        f"and kept {stats.get('reviewed_no_reply', 0)} without a reply.",
        f"{stats.get('remaining', 0)} still in the queue; {stats.get('ai_retries', 0)} queued for AI retry "
        f"in this run; {stats.get('errors', 0)} processing errors.",
        *(reason_text(r, COMMENT_REASONS, "Some comment work was deferred.")
          for r in stats.get("deferred", [])),
    ]


def video_lines(run):
    uploaded = sum(run.get("uploads", {}).get(k, 0) for k in (
        "main", "short", "priority_summaries", "priority_editorial", "priority_match_day"))
    lines = [
        f"Found {run.get('new_web_candidates', 0)} new website candidates and "
        f"{run.get('new_instagram_candidates', 0)} new Instagram candidates.",
        f"Published {uploaded} videos.",
    ]
    if "queue_size" in run:
        lines.append(f"{run['queue_size']} videos in the publishing queue at the end of the regular pass.")
    if "telegram_proposals" in run:
        p = run["telegram_proposals"]
        lines.append(f"Sent {p.get('sent', 0)} Telegram review cards.")
        for reason, count in sorted(p.get("waiting_by_reason", {}).items()):
            lines.append(f"Telegram review, {count} videos: "
                         f"{reason_text(reason, VIDEO_REASONS, 'Check the Telegram review step for details.')}")
    for key, label in (("rejected_by_reason", "Not selected"), ("media_retries", "Retry")):
        for reason, count in sorted(run.get(key, {}).items()):
            lines.append(f"{label}, {count} events: "
                         f"{reason_text(reason, VIDEO_REASONS, 'See the video step log for details.')}")
    return lines


def stage_status(outcome, label):
    return {
        "success": "Finished. Details are below or in the step log.",
        "failure": f"Failed. Open the {label} step log for the error.",
        "skipped": "Not run in this execution.",
        "cancelled": "Stopped before it could finish.",
    }.get(outcome, "No outcome reported.")
