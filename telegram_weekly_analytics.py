"""Private weekly long-video digest using the existing Footballi Telegram bot."""
import csv
import io
import math
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from requests import RequestException

from analytics import AnalyticsUnavailable, _get_credentials
from footballi_uploader import load_state, save_state
from learning import PACIFIC, TEHRAN, timestamp
from packaging_pilot import DESCRIPTION_PILOT_VERSION, TITLE_PILOT_VERSION
from telegram_review import TelegramReview, preview_only

REPORT_TYPE = "channel_reach_combined_a1"
BROWSE = "3"
HOME_FEED = "what-to-watch"  # YouTube's published traffic_source_detail label.
IMPS = "video_thumbnail_impressions"
CTR = "video_thumbnail_impressions_ctr"
CHANNEL = "UCPGCQK4sFYpENqfP_ssCtoQ"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
DOWNLOAD_HOSTS = {"youtubereporting.googleapis.com", "www.googleapis.com"}
WEEK = timedelta(days=7)
DAY = timedelta(days=1)


def report_period(now):
    today = now.astimezone(TEHRAN)
    monday = today.date() - timedelta(days=today.weekday())
    if today.weekday() == 0 and today.hour < 9:
        return None
    # Wednesday through Tuesday publication dates; by Monday the latest video
    # has completed its first three reporting days, plus the API's data lag.
    end = monday - timedelta(days=6)
    return monday.isoformat(), end - timedelta(days=6), end


def cohorts(state, start, end):
    selected = []
    meta = state.get("published_metadata", {})
    previous_start = start - WEEK
    for vid, row in state.get("analytics", {}).get("videos", {}).items():
        stored = meta.get(vid, {})
        fmt = row.get("format")
        if not VIDEO_ID.fullmatch(vid) or (fmt if fmt in {"main", "short"} else stored.get("format")) != "main":
            continue
        published = timestamp(row.get("published_at") or stored.get("published_at"))
        if not published:
            continue
        day = published.astimezone(PACIFIC).date()
        if previous_start <= day <= end:
            first = row.get("first_three_days") or {}
            metrics = first.get("metrics") or {}
            if first.get("start") != day.isoformat() or first.get("end") != (day + 2 * DAY).isoformat():
                metrics = {}
            title = " ".join((stored.get("title") or row.get("title") or vid).split())
            selected.append((vid, title, day, metrics))
    selected.sort(key=lambda row: (row[2], row[0]))
    return selected


def resources(method, key, **params):
    for _ in range(10):
        result = method(**params).execute()
        yield from result.get(key, [])
        token = result.get("nextPageToken")
        if not token:
            return
        params["pageToken"] = token
    raise RuntimeError("Too many reporting pages")


def report_download(session, url):
    target = urlsplit(url)
    if (target.scheme != "https" or target.netloc not in DOWNLOAD_HOSTS or
            not target.path.startswith("/v1/media/")):
        raise ValueError("Unexpected YouTube Reporting download URL")
    response = session.get(url, timeout=(3, 5), allow_redirects=False)
    response.raise_for_status()
    if not response.ok or response.is_redirect:
        raise ValueError("YouTube Reporting download did not return CSV")
    return response.content.decode("utf-8-sig")


def parse_reach(text, day, video_days, counts):
    rows = csv.DictReader(io.StringIO(text))
    required = {"date", "channel_id", "video_id", "traffic_source_type", "traffic_source_detail", IMPS, CTR}
    if not required.issubset(rows.fieldnames or ()):
        raise ValueError("Reach report has unexpected columns")
    for row in rows:
        vid = row["video_id"]
        if (row["channel_id"] != CHANNEL or vid not in video_days or
                row["date"] not in (day.isoformat(), day.strftime("%Y%m%d")) or
                not video_days[vid] <= day <= video_days[vid] + 2 * DAY or
                row["traffic_source_type"] != BROWSE):
            continue
        try:
            impressions = int(row[IMPS])
        except (ValueError, TypeError):
            continue
        if impressions < 0:
            continue
        try:
            rate = float(row[CTR])
        except (ValueError, TypeError):
            rate = math.nan
        keys = ("browse", "home") if row["traffic_source_detail"] == HOME_FEED else ("browse",)
        for key in keys:
            bucket = counts[(vid, key)]
            bucket[0] += impressions
            if math.isfinite(rate) and 0 <= rate <= 1:
                bucket[1] += impressions * rate
                bucket[2] += impressions


def read_reach(rows):
    if not rows:
        return {}, set()
    video_days = {row[0]: row[2] for row in rows}
    needed = {day + offset * DAY for day in video_days.values() for offset in range(3)}
    credentials = _get_credentials()
    service = build("youtubereporting", "v1", credentials=credentials, cache_discovery=False)
    jobs_api = service.jobs()
    jobs = [job for job in resources(jobs_api.list, "jobs", pageSize=50)
            if job.get("reportTypeId") == REPORT_TYPE]
    if not jobs:
        jobs_api.create(body={"name": "Footballi weekly reach", "reportTypeId": REPORT_TYPE}).execute()
        print("[WEEKLY] YouTube reach report requested; waiting for the first CSV.")
        return {}, set()
    job = max(jobs, key=lambda x: (x.get("createTime", ""), x["id"]))
    lower = datetime.combine(min(needed), datetime.min.time(), PACIFIC).isoformat()
    reports = resources(jobs_api.reports().list, "reports", jobId=job["id"],
                        startTimeAtOrAfter=lower, pageSize=50)
    by_day = {}
    for report in reports:
        start = timestamp(report.get("startTime"))
        if not start or not report.get("downloadUrl"):
            continue
        day = start.astimezone(PACIFIC).date()
        if day in needed and (day not in by_day or
                              report.get("createTime", "") > by_day[day].get("createTime", "")):
            by_day[day] = report
    counts, covered = defaultdict(lambda: [0, 0., 0]), set()
    with AuthorizedSession(credentials) as session:
        for day, report in sorted(by_day.items()):
            parse_reach(report_download(session, report["downloadUrl"]), day, video_days, counts)
            covered.add(day)
    return dict(counts), covered


