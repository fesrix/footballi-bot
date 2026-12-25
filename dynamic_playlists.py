"""Classify public Footballi uploads and maintain evidence-backed playlists."""

import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import requests
from googleapiclient.errors import HttpError

from ai_tasks import TASKS
from config import STATIC_PLAYLIST_IDS, FUTSAL_TITLE, FUTSAL_ID, COACH_PRESS_TITLE, COACH_PRESS_ID
from config import ARVAN_BASE_URL, ARVAN_FALLBACK_MODELS, IRANIAN_DOMESTIC_CLUBS, PLAYLIST_DEFINITIONS
from learning import PACIFIC, timestamp
from scrapers import normalize_persian


CHANNEL_ID = "UCPGCQK4sFYpENqfP_ssCtoQ"
TEHRAN = ZoneInfo("Asia/Tehran")
CLASSIFIER_VERSION = 1
ARCHIVE_REVIEW = Path(__file__).with_name("archive_playlist_review.json")
TOPICS = {
    "highlights": ("خلاصه بازی", "خلاصه بازی‌ها", "SUMMARY"),
    "press": ("نشست خبری", "نشست‌های خبری فوتبال ایران", None),
    "interview": ("مصاحبه", "مصاحبه‌های فوتبال ایران", "INTERVIEW"),
    "tactical": ("تحلیل فنی", "تحلیل فنی و تاکتیک فوتبال ایران", "TACTICAL"),
}
TOPIC_EVIDENCE = {
    "highlights": ("خلاصه", "گل‌های بازی", "گل های بازی", "لحظات حساس"),
    "press": ("نشست خبری", "کنفرانس خبری"),
    "interview": ("مصاحبه", "گفتگو", "گفت‌وگو", "گفت و گو"),
    "tactical": ("تحلیل فنی", "تحلیل تاکتیکی", "آنالیز", "تاکتیک"),
}
ALIASES = {
    "استقلال": ("استقلال تهران", "استقلالی"),
    "پرسپولیس": ("پرسپولیس تهران", "پرسپولیسی ها"),
    "سپاهان": ("سپاهان اصفهان",),
    "تراکتور": ("تیراختور", "تراکتورسازی", "تراکتور تبریز"),
    "فجر سپاسی": ("فجرسپاسی", "فجر شهید سپاسی", "فجر سپاسی شیراز", "فجر"),
    "آلومینیوم اراک": ("آلومینیوم",),
    "ذوب آهن": ("ذوب‌آهن", "ذوب آهن اصفهان"),
    "گل گهر": ("گل‌گهر", "گل گهر سیرجان"),
    "فولاد": ("فولاد خوزستان",),
    "ملوان": ("ملوان بندر انزلی", "ملوان انزلی"),
    "صنعت نفت": ("صنعت نفت آبادان", "نفت آبادان"),
}
CLUB_KEYS = {"استقلال": "ESTEGHLAL", "پرسپولیس": "PERSEPOLIS", "تراکتور": "TRACTOR",
             "سپاهان": "SEPAHAN", "فجر سپاسی": "FAJR_SEPASI"}
BLOCKED_SHORT_ALIASES = ("استقلال ملاثانی", "پرسپولیس قائمشهر", "فولاد نوین")
ID = re.compile(r"[A-Za-z0-9_-]{11}")
TELEMETRY_ID = re.compile(r"[A-Za-z0-9_-]+")


def norm(value):
    value = normalize_persian(value or "")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.casefold().split())


def contains(text, phrase):
    return f" {norm(phrase)} " in f" {text} "


def archive_similar_title(key, title):
    signals = {"abadan": ("صنعت نفت", "نفت آبادان"),
               "memories": ("خاطرات", "چهره های فوتبال")}
    return any(contains(norm(title), phrase) for phrase in signals.get(key, ()))


