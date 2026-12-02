"""Join private Studio measurements to the bot's published metadata by video ID."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from packaging_pilot import PILOT_VERSION


PACIFIC = ZoneInfo("America/Los_Angeles")
TEHRAN = ZoneInfo("Asia/Tehran")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
STUDIO_COLUMNS = {
    "video_id": ("video_id", "Content", "Video ID"),
    "views": ("views", "Views"),
    "impressions": ("impressions", "Impressions", "Thumbnail impressions"),
    "ctr": ("ctr", "Impressions click-through rate (%)", "Thumbnail click-through rate"),
}
ARMS = ("control", "treatment")


def number(value):
    if value is None or value.strip() in {"", "—", "-"}:
        return None
    result = float(value.strip().replace(",", "").removesuffix("%"))
    if not 0 <= result < float("inf"):
        raise ValueError(f"Invalid numeric measurement {value!r}")
    return result


def read_studio_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        aliases = {key: next((name for name in names if name in fields), None)
                   for key, names in STUDIO_COLUMNS.items()}
        if not aliases["video_id"] or not aliases["views"]:
            raise ValueError("CSV needs video_id and views columns, or their Studio equivalents.")
        values = {}
        for row in reader:
            video_id = (row[aliases["video_id"]] or "").strip()
            if not video_id or video_id == "Total":
                continue
            if not VIDEO_ID.fullmatch(video_id) or video_id in values:
                raise ValueError(f"Invalid or duplicate video ID {video_id!r}")
            values[video_id] = {key: number(row.get(name)) for key, name in aliases.items()
                                if key != "video_id"}
        return values


def publication_dates(record):
    published = datetime.fromisoformat(record["published_at"].replace("Z", "+00:00"))
    if published.tzinfo is None:
        raise ValueError("Publication timestamp has no timezone.")
    return published.astimezone(PACIFIC).date(), published.astimezone(TEHRAN).date()


def fetch_complete_days(records, service, complete_through):
    """Fetch complete days after the partial Pacific publication day."""
    starts = defaultdict(list)
    for video_id, record in records.items():
        published_day, _ = publication_dates(record)
        starts[published_day + timedelta(days=1)].append(video_id)
    results = {3: {}, 7: {}}
    for start, ids in sorted(starts.items()):
        for days, result in results.items():
            end = start + timedelta(days=days - 1)
            if end > complete_through:
                continue
            for offset in range(0, len(ids), 200):
                batch = ids[offset:offset + 200]
                report = service.reports().query(
                    ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
                    filters="video==" + ",".join(batch), dimensions="video", maxResults=len(batch), sort="-views",
                    metrics="views,estimatedMinutesWatched,averageViewPercentage",
                ).execute()
                columns = [column["name"] for column in report["columnHeaders"]]
                for values in report.get("rows", []):
                    row = dict(zip(columns, values))
                    result[row["video"]] = {
                        "views": row["views"], "watch_minutes": row["estimatedMinutesWatched"],
                        "percent_viewed": row["averageViewPercentage"],
                    }
    return results


def summarize(records, first_day, complete_days, start, today):
    """Produce summaries without emitting private per-video metrics."""
    cohorts = {arm: [] for arm in ARMS}
    for video_id, record in records.items():
        _, local_day = publication_dates(record)
        if start <= local_day < start + timedelta(weeks=8):
            cohorts[record["packaging_arm"]].append((video_id, record))

    def metric(rows, source, field):
        values = [source.get(video_id, {}).get(field) for video_id, _ in rows]
        usable = [value for value in values if value is not None]
        return {"n": len(usable), "median": median(usable) if usable else None}

    def comparison(groups):
        output = {}
        for arm, rows in groups.items():
            usable = [first_day[video_id]["views"] for video_id, _ in rows
                      if first_day.get(video_id, {}).get("views") is not None]
            remaining = sorted(usable, reverse=True)[2:]
            output[arm] = {
                "uploads": len(rows),
                "thumbnail_outcomes": dict(Counter(record.get("thumbnail", {}).get("outcome", "unknown")
                                                 for _, record in rows)),
                "packaging_outcomes": dict(Counter(record.get("packaging_outcome") or "legacy"
                                                 for _, record in rows)),
                "first_24h_views": metric(rows, first_day, "views"),
                "first_24h_views_median_excluding_top_two": median(remaining) if remaining else None,
                "first_24h_impressions": metric(rows, first_day, "impressions"),
                "first_24h_ctr": metric(rows, first_day, "ctr"),
                "first_3_complete_days_views": metric(rows, complete_days[3], "views"),
                "first_7_complete_days_watch_minutes": metric(rows, complete_days[7], "watch_minutes"),
                "first_7_complete_days_percent_viewed": metric(rows, complete_days[7], "percent_viewed"),
            }
        return output

    def group_by(key):
        values = sorted({key(record) for rows in cohorts.values() for _, record in rows})
        return {value: comparison({arm: [(vid, record) for vid, record in rows if key(record) == value]
                                   for arm, rows in cohorts.items()}) for value in values}

    totals = comparison(cohorts)
    control, treatment = [totals[arm]["first_24h_views"] for arm in ARMS]
    ready = today >= start + timedelta(weeks=4) and min(control["n"], treatment["n"]) >= 20
    lift = round(treatment["median"] / control["median"] - 1, 6) if ready and control["median"] else None
    return {
        "first_day_gate": (
            "review_seven_day_guardrails" if lift is not None and lift >= 0.15 else
            "keep_control" if today >= start + timedelta(weeks=8) else "collect_more_data"
        ),
        "median_first_24h_views_lift": lift,
        "cohorts": totals,
        "by_category": group_by(lambda record: record.get("category") or "unknown"),
        "by_duration": group_by(duration_band),
    }


def duration_band(record):
    seconds = record.get("duration_seconds")
    if not seconds:
        return "unknown"
    if seconds < 300:
        return "under_5_min"
    return "5_to_10_min" if seconds < 600 else "10_min_or_more"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("uploaded_matches.json"))
    parser.add_argument("--studio-first-day", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--sync-complete-days", action="store_true")
    args = parser.parse_args()
    state = json.loads(args.state.read_text(encoding="utf-8-sig"))
    records = {video_id: record for video_id, record in state.get("published_metadata", {}).items()
               if record.get("packaging_experiment") == PILOT_VERSION and record.get("packaging_arm") in ARMS
               and record.get("format") == "main" and record.get("published_at")}
    first_day = read_studio_csv(args.studio_first_day)
    now = datetime.now(timezone.utc)
    complete_days = {3: {}, 7: {}}
    if args.sync_complete_days:
        from analytics import _date_window, _get_credentials, build
        credentials = _get_credentials()
        youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
        channel = youtube.channels().list(part="id", mine=True).execute()
        if [item["id"] for item in channel.get("items", [])] != ["UCPGCQK4sFYpENqfP_ssCtoQ"]:
            raise ValueError("The OAuth credentials do not select the Footballi channel.")
        service = build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False)
        complete_days = fetch_complete_days(records, service, date.fromisoformat(_date_window(now)[1]))
    report = summarize(records, first_day, complete_days, args.start, now.astimezone(TEHRAN).date())
    report["channel_videos_without_verified_format"] = sum(
        video.get("format") not in {"main", "short"}
        for video in state.get("analytics", {}).get("videos", {}).values()
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