def reach_label(row, key, counts, covered):
    vid, _title, day, _metrics = row
    if not all(day + offset * DAY in covered for offset in range(3)):
        return "n/a"
    bucket = counts.get((vid, key))
    if not bucket:
        return "n/a"
    impressions, hits, with_rate = bucket
    rate = (f"{hits / with_rate:.1%}" if with_rate and with_rate == impressions else "n/a")
    return f"{impressions:,} / {rate}"


def format_report(rows, start, end, counts, covered, published=None):
    published = published or {}
    current = [r for r in rows if r[2] >= start]
    previous = [r for r in rows if r[2] < start]
    lines = [f"Footballi weekly • long videos • {start} to {end} (Pacific)",
             "First 3 reporting days per upload; Shorts excluded.",
             "Reach = impressions / CTR. Home = YouTube's “What to watch” detail."]
    for name, group in (("Latest", current), ("Previous", previous)):
        known = [r[3]["views"] for r in group if isinstance(r[3].get("views"), (int, float))]
        watched = [r[3]["estimatedMinutesWatched"] for r in group
                   if isinstance(r[3].get("estimatedMinutesWatched"), (int, float))]
        watch_label = f"{sum(watched) / 60:,.1f}h watched" if watched else "watch time n/a"
        views_label = f"{sum(known):,} launch views" if known else "launch views n/a"
        lines.append(f"{name}: {len(group)} tracked uploads; {views_label}; "
                     f"{watch_label} ({len(known)}/{len(group)} views measured).")
    if not covered:
        lines.append("YouTube Reach data is not available yet. Missing values are not zero.")
    if not current:
        lines.append("No confirmed long videos in the latest cohort.")
    trial_labels = {TITLE_PILOT_VERSION: "Title trial", DESCRIPTION_PILOT_VERSION: "Description trial"}
    for row in reversed(rows):
        vid, title, day, metrics = row
        record = published.get(vid, {})
        trial = trial_labels.get(record.get("packaging_experiment"))
        if day < start and not trial:
            continue
        views = metrics.get("views")
        label = f"{views:,} views" if isinstance(views, (int, float)) else "views n/a"
        detail = ""
        if trial:
            watched = metrics.get("estimatedMinutesWatched")
            watch_time = f"{watched:,} min watched" if isinstance(watched, (int, float)) else "watch time n/a"
            stamp = timestamp(record.get("published_at"))
            local_time = stamp.astimezone(PACIFIC).strftime("%H:%M") if stamp else "n/a"
            detail = (f"\n{trial} {record['packaging_arm']} • {record['packaging_variant']} "
                      f"({record['packaging_outcome']}) • {day} {local_time} Pacific • {watch_time}")
        lines.append(f"{title[:55]} [{vid}]\n{label} • Browse {reach_label(row, 'browse', counts, covered)}"
                     f" • Home {reach_label(row, 'home', counts, covered)}{detail}")
    pages, page = [], ""
    for line in lines:
        if len((page + "\n" + line).encode("utf-16-le")) // 2 > 3500:
            pages.append(page)
            page = f"Footballi weekly • {start} to {end} • continued"
        page += ("\n" if page else "") + line
    return pages + [page]


def run(state, persist, *, now=None, telegram=None, get_reach=read_reach):
    if preview_only():
        return False
    now = now or datetime.now(timezone.utc)
    slot = report_period(now)
    if not slot:
        return False
    week, start, end = slot
    saved = state.setdefault("telegram_weekly_analytics", {})
    if saved.get("week") == week:
        return False
    telegram = telegram or TelegramReview.from_env()
    if not telegram:
        return False
    rows = cohorts(state, start, end)
    current = [row for row in rows if row[2] >= start]
    last_check = timestamp(saved.get("last_reach_check"))
    if not current or last_check and now - last_check < timedelta(hours=6):
        return False
    saved["last_reach_check"] = now.isoformat()
    persist(state)
    try:
        counts, covered = get_reach(rows)
    except (AnalyticsUnavailable, GoogleAuthError, HttpError, RequestException, RuntimeError, ValueError, UnicodeError) as exc:
        # Never log OAuth error bodies, token values, or signed download URLs.
        status = getattr(getattr(exc, "resp", None), "status", None)
        print(f"[WEEKLY] YouTube Reach unavailable ({type(exc).__name__}, status={status}).")
        counts, covered = {}, set()
    if not any(not reach_label(row, "browse", counts, covered).endswith("n/a") for row in current):
        print("[WEEKLY] Waiting for measured first-three-day impressions and CTR.")
        return False
    pages = format_report(rows, start, end, counts, covered, state.get("published_metadata"))
    saved.update(week=week, status="attempted", delivered_parts=0)
    persist(state)
    for page in pages:
        if telegram.call("sendMessage", chat_id=telegram.owner, text=page,
                         link_preview_options={"is_disabled": True}) is None:
            # Delivery may have happened even if the request timed out. Do not retry blindly.
            print("[WEEKLY] Telegram delivery not confirmed; will not retry this digest automatically.")
            return False
        saved["delivered_parts"] += 1
        persist(state)
    saved["status"] = "sent"
    persist(state)
    return True


def main():
    if os.getenv("FOOTBALLI_TELEGRAM_WEEKLY_REPORT", "").lower() == "true":
        run(load_state(), save_state)


if __name__ == "__main__":
    main()