def exclude_archive_destinations(dynamic, playlists, additions, candidates, save):
    """Keep legacy smart writes on topics outside the archive manifest."""
    path = Path(__file__).with_name("approved_archive_playlists.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    titles = {norm(row["title"]) for row in manifest.values()}
    reserved = {row["id"] for row in manifest.values() if "id" in row}
    titles.update(norm(PLAYLIST_DEFINITIONS[k]["title"]) for k in STATIC_PLAYLIST_IDS)
    titles.update((norm(FUTSAL_TITLE), norm(COACH_PRESS_TITLE)))
    reserved.update(STATIC_PLAYLIST_IDS.values())
    reserved.update((FUTSAL_ID, COACH_PRESS_ID))
    reserved.update(row["id"] for row in playlists if norm(row["snippet"]["title"]) in titles)

    def reserved_title(title):
        return norm(title) in titles or any(archive_similar_title(key, title) for key in manifest)

    for playlist_id in reserved:
        additions.pop(playlist_id, None)
    # Report legacy near-title candidates, but exclude them from creation.
    for row in candidates:
        if reserved_title(row["title"]):
            row.update(required=0, reason="managed_by_archive")
    pending = dynamic.get("pending")
    if pending:
        group = tuple(pending["group"])
        marker_ids = {row["id"] for row in playlists if row["snippet"].get("description") == marker(group)}
        if pending.get("id") in reserved or marker_ids & reserved or reserved_title(definition(group)[0]):
            parked = dynamic.setdefault("archive_reserved_pending", {})
            parked[marker(group)] = dynamic.pop("pending")
            save()


def club_aliases():
    extra = ("فرد البرز", "نیروی زمینی", "چوکا تالش", "شاهین بندر عامری", "فولاد هرمزگان")
    clubs = {club: (club, *ALIASES.get(club, ())) for club in (*IRANIAN_DOMESTIC_CLUBS, *extra)}
    clubs["مس شهربابک"] += ("مس شهر بابک",)
    minor_names = {norm(alias) for club, aliases in ALIASES.items() for alias in aliases if norm(alias) != norm(club)}
    return {club: names for club, names in clubs.items()
            if club in ALIASES or norm(club) not in minor_names and not any(
                norm(club) == norm(canonical) for canonical in ALIASES)}


CLUBS = club_aliases()


def clubs_in_text(text):
    names = [(club, norm(alias)) for club, aliases in CLUBS.items() for alias in aliases]
    matches = set()
    # Match complete, longest aliases first so استقلال خوزستان never also means استقلال.
    remaining = f" {norm(text)} "
    for alias in sorted(map(norm, BLOCKED_SHORT_ALIASES), key=len, reverse=True):
        remaining = remaining.replace(f" {alias} ", " ")
    for club, alias in sorted(names, key=lambda pair: -len(pair[1])):
        if f" {alias} " in remaining:
            matches.add(club)
            remaining = re.sub(rf"(?<!\S){re.escape(alias)}(?!\S)", " ", remaining)
    return matches


def classify_payload(state, items):
    output = []
    for video_id, video in items.items():
        meta = state.get("published_metadata", {}).get(video_id, {})
        title = meta.get("source_title") or video["title"]
        teams = " ".join(meta.get(name) or "" for name in ("home_team", "away_team")) if meta.get("fixture_id") else ""
        output.append({"id": video_id, "title": title, "fixture_teams": teams,
                       "allowed_clubs": sorted(clubs_in_text(f"{title} {teams}"))})
    return output


def load_archive_review():
    if not ARCHIVE_REVIEW.is_file():
        return {}
    return json.loads(ARCHIVE_REVIEW.read_text(encoding="utf-8"))


def reviewed_decision(item, published_title, review):
    if not isinstance(review, dict):
        return None
    title = item["title"]
    fingerprint = hashlib.sha256(f"{title}\n{published_title}".encode()).hexdigest()
    if review.get("title_sha256") != fingerprint:
        return None
    clubs = review.get("clubs")
    evidence = f"{title} {published_title} {item['fixture_teams']}"
    if (not isinstance(clubs, list) or not all(isinstance(club, str) for club in clubs)
            or len(clubs) > 2 or len(set(clubs)) != len(clubs) or not set(clubs) <= clubs_in_text(evidence)):
        return None
    topic = review.get("topic")
    if not isinstance(topic, str) or topic != "other" and (topic not in TOPIC_EVIDENCE
                            or not any(contains(norm(evidence), signal) for signal in TOPIC_EVIDENCE[topic])):
        return None
    return {"clubs": clubs, "topic": topic, "source": "archive_review"}


def request_classification(batch, *, max_calls=None, token_limit=None):
    instruction = TASKS["playlists"].prompt
    payload = json.dumps(batch, ensure_ascii=False)
    if key := os.getenv("GEMINI_API_KEY"):
        if max_calls is not None:
            if max_calls <= 0:
                return None
            max_calls -= 1
        try:
            response = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
                headers={"x-goog-api-key": key},
                json={"systemInstruction": {"parts": [{"text": instruction}]},
                      "contents": [{"parts": [{"text": payload}]}],
                      "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1,
                                           **({"maxOutputTokens": token_limit} if token_limit else {})}},
                timeout=18,
            )
            response.raise_for_status()
            return decode_classification(response.json()["candidates"][0]["content"]["parts"][0]["text"])
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            provider_notice("Gemini", exc)
    if key := os.getenv("ARVAN_API_KEY", "").strip():
        for model in ARVAN_FALLBACK_MODELS:
            if max_calls is not None:
                if max_calls <= 0:
                    return None
                max_calls -= 1
            try:
                response = requests.post(
                    f"{ARVAN_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": model, "temperature": 0.1, "max_completion_tokens": token_limit or 4000,
                          "messages": [{"role": "system", "content": instruction},
                                       {"role": "user", "content": payload}]},
                    allow_redirects=False,
                    timeout=12,
                )
                response.raise_for_status()
                return decode_classification(response.json()["choices"][0]["message"]["content"])
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
                provider_notice(f"Arvan {model}", exc)
    return None


def decode_classification(text):
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    result = json.loads(cleaned)
    if not isinstance(result, dict):
        raise ValueError("Classification response must be an object.")
    return result


def provider_notice(provider, exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        detail = f"HTTP {exc.response.status_code}"
    else:
        detail = type(exc).__name__
    print(f"[DYNAMIC-PLAYLISTS] {provider} unavailable ({detail}); classification will retry if needed.")


def validate_classification(item, decision):
    if not isinstance(decision, dict) or set(decision) != {"clubs", "topic", "evidence"}:
        return None
    clubs, topic, excerpt = decision["clubs"], decision["topic"], decision["evidence"]
    if not isinstance(clubs, list) or not all(isinstance(club, str) for club in clubs):
        return None
    if not isinstance(topic, str) or not isinstance(excerpt, str) or topic not in {*TOPICS, "other"}:
        return None
    if not clubs and topic == "other" and not excerpt:
        return {"clubs": [], "topic": "other"}
    evidence = norm(excerpt)
    if not evidence or not any(contains(norm(item[field]), evidence) for field in ("title", "fixture_teams")):
        return None
    if len(clubs) > (2 if topic == "highlights" else 1) or len(clubs) != len(set(clubs)):
        return None
    if not set(clubs) <= set(item["allowed_clubs"]) & clubs_in_text(evidence):
        return None
    if topic != "other" and not any(contains(norm(item["title"]), signal) for signal in TOPIC_EVIDENCE[topic]):
        return None
    return {"clubs": clubs, "topic": topic}


def scan_page(youtube, uploads, token, videos, generation):
    page = youtube.playlistItems().list(part="snippet,contentDetails", playlistId=uploads,
                                       maxResults=50, pageToken=token).execute()
    ids = [row.get("contentDetails", {}).get("videoId", "") for row in page.get("items", [])]
    ids = list(dict.fromkeys(video_id for video_id in ids if ID.fullmatch(video_id)))
    if ids:
        response = youtube.videos().list(part="snippet,status", id=",".join(ids)).execute()
        verified = {row["id"]: row for row in response.get("items", [])}
        for video_id in ids:
            row = verified.get(video_id, {})
            if row.get("status", {}).get("privacyStatus") != "public":
                videos.pop(video_id, None)
                continue
            snippet = row["snippet"]
            videos.setdefault(video_id, {}).update(title=snippet["title"], published_at=snippet["publishedAt"],
                                                   generation=generation)
    return page.get("nextPageToken")


def format_for(state, video_id):
    sources = (state.get("published_metadata", {}), state.get("analytics", {}).get("videos", {}),
               state.get("dynamic_playlists", {}).get("videos", {}))
    for source in sources:
        if (fmt := source.get(video_id, {}).get("format")) in {"main", "short"}:
            return fmt
    return None


def recover_archive_formats(youtube, state, videos):
    from analytics import _format_from_owned_file

    pending = [video_id for video_id, video in videos.items()
               if not video.get("format_checked") and not format_for(state, video_id)][:50]
    if not pending:
        return
    try:
        rows = youtube.videos().list(
            part="fileDetails,liveStreamingDetails", id=",".join(pending),
            fields="items(id,liveStreamingDetails(actualStartTime),"
                   "fileDetails(durationMs,videoStreams(widthPixels,heightPixels,rotation)))",
        ).execute().get("items", [])
    except HttpError as exc:
        if exc.resp.status not in {400, 403}:
            raise
        rows = []
    for video_id in pending:
        videos[video_id]["format_checked"] = True
    for row in rows:
        video_id = row["id"]
        record = videos[video_id]
        fmt = _format_from_owned_file(row)
        published_day = timestamp(record["published_at"]).astimezone(PACIFIC).date()
        if fmt == "main" or (fmt == "short" and published_day >= date(2025, 12, 9)):
            record["format"] = fmt


def above_median(values, state):
    by_format = defaultdict(dict)
    for video_id, views in values.items():
        fmt = format_for(state, video_id)
        if fmt and isinstance(views, (int, float)):
            by_format[fmt][video_id] = views
    result = set()
    for group in by_format.values():
        if len(group) >= 2:
            midpoint = median(group.values())
            result.update(video_id for video_id, value in group.items() if value > midpoint)
    return result


def watch_evidence(state, videos, today):
    early = {}
    for video_id, record in state.get("analytics", {}).get("videos", {}).items():
        published = timestamp(videos.get(video_id, {}).get("published_at"))
        if published and today - timedelta(days=89) <= published.astimezone(TEHRAN).date() <= today:
            early[video_id] = (record.get("first_three_days") or {}).get("metrics", {}).get("views")
    return above_median(early, state)


def archived_watch_evidence(state, videos, today, now):
    # Store only the IDs passing the comparison, never the private 28-day counts.
    from analytics import _date_window, _get_credentials, _query_video_rows, build

    end = datetime.fromisoformat(_date_window(now)[1]).date()
    service = build("youtubeAnalytics", "v2", credentials=_get_credentials(), cache_discovery=False)
    rows = _query_video_rows(service, (end - timedelta(days=27)).isoformat(), end.isoformat())
    old = {video_id for video_id, video in videos.items()
           if (published := timestamp(video.get("published_at")))
           and published.astimezone(TEHRAN).date() < today - timedelta(days=89)}
    return sorted(above_median({row["video"]: row.get("views") for row in rows if row["video"] in old}, state))


def group_videos(state, videos):
    groups = defaultdict(list)
    for video_id, record in videos.items():
        decision = record.get("classification") or {}
        if not decision:
            continue
        clubs, topic = decision["clubs"], decision["topic"]
        for club in clubs:
            groups[(club, "", "")].append(video_id)
        fmt = format_for(state, video_id)
        if topic in TOPICS and fmt:
            groups[("", topic, fmt)].append(video_id)
            for club in clubs:
                groups[(club, topic, fmt)].append(video_id)
    return groups


def definition(group):
    club, topic, fmt = group
    if not topic:
        return f"باشگاه {club}", CLUB_KEYS.get(club), 5, 2
    label, title, static = TOPICS[topic]
    name = f"{label} | باشگاه {club}" if club else title
    return name + (" | Shorts" if fmt == "short" else ""), static if not club and fmt == "main" else None, 6, 3


def equivalents(group):
    club, topic, _ = group
    title, static, _, _ = definition(group)
    names = {norm(title)}
    if static:
        names.add(norm(PLAYLIST_DEFINITIONS[static]["title"]))
    if club and not topic:
        for alias in CLUBS[club]:
            names.update((norm(alias), norm(f"باشگاه {alias}"), norm(f"باشگاه فوتبال {alias}")))
    return names


def qualification(group, ids, videos, recent_hits, archive_hits, today):
    _, _, minimum, fresh_minimum = definition(group)
    dates = {video_id: timestamp(videos[video_id]["published_at"]) for video_id in ids}
    dates = {video_id: value.astimezone(TEHRAN).date() for video_id, value in dates.items() if value}
    recent = {video_id for video_id, day in dates.items() if today - timedelta(days=89) <= day <= today}
    fresh = sum(dates[video_id] >= today - timedelta(days=27) for video_id in recent)
    early_days = {dates[video_id] for video_id in recent & recent_hits}
    archived = {video_id for video_id, day in dates.items() if day < today - timedelta(days=89)}
    historic_days = {dates[video_id] for video_id in archived & archive_hits}
    if len(recent) >= minimum and fresh >= fresh_minimum and len(early_days) >= 2:
        return minimum, "recent_demand", len(early_days)
    if len(ids) >= 8 and len(historic_days) >= 2:
        return 8, "archive_demand", len(historic_days)
    return 0, "needs_more_evidence", max(len(early_days), len(historic_days))


def playlist_inventory(youtube):
    playlists = []
    token = None
    while True:
        page = youtube.playlists().list(part="snippet,status", mine=True, maxResults=50, pageToken=token).execute()
        playlists.extend(page.get("items", []))
        token = page.get("nextPageToken")
        if not token:
            return playlists


def existing_for(group, playlists):
    names = equivalents(group)
    return [row for row in playlists if norm(row["snippet"]["title"]) in names]


def youtube_error_reason(exc):
    try:
        payload = json.loads(exc.content)
        reasons = payload["error"]["errors"]
    except (TypeError, ValueError, UnicodeError, KeyError):
        return "unknown"
    if isinstance(reasons, list):
        valid = [item["reason"] for item in reasons
                 if isinstance(item, dict) and isinstance(item.get("reason"), str)
                 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", item["reason"])]
        for reason in valid:
            if reason in {"videoNotFound", "playlistNotFound"}:
                return reason
        if valid:
            return valid[0]
    return "unknown"


def execute_playlist_request(request, operation, *, playlist_id=None, video_id=None):
    try:
        return request.execute()
    except HttpError as exc:
        # Never log the full exception, request URI, or API response body.
        print("[DYNAMIC-PLAYLISTS] YouTube request failed:", json.dumps({
            "operation": operation, "status": exc.resp.status, "reason": youtube_error_reason(exc),
            "playlist": playlist_id, "video": video_id,
        }), flush=True)
        raise


def membership(youtube, playlist_id, video_id):
    request = youtube.playlistItems().list(part="id", playlistId=playlist_id, videoId=video_id, maxResults=1)
    return bool(execute_playlist_request(request, "playlistItems.list",
                                         playlist_id=playlist_id, video_id=video_id).get("items"))


def is_public(youtube, video_id, *, playlist_id=None):
    request = youtube.videos().list(part="status", id=video_id)
    results = execute_playlist_request(request, "videos.list", playlist_id=playlist_id,
                                       video_id=video_id).get("items", [])
    return any(row["id"] == video_id and row["status"].get("privacyStatus") == "public" for row in results)


def insert_member(youtube, dynamic, playlist_id, video_id, save):
    daily = dynamic["daily"]
    if daily["attempts"] >= 6 or not is_public(youtube, video_id, playlist_id=playlist_id):
        return
    if membership(youtube, playlist_id, video_id):
        return
    daily["attempts"] += 1
    save()
    request = youtube.playlistItems().insert(
        part="snippet", body={"snippet": {"playlistId": playlist_id,
                                          "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
    )
    execute_playlist_request(request, "playlistItems.insert", playlist_id=playlist_id, video_id=video_id)
    daily["added"] += 1
    pub = timestamp(dynamic["videos"][video_id]["published_at"])
    cohort = "new_added" if pub >= timestamp(dynamic["started_at"]) else "archive_added"
    daily[cohort] += 1
    dynamic["weekly"][cohort] += 1
    save()
    return True


def marker(group):
    return "Footballi automatic playlist: " + json.dumps(group, ensure_ascii=False, separators=(",", ":"))


def ensure_pending(youtube, dynamic, candidate, playlists, today, save):
    """Reserve the weekly creation before sending a non-idempotent request."""
    pending = dynamic.get("pending")
    week = today - timedelta(days=today.weekday())
    if not pending and candidate and dynamic.get("creation_week") != week.isoformat():
        group, minimum = candidate
        pending = dynamic["pending"] = {"group": list(group), "minimum": minimum}
        dynamic["creation_week"] = week.isoformat()
        save()
    if not pending:
        return None
    group = tuple(pending["group"])
    equivalent = existing_for(group, playlists)
    matches = [row for row in playlists if row["id"] == pending.get("id")
               or row["snippet"].get("description") == marker(group)]
    if len(matches) == 1:
        pending["id"] = matches[0]["id"]
        return matches[0]
    if matches or equivalent or pending.get("id") or pending.get("last_attempt") == today.isoformat():
        return None
    pending["last_attempt"] = today.isoformat()
    dynamic["creation_week"] = week.isoformat()
    save()
    title = definition(group)[0]
    playlist = youtube.playlists().insert(part="snippet,status", body={
        "snippet": {"title": title, "description": marker(group)},
        "status": {"privacyStatus": "private"},
    }).execute()
    pending["id"] = playlist["id"]
    save()
    return playlist


def finish_pending(youtube, dynamic, playlist, ids, save, deadline):
    pending = dynamic["pending"]
    group = tuple(pending["group"])
    playlist_id = playlist["id"]
    privacy = playlist["status"]["privacyStatus"]
    if privacy not in {"private", "public"}:
        return
    verified = 0
    for video_id in ids:
        if time.monotonic() >= deadline:
            return
        if not is_public(youtube, video_id):
            continue
        if membership(youtube, playlist_id, video_id):
            verified += 1
        elif privacy == "private" and dynamic["daily"]["attempts"] < 6:
            insert_member(youtube, dynamic, playlist_id, video_id, save)
            verified += int(membership(youtube, playlist_id, video_id))
        if verified >= pending["minimum"]:
            break
    else:
        return
    if privacy == "private":
        title = definition(group)[0]
        youtube.playlists().update(part="snippet,status", body={
            "id": playlist_id, "snippet": {"title": title, "description": f"ویدیوهای فوتبالی | {title}"},
            "status": {"privacyStatus": "public"},
        }).execute()
    dynamic.setdefault("created", {})[playlist_id] = {
        "title": definition(group)[0], "group": pending["group"], "first_public_day": dynamic["daily"]["day"],
    }
    dynamic.pop("pending")
    save()


def refresh_archive(youtube, uploads, dynamic, today, save):
    videos = dynamic.setdefault("videos", {})
    scan = dynamic.setdefault("scan", {"generation": 1})
    last_complete = scan.get("last_complete")
    if "complete" in scan and last_complete and today - datetime.fromisoformat(last_complete).date() >= timedelta(days=7):
        scan.clear()
        scan.update(generation=max((row.get("generation", 0) for row in videos.values()), default=0) + 1,
                    last_complete=last_complete)
    head_next = scan_page(youtube, uploads, None, videos, scan["generation"])
    if not scan.get("complete"):
        cursor = scan.get("cursor")
        if cursor:
            try:
                head_next = scan_page(youtube, uploads, cursor, videos, scan["generation"])
            except HttpError as exc:
                if exc.resp.status != 400 or not re.search("page.?token", str(exc), re.I):
                    raise
                scan.pop("cursor")
                scan["generation"] += 1
                save()
                return
        scan["cursor"] = head_next
        if not head_next:
            scan.update(complete=True, last_complete=today.isoformat())
            for video_id in list(videos):
                if videos[video_id]["generation"] != scan["generation"]:
                    del videos[video_id]
    save()


def classify_videos(state, dynamic, today, save):
    videos = dynamic["videos"]
    inputs = classify_payload(state, videos)
    review = load_archive_review()
    pending = []
    for item in inputs:
        video = videos[item["id"]]
        signature = hashlib.sha256(json.dumps([CLASSIFIER_VERSION, item], ensure_ascii=False).encode()).hexdigest()
        if video.get("signature") != signature:
            video.pop("classification", None)
            video.pop("checked_day", None)
            video.pop("invalid_attempts", None)
            video["signature"] = signature
        if decision := reviewed_decision(item, video["title"], review.get(item["id"])):
            video["classification"] = decision
            video.pop("invalid_attempts", None)
            continue
        if video.get("classification", {}).get("source") == "archive_review":
            video.pop("classification")
        if "classification" not in video and video.get("checked_day") != today:
            pending.append(item)
    daily = dynamic["daily"]
    pending.sort(key=lambda item: (videos[item["id"]]["published_at"], item["id"]))
    start = timestamp(dynamic["started_at"])
    fresh = [item for item in pending if timestamp(videos[item["id"]]["published_at"]) >= start][:6]
    fresh_ids = {item["id"] for item in fresh}
    ordered = fresh + [item for item in pending if item["id"] not in fresh_ids]
    batch = ordered[:min(24, 96 - daily["classified_attempts"])]
    if not batch:
        return "ready"
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("ARVAN_API_KEY")):
        return "missing_ai_credentials"
    daily["classified_attempts"] += len(batch)
    save()
    try:
        result = request_classification(batch)
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
        return "ai_unavailable"
    if not isinstance(result, dict) or not any(item["id"] in result for item in batch):
        return "ai_unavailable"
    n = 0
    for item in batch:
        record = videos[item["id"]]
        record["checked_day"] = today
        decision = validate_classification(item, result.get(item["id"]))
        if decision:
            record["classification"] = decision
            record.pop("invalid_attempts", None)
            n += 1
        else:
            attempts = record.get("invalid_attempts", 0) + 1
            record["invalid_attempts"] = attempts
            if attempts >= 2:
                # Ambiguous items complete inventory review without entering any smart playlist.
                record["classification"] = {"clubs": [], "topic": "other", "ambiguous": True}
                n += 1
    save()
    return "ready" if n == len(batch) else "invalid_classifications"


def existing_targets(group, state, playlists):
    title, static, _, _ = definition(group)
    matches = existing_for(group, playlists)
    if static and (known_id := state.get("playlists", {}).get(static)):
        if other := next((row for row in playlists if row["id"] == known_id), None):
            if all(row["id"] != known_id for row in matches):
                matches.append(other)
    return title, matches


def proposed_changes(state, dynamic, playlists, today, archive):
    groups = group_videos(state, dynamic["videos"])
    recent = watch_evidence(state, dynamic["videos"], today)
    additions, candidates = {}, []
    for group, ids in groups.items():
        title, matches = existing_targets(group, state, playlists)
        if len(matches) == 1 and matches[0]["status"]["privacyStatus"] == "public":
            playlist_id = matches[0]["id"]
            if TELEMETRY_ID.fullmatch(playlist_id):
                row = additions.setdefault(playlist_id, {"title": title, "ids": set()})
                row["ids"].update(ids)
            continue
        minimum, reason, hits = qualification(group, ids, dynamic["videos"], recent, archive, today)
        if matches:
            minimum, reason = 0, "existing_private_or_ambiguous"
        candidates.append({"group": group, "title": title, "videos": len(ids), "required": minimum,
                           "reason": reason, "demand_signals": hits})
    add_static_targets(state, dynamic["videos"], playlists, additions)
    candidates.sort(key=lambda row: (not row["required"], -row["demand_signals"], -row["videos"], row["group"]))
    return groups, additions, candidates


def add_static_targets(state, videos, playlists, additions):
    from footballi_uploader import detect_all_matching_playlists

    reserved = {*CLUB_KEYS.values(), "SUMMARY", "INTERVIEW", "TACTICAL"}
    public = {row["id"]: row for row in playlists if row["status"]["privacyStatus"] == "public"
              and TELEMETRY_ID.fullmatch(row["id"])}
    stored = state.get("playlists", {})
    targets = {}
    for key, definition in PLAYLIST_DEFINITIONS.items():
        if key in reserved and key != "INTERVIEW":
            continue
        matches = [pid for pid, row in public.items()
                   if pid == stored.get(key) or norm(row["snippet"]["title"]) == norm(definition["title"])]
        if len(matches) == 1:
            targets[key] = matches[0]
    for video_id, record in videos.items():
        decision = record.get("classification")
        if decision is None or decision.get("ambiguous"):
            continue
        source = state.get("published_metadata", {}).get(video_id, {}).get("source_title") or record["title"]
        keys = set(detect_all_matching_playlists(source, is_short=format_for(state, video_id) == "short")) - reserved
        if decision["topic"] in {"press", "interview"} and format_for(state, video_id) == "main":
            keys.add("INTERVIEW")
        for key in keys & targets.keys():
            row = additions.setdefault(targets[key], {"title": PLAYLIST_DEFINITIONS[key]["title"], "ids": set()})
            row["ids"].add(video_id)


def apply_additions(youtube, dynamic, additions, save, *, auto, deadline):
    daily = dynamic["daily"]
    known = dynamic.setdefault("known_members", {})
    start = timestamp(dynamic["started_at"])
    work = []
    for playlist_id, row in additions.items():
        for video_id in row["ids"] - set(known.get(playlist_id, {})):
            published = timestamp(dynamic["videos"][video_id]["published_at"])
            work.append((published, playlist_id, video_id))
    # Reserve the first available slot for new uploads, then drain the older backlog.
    work.sort()
    if daily["new_added"] == 0:
        new_index = next((index for index, row in enumerate(work) if row[0] >= start), None)
        if new_index is not None:
            work.insert(0, work.pop(new_index))
    verified_missing = []
    missing_playlists = set()
    missing_videos = set()
    checked = 0
    for _, playlist_id, video_id in work:
        if checked >= 24 or time.monotonic() >= deadline or (auto and daily["attempts"] >= 6):
            break
        if playlist_id in missing_playlists or video_id in missing_videos:
            continue
        checked += 1
        try:
            if membership(youtube, playlist_id, video_id):
                known.setdefault(playlist_id, {})[video_id] = True
                continue
            if auto and insert_member(youtube, dynamic, playlist_id, video_id, save):
                known.setdefault(playlist_id, {})[video_id] = True
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
            reason = youtube_error_reason(exc)
            if reason == "playlistNotFound":
                missing_playlists.add(playlist_id)
            elif reason == "videoNotFound":
                missing_videos.add(video_id)
            else:
                raise
            # Reconsider next run; never mark an unavailable resource as verified.
            continue
        verified_missing.append({"playlist": playlist_id, "video": video_id})
    queued = sum(len(row["ids"] - set(known.get(playlist_id, {}))) for playlist_id, row in additions.items())
    return queued, verified_missing


def run(youtube, state, mode, persist, *, now=None, deadline=None):
    if mode not in {"report", "auto"}:
        return
    now = now or datetime.now(timezone.utc)
    deadline = deadline or time.monotonic() + 85
    today = now.astimezone(TEHRAN).date()
    date_key = today.isoformat()
    dynamic = state.setdefault("dynamic_playlists", {})
    dynamic.setdefault("started_at", now.isoformat())
    daily = dynamic.setdefault("daily", {})
    if daily.get("day") != date_key:
        daily.clear()
        daily.update(day=date_key, attempts=0, added=0, new_added=0, archive_added=0, classified_attempts=0)
    week_key = (today - timedelta(days=today.weekday())).isoformat()
    if dynamic.get("weekly", {}).get("since") != week_key:
        dynamic["weekly"] = {"since": week_key, "new_added": 0, "archive_added": 0}

    def save():
        persist(state)

    auto = mode == "auto"
    summary = dynamic["summary"] = {"mode": mode, "date": date_key, "status": "checking"}
    try:
        channel = youtube.channels().list(part="id,contentDetails", mine=True).execute().get("items", [])
        if len(channel) != 1 or channel[0]["id"] != CHANNEL_ID:
            summary["status"] = "wrong_channel"
            return
        uploads = channel[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        refresh_archive(youtube, uploads, dynamic, today, save)
        status = classify_videos(state, dynamic, date_key, save)
        videos = dynamic["videos"]
        missing = sum("classification" not in row for row in videos.values())
        ambiguous = sorted(video_id for video_id, video in videos.items()
                           if video.get("classification", {}).get("ambiguous"))
        summary.update(scanned=len(videos), unclassified=missing,
                       ambiguous=len(ambiguous), ambiguous_examples=ambiguous[:5],
                       archive_reviewed=sum(video.get("classification", {}).get("source") == "archive_review"
                                            for video in videos.values()),
                       archive_complete=bool(dynamic["scan"].get("last_complete")), status=status)
        if time.monotonic() >= deadline:
            return
        recover_archive_formats(youtube, state, videos)
        summary["unknown_format"] = sum(format_for(state, video_id) is None for video_id in videos)
        playlists = playlist_inventory(youtube)
        archive_evidence = dynamic.setdefault("archive_evidence", {})
        if dynamic["scan"].get("last_complete") and archive_evidence.get("day") != date_key:
            try:
                hits = archived_watch_evidence(state, videos, today, now)
                archive_evidence.update(day=date_key, ids=hits)
            except (HttpError, RuntimeError, ValueError, KeyError, requests.RequestException) as exc:
                summary["archive_analytics"] = f"deferred ({type(exc).__name__})"
        archive_hits = set(archive_evidence.get("ids", [])) if archive_evidence.get("day") == date_key else set()
        groups, additions, candidates = proposed_changes(state, dynamic, playlists, today, archive_hits)
        if auto:
            exclude_archive_destinations(dynamic, playlists, additions, candidates, save)
        summary.update(proposed=[{**{key: value for key, value in row.items() if key != "group"},
                                  "examples": sorted(groups[row["group"]])[:3]}
                                 for row in candidates[:8]],
                       existing_targets=[{"id": playlist_id, "title": row["title"], "related": len(row["ids"])}
                                         for playlist_id, row in sorted(additions.items())[:12]])
        options = [row for row in candidates if row["required"]]
        if auto and status in {"ready", "invalid_classifications"} and time.monotonic() < deadline:
            candidate = (options[0]["group"], options[0]["required"]) if options else None
            # If a human created an equivalent public list before our draft existed, keep that list.
            if (pending := dynamic.get("pending")) and not pending.get("id"):
                equivalents_now = existing_for(tuple(pending["group"]), playlists)
                if len(equivalents_now) == 1 and equivalents_now[0]["status"]["privacyStatus"] == "public":
                    dynamic.pop("pending")
                    save()
            if playlist := ensure_pending(youtube, dynamic, candidate, playlists, today, save):
                group = tuple(dynamic["pending"]["group"])
                ids = sorted(groups.get(group, []), key=lambda vid: videos[vid]["published_at"], reverse=True)
                finish_pending(youtube, dynamic, playlist, ids, save, deadline)
        queued, checked_missing = apply_additions(youtube, dynamic, additions, save, auto=auto, deadline=deadline)
        summary.update(queued=queued, verified_missing=len(checked_missing),
                       missing_examples=checked_missing[:8] if not auto else [])
    except HttpError as exc:
        from footballi_uploader import note_maintenance_quota
        note_maintenance_quota(state, exc)
        summary["status"] = f"deferred (YouTube HTTP {exc.resp.status})"
    finally:
        summary.update(added_today=daily["added"], archive_added_today=daily["archive_added"],
                       new_added_today=daily["new_added"], weekly=dynamic["weekly"].copy())
        save()


def main():
    from footballi_uploader import (get_youtube_client, load_state, save_state,
                                    routine_maintenance_due)

    mode = os.getenv("FOOTBALLI_DYNAMIC_PLAYLISTS", "report").strip().lower()
    if mode not in {"report", "auto"}:
        return
    state = load_state()
    routine = os.getenv("FOOTBALLI_ROUTINE_MAINTENANCE") == "true"
    if not routine_maintenance_due(state, "dynamic_playlists", routine=routine):
        return
    if routine:
        save_state(state)
    run(get_youtube_client(), state, mode, save_state)
    summary = state["dynamic_playlists"]["summary"]
    if routine and summary.get("status") in {"ready", "invalid_classifications"}:
        state["routine_maintenance"]["dynamic_playlists"]["complete"] = True
        save_state(state)
    print("[DYNAMIC-PLAYLISTS]", json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
