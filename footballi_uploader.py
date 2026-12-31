# -*- coding: utf-8 -*-
import os
import re
import json
import time
import inspect
import hashlib
from collections import defaultdict
import subprocess
import sys
import tempfile
import math
from zoneinfo import ZoneInfo
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

from google.oauth2.credentials import Credentials
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

from config import (
    ROUTINE_DAILY_LIMITS,
    ROUTINE_QUEUE_WEIGHTS,
    ROUTINE_SPACING_MINUTES,
    PRIORITY_SUMMARY_MAX_AGE_HOURS,
    PRIORITY_EDITORIAL_MAX_AGE_HOURS,
    MATCH_DAY_PRIORITY_BEFORE_HOURS,
    MATCH_DAY_PRIORITY_AFTER_HOURS,
    PRIORITY_EDITORIAL_CATEGORIES,
    MATCH_FAN_KEYWORDS,
    MATCH_PREVIEW_KEYWORDS,
    MATCH_INTERVIEW_KEYWORDS,
    IRANIAN_DOMESTIC_CLUBS,
    FOOTBALL_BARTAR_KEYWORDS,
    SHABHAYE_FOOTBALLI_KEYWORDS,
    MAIN_UPLOAD_WINDOWS,
    SHORT_UPLOAD_WINDOWS,
    STATE_FILE,
    SUMMARY_KEYWORDS,
    VIDEOCAST_KEYWORDS,
    POSHTE_KHAT_KEYWORDS,
    PLAYLIST_DEFINITIONS, STATIC_PLAYLIST_IDS,
)
from scrapers import (
    crawl_footballi_videos,
    fetch_instagram_reels,
    normalize_persian,
    is_foreign_or_blacklisted,
    is_strictly_domestic_short,
    is_video_too_old,
    extract_numeric_id,
    extract_video_page_details,
    fetch_live_fixtures,
    MIN_ABSOLUTE_VIDEO_ID,
)
import ai_seo
import source_packaging
from source_packaging import POSHTE_KHAT_TITLE, POSHTE_KHAT_TITLE_RE
import match_title_review
import large_media
import media_utils
import instagram_cover
import instagram_audio
import new_upload_playlists
from dynamic_playlists import CHANNEL_ID as QUOTA_PROBE_CHANNEL_ID
import packaging_pilot
import scrapers
import originals_policy as originals
import telegram_review as telegram
import preinsert_recovery
from programme_hold import blocked_candidate_programme, programme_hold_enabled
from learning import build_policy, defer_for_timing, ranking, timestamp, title_choice, topic_for


def is_trusted_source_url(value: str) -> bool:
    try:
        host = (urlsplit(str(value).strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host in {"footballi.net", "www.footballi.net", "instagram.com", "www.instagram.com"}

SCOPES = [
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]

MAX_MAIN_QUEUE_SIZE = 15
MAX_SHORTS_QUEUE_SIZE = 5
MIN_HORIZONTAL_DURATION_SECONDS = 120
MIN_HORIZONTAL_HEIGHT_PX = 720  # رد خودکار ویدیوهای بی‌کیفیت 360p و 480p
MIN_SHORTS_WIDTH_PX = 720       # شورتس‌ها فقط 720p و 1080p
# Leave time for a final checkpoint before the workflow's 595-second hard timeout.
PUBLISHING_BUDGET_SECONDS = 510
MAX_TELEGRAM_PROPOSALS_PER_RUN = 10
MIN_TIME_TO_START_CANDIDATE = 85


def get_exact_video_dimensions(video_path: str) -> tuple:
    return media_utils.inspect_video_file(video_path)


def get_tehran_reset_key() -> str:
    return datetime.now(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d")


def get_quota_reset_key() -> str:
    # YouTube resets API quota at midnight Pacific, including daylight saving.
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def is_in_upload_window(category: str, tehran_now) -> bool:
    minute = tehran_now.hour * 60 + tehran_now.minute
    windows = SHORT_UPLOAD_WINDOWS if category == "SHORTS" else MAIN_UPLOAD_WINDOWS
    return any(start <= minute < end for start, end in windows)


def is_priority_summary(item, now):
    source_url = item.get("source_url") or item.get("url", "")
    if (item.get("source") != "footballi_web"
            or item.get("rights_status") != "internal_authorized"
            or not is_trusted_source_url(source_url)
            or (urlsplit(source_url).hostname or "").lower() not in {"footballi.net", "www.footballi.net"}
            or not extract_numeric_id(source_url)):
        return False
    title = normalize_persian(item.get("title", "")).lower().strip()
    if not any(title.startswith(normalize_persian(keyword).lower() + " ") for keyword in SUMMARY_KEYWORDS):
        return False

    # Prefer source publication and first-seen timestamps. A recent discovery
    # timestamp is also valid because the crawler only sets it for a page
    # inspected in the current run.
    published = timestamp(item.get("source_published_at") or item.get("published_at"))
    seen = timestamp(item.get("source_first_seen_at"))
    discovered = timestamp(item.get("discovery_timestamp"))
    observed = published or seen or discovered
    return observed is not None and timedelta(0) <= now - observed <= timedelta(
        hours=PRIORITY_SUMMARY_MAX_AGE_HOURS
    )


def _item_text(item) -> str:
    return normalize_persian(" ".join(str(item.get(key, "")) for key in
                                       ("title", "description", "source_title"))).casefold()


def _fresh_item_timestamp(item):
    return timestamp(item.get("source_published_at") or item.get("published_at")
                     or item.get("source_first_seen_at") or item.get("discovery_timestamp"))


def _fixture_team_match(text: str, fixture: dict) -> list:
    matches = []
    for key in ("home_team", "away_team"):
        team = normalize_persian(fixture.get(key, "")).casefold()
        if team and team in text:
            matches.append(key)
    return matches


def _match_day_priority(item, fixtures, now):
    if item.get("rights_status") != "internal_authorized" or not is_trusted_source_url(
            item.get("source_url") or item.get("url", "")):
        return None
    text = _item_text(item)
    title_text = normalize_persian(" ".join(str(item.get(key, "")) for key in
                                              ("title", "source_title"))).casefold()
    keywords = (
        [("fan", MATCH_FAN_KEYWORDS), ("preview", MATCH_PREVIEW_KEYWORDS),
         ("interview", MATCH_INTERVIEW_KEYWORDS)]
    )
    relation = next(((kind, keyword) for kind, values in keywords
                     for keyword in values if normalize_persian(keyword).casefold() in title_text), None)
    if not relation:
        return None
    published = _fresh_item_timestamp(item)
    if not published:
        return None
    for fixture in fixtures:
        kickoff = timestamp(fixture.get("kickoff_at"))
        if not kickoff:
            continue
        before = kickoff - timedelta(hours=MATCH_DAY_PRIORITY_BEFORE_HOURS)
        after = kickoff + timedelta(hours=MATCH_DAY_PRIORITY_AFTER_HOURS)
        if not before <= now <= after:
            continue
        team_matches = _fixture_team_match(text, fixture)
        if not team_matches:
            continue
        if now - published > timedelta(hours=48):
            continue
        return {
            "priority_class": "match_day",
            "priority_reason": f"{relation[0]}:{relation[1]}",
            "fixture_id": fixture["fixture_id"],
            "fixture_relation": "both_teams" if len(team_matches) == 2 else team_matches[0],
            "priority_until": after.isoformat(),
            "home_team": fixture.get("home_team"),
            "away_team": fixture.get("away_team"),
            "competition": fixture.get("competition"),
            "kickoff_at": fixture.get("kickoff_at"),
        }
    return None


def priority_item_context(item, state, now):
    if is_priority_summary(item, now):
        return {"priority_class": "summary", "priority_reason": "fresh_summary"}
    category = item.get("category") or detect_primary_category(item.get("title", ""))
    source = item.get("source_url") or item.get("url", "")
    if (category in PRIORITY_EDITORIAL_CATEGORIES
            and category != "SUMMARY"
            and item.get("rights_status") == "internal_authorized"
            and is_trusted_source_url(source)):
        observed = _fresh_item_timestamp(item)
        if observed and now - observed <= timedelta(hours=PRIORITY_EDITORIAL_MAX_AGE_HOURS):
            return {"priority_class": "editorial", "priority_reason": f"category:{category}"}
    return _match_day_priority(item, state.get("live_fixtures", {}).get("fixtures", []), now)


def is_priority_item(item, state, now):
    return bool(priority_item_context(item, state, now))


def daily_publishing_counts(state, now):
    today = now.date().isoformat()
    # Publications are already checkpointed on success. Reconstruct counts from
    # that log so old state needs no migration and midnight resets correctly.
    counts = {"main": 0, "short": 0, "priority_summaries": 0,
              "priority_editorial": 0, "priority_match_day": 0}
    for metadata in state.get("published_metadata", {}).values():
        published = timestamp(metadata.get("published_at"))
        if not published or published.astimezone(now.tzinfo).date().isoformat() != today:
            continue
        if metadata.get("priority_class") == "summary" or metadata.get("priority_summary"):
            counts["priority_summaries"] += 1
        elif metadata.get("priority_class") == "editorial":
            counts["priority_editorial"] += 1
        elif metadata.get("priority_class") == "match_day":
            counts["priority_match_day"] += 1
        else:
            fmt = metadata.get("format") or ("short" if metadata.get("category") == "SHORTS" else "main")
            if fmt in ROUTINE_DAILY_LIMITS:
                counts[fmt] += 1
    return counts


def last_routine_timestamp(state, fmt):
    # The legacy fields only include routine uploads made before this policy.
    # Priority summaries never update them.
    key = "last_short_upload_timestamp" if fmt == "short" else "last_upload_timestamp"
    return float(state.get(key, 0) or 0)


def publication_block(item, category, state, policy, now, *, is_short=None):
    if telegram.preview_only():
        return "Telegram review preview only"
    key = telegram.source_id(item)
    review = telegram.review_state(state)["items"].get(key, {})
    if review.get("status") in {"upload_uncertain", "published"}:
        return "YouTube upload already started"
    if key in telegram.rejected_sources(state):
        return "rejected in Telegram"
    if originals.originals_only():
        return originals.admission(item, telegram.approvals_for(state))[1]
    if telegram.force_approved_url(state, item):
        return ""
    if not is_priority_item(item, state, now):
        short = category == "SHORTS" if is_short is None else is_short
        fmt = "short" if short else "main"
        daily_limit = ROUTINE_DAILY_LIMITS[fmt]
        if daily_limit is not None and daily_publishing_counts(state, now)[fmt] >= daily_limit:
            return f"daily {fmt} upload cap"
        if not is_in_upload_window("SHORTS" if short else category, now):
            return "outside the Tehran publish window"
        if now.timestamp() - last_routine_timestamp(state, fmt) < ROUTINE_SPACING_MINUTES[fmt] * 60:
            return "minimum spacing for this format"
        if defer_for_timing(category, short, policy, now):
            published = timestamp(item.get("source_published_at") or item.get("published_at"))
            if not published or now - published < timedelta(hours=47):
                return "Analytics preferred time"
    return ""


def is_duplicate_title(candidate_title: str, existing_norm_titles: set, *,
                       defer_ambiguous=False, review_fixture=None) -> bool:
    clean = re.sub(r"\|.*$", "", candidate_title).replace("#Shorts", "").replace("#shorts", "").strip()
    norm_cand = normalize_persian(clean).lower()
    if not norm_cand or norm_cand in existing_norm_titles:
        return True
    ambiguous = set()
    for ext in existing_norm_titles:
        clean_ext = re.sub(r"\|.*$", "", ext).replace("#shorts", "").strip()
        if norm_cand == clean_ext:
            return True
        if min(len(norm_cand), len(clean_ext)) <= 15:
            continue
        if SequenceMatcher(None, norm_cand, clean_ext).ratio() < 0.85:
            continue
        clubs_a = match_title_review.club_mentions(norm_cand)
        clubs_b = match_title_review.club_mentions(clean_ext)
        if len(clubs_a) != 2 or len(clubs_b) != 2 or clubs_a == clubs_b:
            return True
        if match_title_review.explicit_pair(norm_cand) and match_title_review.explicit_pair(clean_ext):
            continue
        ambiguous.add(clean_ext)
    # Discovery may keep a plausible candidate for the final check. Before
    # publishing, require a grounded answer and bound AI calls to one comparison.
    if not ambiguous or defer_ambiguous:
        return False
    return not (len(ambiguous) == 1 and review_fixture
                and review_fixture(norm_cand, next(iter(ambiguous))))


def load_state() -> dict:
    default_state = {
        "uploaded_urls": [],
        "rejected_urls": [],
        "seen_mp4s": [],
        "uploaded_titles": [],
        "seen_raw_titles": [],
        "pending_queue": [],
        "originals_exclusions": {},
        "daily_uploads": {"date": "", "count": 0},
        "last_upload_timestamp": 0,
        "last_short_upload_timestamp": 0,
        "live_fixtures": {"fixtures": [], "fetched_at": "", "parser_version": 1},
        "upload_limit_cooldown_until": 0,
        "quota_exhausted_date": "",
        "max_seen_video_id": MIN_ABSOLUTE_VIDEO_ID,
        "last_apify_check": 0,
        "playlists": {},
        "playlist_assignments": {},
        "processed_comments": [],
        "ignored_comments": [],
        "deleted_comments": [],
        "analytics": {},
        "published_metadata": {},
        "rights_migration_version": 0,
        "priority_migration_version": 0,
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("State root must be an object")
            for k, v in default_state.items():
                if k not in data:
                    data[k] = v
                elif isinstance(v, (list, dict)) and not isinstance(data[k], type(v)):
                    raise ValueError(f"Invalid state type for {k}")
            if int(data.get("rights_migration_version", 0) or 0) < 1:
                for item in data.get("pending_queue", []):
                    if isinstance(item, dict) and not item.get("rights_status"):
                        source_url = item.get("source_url") or item.get("url") or ""
                        trusted = is_trusted_source_url(source_url)
                        item["rights_status"] = "internal_authorized" if trusted else "quarantine"
                        if trusted:
                            item.setdefault("source_url", item.get("url", ""))
                            item.setdefault("content_type", "short" if item.get("is_short") else "video")
                data["rights_migration_version"] = 1
            if int(data.get("priority_migration_version", 0) or 0) < 1:
                for metadata in data.get("published_metadata", {}).values():
                    if not isinstance(metadata, dict) or metadata.get("priority_class") != "match_day":
                        continue
                    title_text = normalize_persian(" ".join(str(metadata.get(key, ""))
                                                               for key in ("title", "source_title"))).casefold()
                    match_signal = any(normalize_persian(keyword).casefold() in title_text
                                       for keyword in MATCH_FAN_KEYWORDS + MATCH_PREVIEW_KEYWORDS + MATCH_INTERVIEW_KEYWORDS)
                    if not match_signal:
                        for key in ("priority_class", "priority_reason", "fixture_id",
                                    "fixture_relation", "priority_until", "home_team",
                                    "away_team", "competition", "kickoff_at"):
                            metadata.pop(key, None)
                        metadata["priority_summary"] = False
                data["priority_migration_version"] = 1
            return data
        except Exception as e:
            # Never replace damaged upload history with an empty successful state.
            raise RuntimeError(f"Cannot safely load {STATE_FILE}; preserving original") from e
    return default_state


def save_state(state: dict):
    directory = os.path.dirname(os.path.abspath(STATE_FILE))
    fd, tmp_path = tempfile.mkstemp(prefix=".footballi-state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, STATE_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def get_youtube_client():
    token_raw = os.environ.get("YOUTUBE_TOKEN", "").strip()
    if not token_raw:
        raise RuntimeError("YOUTUBE_TOKEN secret is missing!")
    token_info = json.loads(token_raw)
    token_info.pop("scopes", None)
    token_info.pop("scope", None)
    creds = Credentials.from_authorized_user_info(token_info)
    if not creds.valid:
        if creds.refresh_token:
            creds.refresh(Request())
        else:
            raise RuntimeError("YouTube credentials have no usable refresh token")
    return build("youtube", "v3", credentials=creds)


load_history = load_state
save_history = save_state
get_authenticated_service = get_youtube_client
get_youtube_service = get_youtube_client


def detect_primary_category(title: str, description: str = "", is_short: bool = False) -> str:
    if is_short:
        return "SHORTS"
    clean_title = re.sub(r"\|.*$", "", title).strip()
    norm_title = normalize_persian(clean_title).lower()
    for kw in SUMMARY_KEYWORDS:
        if normalize_persian(kw).lower() in norm_title:
            return "SUMMARY"
    for kw in VIDEOCAST_KEYWORDS:
        if normalize_persian(kw).lower() in norm_title:
            return "VIDEOCAST"
    for kw in POSHTE_KHAT_KEYWORDS:
        if normalize_persian(kw).lower() in norm_title:
            return "POSHTE_KHAT"
    for kw in FOOTBALL_BARTAR_KEYWORDS:
        if normalize_persian(kw).lower() in norm_title:
            return "FOOTBALL_BARTAR"
    for kw in SHABHAYE_FOOTBALLI_KEYWORDS:
        if normalize_persian(kw).lower() in norm_title:
            return "SHABHAYE_FOOTBALLI"
    return "VIDEO"



def footballi_show(item):
    for title in (item.get("title") or "", item.get("source_title") or ""):
        if POSHTE_KHAT_TITLE_RE.search(title):
            return "POSHTE_KHAT"
        if any(detect_primary_category(part) == "VIDEOCAST" for part in title.split("|")):
            return "VIDEOCAST"
    return ""


def trusted_episode(item, now):
    if (originals.source_press_conference(item)
            and not originals.editorial_review_topic(item, title_only=True)):
        return ""  # The new description-only route always requires human review.
    key = telegram.source_id(item)
    metadata = item.get("source_metadata") or {}
    if not (key.startswith("footballi:") or (key.startswith("instagram:")
            and str(metadata.get("ownerUsername", "")).casefold() == "footballiapp")):
        return ""
    published = timestamp(item.get("source_published_at") or item.get("published_at")
                          or item.get("source_first_seen_at"))
    if not published or not timedelta(0) <= now - published <= timedelta(hours=48):
        return ""
    labels = {normalize_persian(name).casefold(): code for names, code in (
        (POSHTE_KHAT_KEYWORDS + [POSHTE_KHAT_TITLE], "POSHTE_KHAT"),
        (VIDEOCAST_KEYWORDS, "VIDEOCAST"),
    ) for name in names}
    tags = item.get("source_tags") or metadata.get("hashtags") or []
    if isinstance(tags, str):
        tags = re.split("[,،]", tags)
    titles = re.split(r"[|:：–—/／]", item.get("title") or "")
    for field in [*titles, *tags]:
        label = normalize_persian(str(field)).strip(" #").casefold()
        label = re.sub(r"\s+(?:قسمت|اپیزود|شماره)\s+[^|]+$", "", label).strip()
        if label in labels:
            return labels[label]
    return ""


def publication_source_title(candidate):
    title = candidate.get("title") or candidate.get("source_title") or ""
    # Older Instagram queue entries stored a 95-character caption prefix.
    if len(title) == 95 and candidate.get("source") == "instagram" and telegram.source_id(candidate).startswith("instagram:"):
        full = source_packaging.instagram_caption_headline(candidate.get("description") or "")
        if len(full) > len(title) and full.startswith(title):
            return full
    return title


def recovered_publication_title(candidate):
    source_title = publication_source_title(candidate)
    source_id = telegram.source_id(candidate)
    if candidate.get("source") == "instagram" and source_id.startswith("instagram:"):
        return source_packaging.recover_source_headline(source_title, candidate.get("description") or "", instagram=True)
    if source_id.startswith("footballi:"):
        editorial = candidate.get("source_editorial_description") if candidate.get("exact_mp4") else None
        return source_packaging.recover_source_headline(source_title, editorial or "")
    return source_title


def short_caption_packaging(candidate):
    """Only the official Instagram source, never a stored review-card title."""
    if (candidate.get("source") != "instagram"
            or not telegram.source_id(candidate).startswith("instagram:")
            or str((candidate.get("source_metadata") or {}).get("ownerUsername") or "").casefold() != "footballiapp"):
        return "", "", {}
    source = publication_source_title(candidate)
    raw = candidate.get("instagram_raw_caption")
    caption = raw if isinstance(raw, str) else candidate.get("description") or ""
    lead = source_packaging.instagram_caption_headline(caption)
    if (not source_packaging.specific_instagram_title(source) and
            (not source_packaging.meaningful_source_headline(source)
             or source_packaging.generic_instagram_title(source))):
        source = lead or source
    elif len(source) == 95 and lead.startswith(source) and len(lead) > len(source):
        source = lead
    evidence = source_packaging.short_caption_title_evidence(source, caption)
    titles = evidence.get("titles") or []
    return (titles[0] if titles else ""), source_packaging.short_caption_narrative(source, caption), evidence


def verified_reel_caption(candidate, record, *, held, allow_episode=False):
    approval = telegram.owner_approval(telegram.source_id(candidate), record or {})
    if (not approval or record.get("status") != "approved"
            or not official_instagram_short(candidate, candidate.get("verified_is_short") is True,
                                            approval.get("route"))
            or instagram_caption_error(candidate) or (footballi_show(candidate) and not allow_episode)
            or (held and record.get("instagram_title_required") is not True)):
        return None
    return candidate["instagram_raw_caption"]


def missing_reel_fact(candidate, card, *, held):
    """Only a verified Instagram Short can use this last-resort authoring path."""
    caption = verified_reel_caption(candidate, card, held=held)
    if caption and (fact := source_packaging.reel_followup_fact(caption, publication_source_title(candidate))):
        return fact
    if caption and source_packaging.speaker_quote_title(publication_source_title(candidate), caption) == "":
        return ""
    return source_packaging.reel_title_fact(caption) if caption else ""


def full_reel_attempt_key(candidate, card, *, held):
    caption = verified_reel_caption(candidate, card, held=held)
    if not source_packaging.full_reel_caption_eligible(caption):
        return ""
    key = hashlib.sha256(("full-caption-v2:" + card["sha256"] + ":" + caption).encode("utf-8")).hexdigest()
    return key if candidate.get("full_reel_attempt_key") != key else ""


def automatic_instagram_title(candidate, record, *, held=False):
    """Recompute from saved official text, without a provider or queue edits."""
    if footballi_show(candidate) == "POSHTE_KHAT":
        raw = verified_reel_caption(candidate, record, held=held, allow_episode=True)
        return source_packaging.reel_episode_title(publication_source_title(candidate), raw)
    caption = verified_reel_caption(candidate, record, held=held)
    if caption is None:
        return ""
    title = publication_source_title(candidate)
    lead = source_packaging.instagram_caption_headline(caption)
    if source_packaging.reel_followup_fact(caption, title):
        return ""  # Send the verified factual line to the bounded AI recovery.
    extension = record.get("title_caption_extension")
    if held and isinstance(extension, str) and extension and len(caption + extension) <= 5000:
        # Re-derive from the official text at use time. Never trust a cached draft.
        extended = source_packaging.speaker_quote_title(title, caption + extension)
        if extended is not None:
            return extended
    quote = source_packaging.speaker_quote_title(title, caption)
    if quote is not None:
        return quote
    legacy_clip = len(title) == 95 and lead.startswith(title) and len(lead) > len(title)
    if (source_packaging.specific_instagram_title(title) and not legacy_clip
            and not source_packaging.clipped_source_prefix(title, lead)):
        return title
    if (not source_packaging.meaningful_source_headline(title)
            or source_packaging.generic_instagram_title(title)
            or legacy_clip):
        title = lead
    if held or not source_packaging.specific_instagram_title(title):
        if explicit_quote := source_packaging.explicit_caption_quote(caption):
            return explicit_quote
        if compact := source_packaging.compact_instagram_caption(title, caption):
            return compact
    # The existing event extractor can already resolve some older holds.
    # Do not repeat AI calls or promote its generic topic labels.
    if held:
        # A previous full-caption attempt may have failed; only recover a
        # complete neutral source headline, not the rejected model draft.
        if (candidate.get("full_reel_attempt_key")
                and not full_reel_attempt_key(candidate, record, held=True)
                and (fallback := source_packaging.neutral_reel_report_headline(caption))):
            return fallback
        evidence = source_packaging.short_caption_title_evidence(title, caption)
        return next((t for t in evidence.get("titles", ())
                     if source_packaging.specific_instagram_title(t)), "")
    return ""


def format_upload_title(title, candidate, category, *, short_topic=""):
    if footballi_show(candidate) == "POSHTE_KHAT":
        category = "POSHTE_KHAT"
    source_title = publication_source_title(candidate)
    # A legacy 95-character Instagram prefix can end at a word boundary
    # while still cutting off the claim. Prefer recovery from the full caption.
    legacy_prefix = (len(title) == 95 and title == candidate.get("title")
                     and title != source_title and source_title.startswith(title))
    fitted = ("" if legacy_prefix or source_packaging.clipped_source_prefix(title, source_title)
              else source_packaging.fit_headline(title, category))
    if fitted and source_packaging.usable_source_headline(fitted):
        return fitted
    useful = recovered_publication_title(candidate)
    if useful != source_title and (recovered := source_packaging.fit_headline(useful, category)):
        return recovered
    return (short_topic or fitted or source_packaging.fit_headline(source_title, category)
            or source_packaging.programme_label(source_title, category)
            or "ویدیوی فوتبالی")


def format_source_description(description, source_url):
    source = originals.source_key(source_url)
    if not source:
        return description
    label = ("در سایت فوتبالی ببینید" if source.startswith("footballi:")
             else "در اینستاگرام فوتبالی ببینید")
    link = f"{label}: {source_url}"
    old_link = rf"(?m)^(?:(?:منبع رسمی|لینک رسمی)[:：])?[ \t]*{re.escape(source_url)}[ \t]*$"
    if re.search(old_link, description):
        return re.sub(old_link, lambda _: link, description)
    if source_url in description:
        return description
    return f"{description.rstrip()}\n\n{link}".lstrip()


INSTAGRAM_TAG_RECONCILIATION = "instagram_caption_tag_v1"
WEBSITE_TAG_RECONCILIATION = "website_source_tag_v1"


def official_instagram_short(candidate, is_short, route):
    return (is_short and route == "telegram_review" and candidate.get("source") == "instagram"
            and telegram.source_id(candidate).startswith("instagram:")
            and str((candidate.get("source_metadata") or {}).get("ownerUsername") or "").casefold() == "footballiapp")


def instagram_caption_error(candidate):
    caption = candidate.get("instagram_raw_caption")
    if not isinstance(caption, str):
        return "raw_caption_missing"
    if len(caption) > 5000:
        return "raw_caption_over_5000_characters"
    if "<" in caption or ">" in caption:
        return "raw_caption_forbidden_angle_bracket"
    try:
        caption.encode("utf-8")
    except UnicodeEncodeError:
        return "raw_caption_invalid_utf8"
    if "\x00" in caption:
        return "raw_caption_nul"
    return ""


def hold_instagram_caption(state, candidate, record, reason):
    candidate["instagram_caption_hold"] = reason
    if reason == "raw_caption_missing":
        candidate["instagram_caption_retry_at"] = time.time() + 1800
    message = {
        "raw_caption_missing": "نسخهٔ خام کپشن اینستاگرام هنوز در دسترس نیست.",
        "raw_caption_over_5000_characters": "کپشن اصلی بیش از ۵۰۰۰ کاراکتر است.",
        "raw_caption_forbidden_angle_bracket": "کپشن اصلی علامت غیرمجاز < یا > دارد.",
        "raw_caption_invalid_utf8": "کپشن اصلی UTF-8 معتبر ندارد.",
        "raw_caption_nul": "کپشن اصلی نویسهٔ NUL غیرمجاز دارد.",
    }[reason]
    telegram.set_notice(record, "انتشار با کپشن عین منبع به تعویق افتاد. " + message)
    print(f"[DESCRIPTION] Exact Instagram caption deferred | reason={reason}")
    save_state(state)


def instagram_reconciliation_tag(record):
    return "FootballiUpload" + record["button_id"]


def tags_with_reconciliation(tags, marker):
    # Keep a reserved, exact tag within YouTube's 500-character total;
    # existing SEO metadata normally uses a smaller 340-character budget.
    output = []
    used = len(marker)
    for tag in tags if isinstance(tags, list) else []:
        if not isinstance(tag, str) or tag == marker:
            continue
        cost = 1 + len(tag) + (2 if " " in tag else 0)
        if used + cost <= 500:
            output.append(tag)
            used += cost
    return [*output, marker]


def is_website_long(candidate, is_short):
    return (not is_short and candidate.get("source") == "footballi_web"
            and telegram.source_id(candidate).startswith("footballi:"))


def website_canonical_link(candidate):
    source = telegram.source_id(candidate)
    canonical = "https://footballi.net/video/" + source.split(":", 1)[1]
    # Retain a clean official same-ID full page URL when discovery provided
    # one. Never attach a different ID, arbitrary host, or tracking parameters.
    for url in (candidate.get("source_url"), candidate.get("url")):
        if not isinstance(url, str) or originals.source_key(url) != source:
            continue
        parsed = urlsplit(url)
        if (not parsed.query and not parsed.fragment
                and not re.search(r"[<>\s\x00-\x1f\x7f]", url)
                and not re.search(r"(?i)%(?:2f|5c|3f|23|2e|0[0-9a-f]|1[0-9a-f]|7f)", parsed.path)
                and parsed.path.rstrip("/").split("/")[-1] not in {".", ".."}
                and len(url) <= 1000 and parsed.path.rstrip("/").count("/") == 3):
            return "https://footballi.net" + parsed.path
    return canonical


def website_copy(candidate, title, original_title=None, *, programme_brand=False):
    # Prefer the same-ID editorial body, retaining paragraphs when available.
    fields = (
        "source_website_description" if "source_website_description" in candidate else "source_editorial_description",
        "source_website_og_description" if "source_website_og_description" in candidate else "description",
    )
    for field in fields:
        source = candidate.get(field)
        if field in {"description", "source_website_og_description"}:
            source = source_packaging.website_og_prose(source)
        prose = source_packaging.substantive_website_description(source, original_title or title)
        if not prose:
            continue
        prose = source_packaging.canonicalize_poshte_khat(prose, programme=programme_brand or footballi_show(candidate) == "POSHTE_KHAT")
        # Build hashtags separately so the source prose is never normalized
        # or reconstructed by the hashtag formatter.
        existing = {"".join(source_packaging.words(tag)) for tag in re.findall(r"#[\w‌]+", prose)}
        hashtags = source_packaging.caption_hashtags("", title, prose, False).split()
        suffix = " ".join(tag for tag in hashtags if "".join(source_packaging.words(tag)) not in existing)
        result = format_source_description("\n\n".join(p for p in (prose, suffix) if p),
                                           website_canonical_link(candidate))
        if len(result) <= 5000:
            return result
    return ""


def format_publish_metadata(seo, candidate, category, source_url, marker, *, description_source=None,
                            long_source_fallback=False, description_trace=None, short_topic="", short_narrative="",
                            allow_link_only=False, visible_short=None, exact_caption=None, reconciliation_tag="",
                            website_long=False, website_title="", website_description=""):
    source_title = (candidate.get("source_website_title") or publication_source_title(candidate)) if website_long else publication_source_title(candidate)
    title = website_title if website_long else format_upload_title(seo.get("title", source_title), candidate, category, short_topic=short_topic)
    programme_brand = category == "POSHTE_KHAT" or footballi_show(candidate) == "POSHTE_KHAT"
    title = source_packaging.canonicalize_poshte_khat(title, programme=programme_brand)
    def marked_prose(value):
        marked = source_packaging.canonicalize_poshte_khat(value, programme=programme_brand)
        if website_long and source_packaging.poshte_khat_episode(source_title):
            return source_packaging.episode_intro(marked)
        return marked
    description = seo.get("description") or ""
    tags = seo.get("tags", ["فوتبالی", "فوتبال ایران"])
    if website_long:
        source_url = website_canonical_link(candidate)
        marker = ""
        if reconciliation_tag:
            tags = tags_with_reconciliation(tags, reconciliation_tag)
        if website_description:
            if description_trace is not None:
                description_trace["basis"] = "website_source_copy"
            return {"title": title, "description": marked_prose(website_description), "tags": tags}
    if exact_caption is not None:
        if description_trace is not None:
            description_trace["basis"] = "instagram_raw_caption"
        return {"title": title, "description": exact_caption,
                "tags": tags_with_reconciliation(tags, reconciliation_tag)}
    if description_trace is not None:
        description_trace["basis"] = "existing"
    source_id = telegram.source_id(candidate)
    instagram = source_id.startswith("instagram:")
    exact_website = candidate.get("exact_mp4") and source_id.startswith("footballi:")
    official_editorial = candidate.get("source_editorial_description") if exact_website else None
    source_description = official_editorial or candidate.get("description") or ""
    draft = seo.get("description_draft")
    if description_source is None and long_source_fallback:
        _, primary_headline, primary_options = source_packaging.description_evidence(source_title, source_description, title)
        if source_packaging.primary_description_statement(primary_headline, primary_options):
            description_source = source_description
    if description_source is None and long_source_fallback:
        editorial = source_packaging.instagram_editorial_context(source_title, source_description) if instagram else ""
        pasted_dialogue = editorial and any(mark in description for mark in ("💬", "🗣", "✍"))
        if pasted_dialogue or not source_packaging.has_distinct_description(description, title, source_title):
            description_source = editorial or source_description
            draft = None
    if description_source is not None:
        if instagram and source_packaging.instagram_headline_without_separator(source_title) != source_title:
            description = source_packaging.preserve_instagram_caption_hashtags(
                description, candidate.get("description") or "",
            )
        description_title = title
        original_fit = source_packaging.fit_headline(source_title, category)
        if (not source_packaging.usable_source_headline(original_fit)
                and recovered_publication_title(candidate) != source_title):
            # Recovering the title must not turn the only useful editorial
            # sentence into an empty description.
            description_title = original_fit or source_packaging.programme_label(source_title, category) or "ویدیوی فوتبالی"
        description, basis = source_packaging.authored_description(
            draft, description_source, description_title, source_title, source_url or "", description,
            allow_source_headline=website_long or instagram or exact_website or long_source_fallback,
            allow_link_only=allow_link_only, website_long=website_long,
        )
        if short_narrative and basis in {"source_credit", "source_headline"}:
            # Prose recovery is independent of title recovery. Keep any already
            # useful authored prose, and avoid duplicating a complete headline.
            recovered, recovered_basis = source_packaging.authored_description(
                "", short_narrative, title, source_title, source_url or "", description,
            )
            if recovered_basis == "source_editorial":
                description, basis = recovered, "source_editorial"
        if description_trace is not None:
            description_trace["basis"] = basis
        if visible_short is not None and (website_long or exact_website or instagram):
            description = source_packaging.plain_caption_style(description)
            description = source_packaging.caption_hashtags(
                description, source_title, description_source, visible_short,
            )
        if marker:
            description += "\n\n" + marker
        return {"title": title, "description": marked_prose(format_source_description(description, source_url)), "tags": tags}
    description = source_packaging.description_prose(
        description, title, source_description, source_url or "",
    )
    if visible_short is not None and (website_long or exact_website or instagram):
        description = source_packaging.caption_hashtags(
            description, source_title, source_description, visible_short,
        )
    if marker:
        # Reserve space for the source credit and approval marker before adding them.
        credit = format_source_description("", source_url)
        cutoff = max(0, 4900 - len(credit) - 2)
        for name in source_packaging.POSHTE_KHAT_TITLE_RE.finditer(description):
            if name.start() < cutoff < name.end():
                cutoff = name.start()
                break
        description = description[:cutoff].rstrip()
    description = format_source_description(marked_prose(description), source_url)
    return {
        "title": title,
        "description": description + "\n\n" + marker if marker else description,
        "tags": tags,
    }


def _playlist_text(value: str) -> str:
    return normalize_persian(value.split("|", 1)[0]).casefold()


def _has_phrase(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(_playlist_text(phrase))}(?!\w)", text))


def fan_coverage(text):
    """Require the fans themselves to be the speakers, not just the subject."""
    if source_packaging.contains_source_instruction(text):
        return False
    text = text.lstrip(" .🎙🎤📝💬️")
    if re.match(r"^(?:نظر|دیدگاه|واکنش|صحبت های|مصاحبه با|گفت و ?گو با|گفتگو با) هوادار(?:ان)? "
                r"(?!نما\b|نماها\b)(?:(?!(?:را|نیست|نبود|نداشت|نه|تکذیب) )[آ-ی]+ ){0,5}"
                r"(?:درباره|پس از|بعد از|پیش از|قبل از|به|در پایان) .+", text):
        return True
    # Original captions often begin with match context, then reported opinions.
    return bool(re.match(
        r"^(?:(?:در پایان|پس از|بعد از|پیش از|قبل از) (?:بازی|دیدار|مسابقه) [^،,:|!?؟]{2,70}[،,] )?"
        r"هواداران (?:[آ-ی]+ ){0,4}(?:معتقد بودند|معتقدند|گفتند|می گویند) که .+", text))


def detect_all_matching_playlists(title: str, description: str = "", is_short: bool = False,
                                  *, source_title: str = "") -> list:
    # The original headline and display title provide evidence. Generic
    # description footers and tags can mention unrelated clubs.
    texts = [_playlist_text(t) for t in (source_title, title) if t]
    # Only recover editorial context from a branded source headline. A
    # display-title suffix or a bare club list cannot grant a club match.
    prefix, _, topic = source_title.partition("|") if source_title else ("", "", "")
    context = ""
    if (_playlist_text(prefix) in {"پشت خط", "پشت خط فوتبالی", "ویدیوکست", "ویدیوکست فوتبالی"}
            and not source_packaging.contains_source_instruction(source_title)):
        context = _playlist_text(topic)
    futsal = any("فوتسال" in t or new_upload_playlists.iran_futsal(t)
                 for t in (*texts, context, normalize_persian(source_title or "")))
    if any("وحید شمسایی" in t for t in texts) and not any("تیم ملی فوتبال ایران" in t for t in texts):
        futsal = True
    matches = ["SHORTS"] if is_short else []
    for key, definition in PLAYLIST_DEFINITIONS.items():
        if key == "SHORTS" or (key == "TEAM_MELLI" and futsal):
            continue
        if key == "TEAM_MELLI" and any(
                _has_phrase(t, "قلعه نویی") and re.search(r"\bتیم ملی(?:$|[،:؟!]| (?:در|با|مقابل|برابر|پس از|پیش از)\b)", t)
                for t in texts):
            matches.append(key)
            continue
        if key == "FANS_STADIUM" and any(fan_coverage(t) for t in texts):
            matches.append(key)
            continue
        if context and key in {"REFEREE", "FANS_STADIUM", "TEAM_MELLI"}:
            signals = {"REFEREE": ("کارشناسی داوری", "بررسی داوری"),
                       "FANS_STADIUM": definition["keywords"],
                       "TEAM_MELLI": ("تیم ملی فوتبال ایران",)}
            if any(_has_phrase(context, kw) for kw in signals[key]):
                matches.append(key)
                continue
        if key == "INTERVIEW" and "SUMMARY" in matches:
            continue
        for text in texts:
            if key == "ESTEGHLAL":
                text = re.sub(r"\bاستقلال (?:خوزستان|ملاثانی)\b", "", text)
            if any(_has_phrase(text, kw) for kw in definition["keywords"]):
                matches.append(key)
                break
            if key == "INTERVIEW" and re.match(r"^[آ-ی][آ-ی ]{2,35}\s*[:：]", text):
                if not any(code in matches for code in ("VIDEOCAST", "POSHTE_KHAT", "FOOTBALL_BARTAR",
                                                         "SHABHAYE_FOOTBALLI")):
                    matches.append(key)
                    break
    return matches


def video_playlist_keys(video, state):
    video_id = video["video_id"]
    metadata = state.get("published_metadata", {}).get(video_id, {})
    fmt = metadata.get("format")
    if fmt:
        is_short = fmt == "short"
    elif metadata.get("category"):
        is_short = metadata["category"] == "SHORTS"
    else:
        is_short = state.get("analytics", {}).get("videos", {}).get(video_id, {}).get("format") == "short"
    return detect_all_matching_playlists(video["title"], is_short=is_short,
                                         source_title=metadata.get("source_title", ""))


def playlist_demand(videos, state):
    evidence = defaultdict(set)
    for video in videos:
        if not video.get("public"):
            continue
        for key in video_playlist_keys(video, state):
            evidence[key].add(video["video_id"])
    return {key: len(ids) for key, ids in evidence.items()}


def ensure_all_playlists(youtube, state: dict, demand: dict | None = None, max_new: int = 2) -> dict:
    playlists_state = state.setdefault("playlists", {})
    # Never create a replacement for an existing verified destination.
    playlists_state.update(STATIC_PLAYLIST_IDS)
    demand = demand or {}
    missing = [key for key, definition in PLAYLIST_DEFINITIONS.items()
               if not playlists_state.get(key)
               and demand.get(key, 0) >= definition.get("minimum_public_videos", 0)]
    if not missing:
        return playlists_state

    existing = {}
    token = None
    try:
        while True:
            page = youtube.playlists().list(part="snippet,status", mine=True,
                                            maxResults=50, pageToken=token).execute()
            for playlist in page.get("items", []):
                if playlist.get("status", {}).get("privacyStatus") == "public":
                    existing[normalize_persian(playlist["snippet"]["title"]).casefold()] = playlist["id"]
            token = page.get("nextPageToken")
            if not token:
                break
    except HttpError as exc:
        if "quotaExceeded" in str(exc):
            state["quota_exhausted_date"] = get_quota_reset_key()
        print(f"[PLAYLIST-WARN] Could not list channel playlists ({exc.resp.status}).")
        return playlists_state

    for key in missing:
        definition = PLAYLIST_DEFINITIONS[key]
        title = definition["title"]
        aliases = [normalize_persian(t).casefold() for t in [title, *definition.get("legacy_titles", [])]]
        match = next((existing[name] for name in aliases if name in existing), None)
        if match:
            playlists_state[key] = match
            save_state(state)
            continue
        if max_new <= 0:
            continue

        max_new -= 1
        try:
            created = youtube.playlists().insert(
                part="snippet,status",
                body={"snippet": {"title": title, "description": definition["description"]},
                      "status": {"privacyStatus": "public"}},
            ).execute()
        except HttpError as exc:
            if "quotaExceeded" in str(exc):
                state["quota_exhausted_date"] = get_quota_reset_key()
            print(f"[PLAYLIST-WARN] Could not create {key} ({exc.resp.status}).")
            break
        playlists_state[key] = created["id"]
        save_state(state)
        print(f"[PLAYLIST-CREATED] {key}: {title} ({created['id']})")
    return playlists_state


def add_video_to_playlists(youtube, video_id: str, playlist_keys: list, playlists_map: dict,
                           state: dict, max_checks: int = 3) -> int:
    assignments = state.setdefault("playlist_assignments", {})
    already_assigned = set(assignments.get(video_id, []))
    checked = 0

    # Keep format and highlights first, then give evidence-backed new
    # playlists a chance before the more general editorial categories.
    ordered_keys = sorted(playlist_keys, key=lambda key: (
        0 if key in {"SHORTS", "SUMMARY"} else
        1 if PLAYLIST_DEFINITIONS[key].get("minimum_public_videos") else 2))
    pinned = {k: STATIC_PLAYLIST_IDS[k] for k in ordered_keys
              if k in STATIC_PLAYLIST_IDS and k not in already_assigned}
    verified = set()
    if pinned and max_checks > 0:
        try:
            rows = youtube.playlists().list(part="snippet,status", id=",".join(pinned.values()),
                                            maxResults=len(pinned)).execute()["items"]
            for k, pid in pinned.items():
                found = [row for row in rows if row.get("id") == pid]
                if (len(found) == 1 and new_upload_playlists.owned_public(found[0])
                        and found[0]["snippet"]["title"] == PLAYLIST_DEFINITIONS[k]["title"]):
                    verified.add(k)
                else:
                    print(f"[PLAYLIST-WARN] {k} destination_unverified")
        except Exception:
            print("[PLAYLIST-WARN] Static destination check unavailable")
    reserved = set(STATIC_PLAYLIST_IDS.values()) | set(new_upload_playlists.DESTINATIONS.values())
    for key in ordered_keys:
        if checked >= max_checks:
            break
        if key in already_assigned:
            continue
        pl_id = pinned.get(key) or playlists_map.get(key)
        if key in pinned and key not in verified:
            checked += 1
            continue
        if not pl_id or (key not in pinned and pl_id in reserved):
            continue
        checked += 1
        try:
            contents = youtube.playlistItems().list(part="id", playlistId=pl_id, videoId=video_id,
                                                   maxResults=1).execute()
            if contents.get("items"):
                already_assigned.add(key)
                continue
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": pl_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id},
                    }
                },
            ).execute()
            already_assigned.add(key)
            print(f"📂 [PLAYLIST-ADD] Added video {video_id} -> {PLAYLIST_DEFINITIONS[key]['title']}")
        except HttpError as e:
            if e.resp.status == 409 or "videoAlreadyInPlaylist" in str(e):
                already_assigned.add(key)
            elif "playlistNotFound" in str(e):
                # A newly-created playlist may not be immediately readable
                # through playlistItems. Keep its ID and retry next run.
                print(f"[PLAYLIST-WARN] Playlist {key} is not readable yet; will retry.")
            elif "quotaExceeded" in str(e):
                state["quota_exhausted_date"] = get_quota_reset_key()
                break
            else:
                print(f"[PLAYLIST-WARN] Could not add {video_id} to {key}: {e}")
        except Exception:
            pass

    if already_assigned:
        assignments[video_id] = sorted(already_assigned)
    return checked


def fetch_channel_existing_videos(youtube, state: dict, max_items: int = 120) -> list:
    videos = []
    try:
        ch_res = youtube.channels().list(part="contentDetails", mine=True).execute()
        items = ch_res.get("items", [])
        if not items:
            return []
        uploads_pl = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        channel_id = items[0].get("id")
        tags_complete = bool(channel_id)

        next_page = None
        while len(videos) < max_items:
            pl_res = youtube.playlistItems().list(
                part="snippet,contentDetails",
                playlistId=uploads_pl,
                maxResults=50,
                pageToken=next_page,
            ).execute()
            for it in pl_res.get("items", []):
                snip = it["snippet"]
                vid_id = snip.get("resourceId", {}).get("videoId")
                title = snip.get("title", "")
                desc = snip.get("description", "")
                if vid_id and title:
                    videos.append({"video_id": vid_id, "title": title, "description": desc,
                                   "published_at": it.get("contentDetails", {}).get("videoPublishedAt")})
                else:
                    tags_complete = False
            next_page = pl_res.get("nextPageToken")
            if not next_page:
                break
        videos = videos[:max_items]
        for start in range(0, len(videos), 50):
            group = videos[start:start + 50]
            details = youtube.videos().list(part="snippet,status", id=",".join(row["video_id"] for row in group)).execute()
            by_id = {item["id"]: item for item in details.get("items", [])}
            for row in group:
                detail = by_id.get(row["video_id"], {})
                row["public"] = detail.get("status", {}).get("privacyStatus") == "public"
                snippet = detail.get("snippet")
                if (not isinstance(snippet, dict) or snippet.get("channelId") != channel_id
                        or not isinstance(snippet.get("tags", []), list)
                        or not detail.get("status", {}).get("privacyStatus")):
                    tags_complete = False
                    continue
                row["reconciliation_tags"] = snippet.get("tags", [])
        if tags_complete:
            for row in videos:
                row["owner_tag_scan_complete"] = True
    except HttpError as e:
        if "quotaExceeded" in str(e) or "dailyLimitExceeded" in str(e):
            note_quota_exhausted(state, get_quota_reset_key(), "data_read")
            print("⏸️ [QUOTA-PAUSE] Google Cloud API quota exhausted; queue preserved pending a recheck or reset.")
        else:
            print(f"[WARN] Could not index channel videos: {e}")
    except Exception as e:
        print(f"[WARN] Could not index channel videos: {e}")
    return videos


def remember_static_matches(metadata, source_title):
    # A bounded priority hint for the existing static writer only.
    keys = detect_all_matching_playlists("", source_title=source_title)
    if "FANS_STADIUM" not in keys and fan_coverage(_playlist_text(metadata.get("title") or "")):
        keys.append("FANS_STADIUM")
    pinned = [k for k in keys if k in STATIC_PLAYLIST_IDS]
    if pinned:
        metadata["pending_static"] = {"keys": pinned, "attempts": 0}


def organize_existing_channel_videos(youtube, channel_videos: list, playlists_map: dict, state: dict, max_ops_per_run: int = 3):
    ops = 0
    assignments = state.setdefault("playlist_assignments", {})

    matches = [(vid, video_playlist_keys(vid, state)) for vid in channel_videos if vid.get("public")]
    fresh_categories = {key for key in playlists_map if PLAYLIST_DEFINITIONS.get(key, {}).get("minimum_public_videos")}
    def pending(video):
        return state.get("published_metadata", {}).get(video["video_id"], {}).get("pending_static", {})

    matches.sort(key=lambda entry: not any(
        key in fresh_categories and key not in assignments.get(entry[0]["video_id"], [])
        for key in entry[1]))
    attempted = {}
    # Leave at least one check for ordinary curation when multiple slots exist.
    for vid, current_matches in matches:
        if ops >= min(2, max_ops_per_run - 1) or state.get("quota_exhausted_date") == get_quota_reset_key():
            break
        hint = pending(vid)
        if not hint:
            continue
        vid_id = vid["video_id"]
        keys = [k for k in hint["keys"] if k in STATIC_PLAYLIST_IDS and k not in assignments.get(vid_id, [])]
        # A pre-upgrade hint may have been based only on a coach surname.
        if "TEAM_MELLI" in keys and "TEAM_MELLI" not in current_matches:
            keys.remove("TEAM_MELLI")
        if keys:
            attempted[vid_id] = keys
            hint["attempts"] += 1
            ops += add_video_to_playlists(youtube, vid_id, keys, playlists_map, state,
                                          max_checks=min(2, max_ops_per_run - 1) - ops)
        if set(keys).issubset(assignments.get(vid_id, [])) or hint["attempts"] >= 4:
            state["published_metadata"][vid_id].pop("pending_static")

    for vid, target_keys in matches:
        if ops >= max_ops_per_run or state.get("quota_exhausted_date") == get_quota_reset_key():
            break
        vid_id = vid["video_id"]
        current_keys = set(assignments.get(vid_id, []))
        missing_keys = [key for key in target_keys
                        if key in playlists_map and key not in current_keys and key not in attempted.get(vid_id, [])]
        if missing_keys:
            ops += add_video_to_playlists(youtube, vid_id, missing_keys, playlists_map, state,
                                          max_checks=max_ops_per_run - ops)


def curate_channel_playlists(youtube, state, channel_videos, *, max_new=2, max_ops=3):
    demand = playlist_demand(channel_videos, state)
    playlists = ensure_all_playlists(youtube, state, demand, max_new=max_new)
    organize_existing_channel_videos(youtube, channel_videos, playlists, state, max_ops_per_run=max_ops)
    save_state(state)
    for key, definition in PLAYLIST_DEFINITIONS.items():
        if "minimum_public_videos" in definition:
            print(f"[PLAYLIST-SUMMARY] {key}: {demand.get(key, 0)} public matches | "
                  f"{playlists.get(key) or 'waiting for enough videos'}")
    return playlists


def run_playlists_only():
    state = load_state()
    if not routine_maintenance_due(state, "static_archive", routine=False):
        return
    youtube = get_youtube_client()
    channel = youtube.channels().list(part="snippet", mine=True).execute()["items"][0]
    print(f"[PLAYLIST] Channel: https://www.youtube.com/channel/{channel['id']}")
    videos = fetch_channel_existing_videos(youtube, state, max_items=180)
    if not any(video.get("public") for video in videos):
        raise RuntimeError("Could not verify public channel videos")
    curate_channel_playlists(youtube, state, videos, max_new=4, max_ops=12)


def normalize_queue_item(item: dict) -> dict:
    if not isinstance(item, dict):
        return {}
    u = item.get("url") or item.get("page_url") or item.get("link") or ""
    mp4 = item.get("mp4_url") or item.get("video_url") or item.get("mp4") or ""
    title = item.get("title") or item.get("raw_title") or item.get("seo_title") or ""
    title = re.sub(r"\s*\|\s*خلاصه بازی\s*$", "", title).strip()
    poster = item.get("poster_url") or item.get("poster") or item.get("thumbnail") or ""
    is_short = bool(item.get("verified_is_short", item.get("is_short", False)))
    item["is_short"] = is_short
    vid_id = extract_numeric_id(u) or 0
    item["video_id"] = vid_id
    item["url"] = u
    item["mp4_url"] = mp4
    item["title"] = title
    item["poster_url"] = poster
    item["ai_score"] = safe_int(item.get("ai_score"), 6)
    item["site_views"] = safe_int(item.get("site_views"), 0)
    item["category"] = detect_primary_category(title, "", is_short=is_short)
    item.setdefault("source", "unknown")
    item.setdefault("source_url", u)
    item.setdefault("source_published_at", item.get("published_at"))
    item.setdefault("rights_status", "")
    item.setdefault("content_type", "short" if is_short else "video")
    item.setdefault("discovery_timestamp", time.time())
    item["attempt_count"] = safe_int(item.get("attempt_count"), 0) + 1
    return item


def safe_int(value, default=0):
    try:
        return int(value) if not isinstance(value, bool) else default
    except (TypeError, ValueError, OverflowError):
        return default


def deduplicate_and_balance_queue(
    queue: list,
    uploaded_urls: set,
    rejected_urls: set,
    seen_mp4s: set,
    known_norm_titles: set,
    max_site_id: int,
    policy: dict | None = None,
    now: datetime | None = None,
    priority_state: dict | None = None,
) -> list:
    main_items = []
    short_items = []
    held_items = []
    hold_enabled = programme_hold_enabled()
    now = now or datetime.now(timezone.utc)
    q_urls = set()
    q_mp4s = set()
    q_titles = set()
    purged = 0
    rejection_counts = {}

    def reject(reason: str):
        nonlocal purged
        purged += 1
        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    all_q_ids = [extract_numeric_id(it.get("url", "")) for it in queue if isinstance(it, dict)]
    highest_id = max([max_site_id, MIN_ABSOLUTE_VIDEO_ID] + all_q_ids)

    for raw_item in queue:
        item = normalize_queue_item(raw_item)
        u = item.get("url", "")
        mp4 = item.get("mp4_url", "")
        t = normalize_persian(item.get("title", "")).lower()
        vid_id = extract_numeric_id(u)

        if not u or not mp4 or not t:
            continue
        if item.get("rights_status") != "internal_authorized" or not is_trusted_source_url(item["source_url"]):
            reject("rights_status")
            continue
        if is_video_too_old(item.get("title", ""), published_at=item.get("source_published_at") or item.get("published_at")):
            reject("too_old")
            continue
        if item.get("source") == "telegram_shorts" or "t.me/" in u:
            reject("unsupported_source")
            continue
        if u in uploaded_urls or u in rejected_urls or u in q_urls or mp4 in seen_mp4s or mp4 in q_mp4s:
            continue
        programme = (item.get("programme_hold") or blocked_candidate_programme(item)) if hold_enabled else ""
        if programme:
            observed = _fresh_item_timestamp(item)
            if not observed or now - observed <= timedelta(hours=48):
                if not item.get("programme_hold"):
                    print(f"[PROGRAMME-HOLD] {programme}: candidate {vid_id or u.split('?')[0]}")
                item["programme_hold"] = programme
                item["learning_factor"] = 1
                held_items.append(item)
                q_urls.add(u)
            continue
        item.pop("programme_hold", None)
        if (not has_exact_owner_review(priority_state or {}, item)
                and is_duplicate_title(item.get("title", ""), known_norm_titles | q_titles,
                            defer_ambiguous=True)
                and not (priority_state and is_priority_item(item, priority_state, now))):
            continue

        if item.get("is_short"):
            if not is_strictly_domestic_short(item.get("title", ""), item.get("description", "")):
                reject("foreign_or_blacklisted_short")
                continue
        else:
            if is_video_too_old(item.get("title", ""), "", video_id=vid_id, max_site_id=highest_id):
                reject("old_video_id")
                continue
            if is_foreign_or_blacklisted(item.get("title", ""), item.get("description", "")):
                reject("foreign_or_blacklisted")
                continue

        q_urls.add(u)
        q_mp4s.add(mp4)
        q_titles.add(t)

        if item.get("is_short") or item.get("category") == "SHORTS":
            short_items.append(item)
        else:
            main_items.append(item)

    if purged > 0:
        print(f"🧹 [QUEUE-PURGE] Removed {purged} old, foreign, or duplicate items from queue.")
    state_rejection_counts = globals().get("_QUEUE_REJECTION_COUNTS")
    if isinstance(state_rejection_counts, dict):
        state_rejection_counts.clear()
        state_rejection_counts.update(rejection_counts)

    policy = policy or {}

    def sort_key(item):
        score, factor = ranking(item, policy, now)
        item["learning_factor"] = round(factor, 3)
        priority = bool(priority_state and is_priority_item(item, priority_state, now))
        fresh = timestamp(item.get("source_published_at") or item.get("published_at")
                          or item.get("source_first_seen_at")
                          or item.get("discovery_timestamp"))
        return (not priority, -fresh.timestamp() if priority and fresh else 0,
                -score, -item["ai_score"], -item["site_views"], -item["video_id"])

    main_items.sort(key=sort_key)
    short_items.sort(key=sort_key)

    # Burst match days can generate more highlights than the routine queue cap.
    # Keep every approved priority summary until it is handled or ages out.
    main_priority = [item for item in main_items
                     if priority_state and is_priority_item(item, priority_state, now)]
    short_priority = [item for item in short_items
                      if priority_state and is_priority_item(item, priority_state, now)]
    routine_main = main_items[len(main_priority):][:MAX_MAIN_QUEUE_SIZE]
    routine_short = short_items[len(short_priority):][:MAX_SHORTS_QUEUE_SIZE]
    return sorted(main_priority + short_priority, key=sort_key) + routine_main + routine_short + held_items


def call_ai_copyright_audit(title: str, desc: str) -> bool:
    if is_foreign_or_blacklisted(title, desc):
        return False
    audit_fn = getattr(ai_seo, "ai_free_copyright_audit", None)
    if audit_fn:
        try:
            sig = inspect.signature(audit_fn)
            if len(sig.parameters) >= 3:
                res = audit_fn(title, desc, "WEB")
            elif len(sig.parameters) == 2:
                res = audit_fn(title, desc)
            else:
                res = audit_fn(title)
            if isinstance(res, bool):
                return res
            if isinstance(res, dict):
                return bool(res.get("approved", True))
        except Exception:
            pass
    return True


def call_prepare_thumbnail(video_path: str, poster_url: str, output_path: str, *, measurement=None) -> str:
    fn = getattr(media_utils, "prepare_clean_thumbnail", None)
    if not fn:
        return None
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.keys())
        if len(params) >= 3:
            if "measurement" in params:
                return fn(video_path, poster_url, output_path, measurement=measurement)
            return fn(video_path, poster_url, output_path)
        elif len(params) == 2:
            return fn(poster_url, output_path)
        else:
            return fn(poster_url)
    except Exception as e:
        print(f"[THUMB-WARN] Thumbnail preparation fallback note: {e}")
        return None


def official_footballi_poster(candidate):
    if not telegram.source_id(candidate).startswith("footballi:"):
        return ""
    url = candidate.get("poster_url") or ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if parsed.scheme != "https" or parsed.netloc != host:
        return ""
    return url if host in {"footballi.net", "cdn.oddrun.ir"} or host.endswith(".footballi.net") else ""


def repair_official_thumbnail(video_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Provide the 11-character YouTube video ID.")
    published = load_state().get("published_metadata", {}).get(video_id, {})
    source = published.get("source_url")
    if not originals.source_key(source).startswith("footballi:") or published.get("format") != "main":
        raise ValueError("The video must be a recorded main upload from Footballi's website.")
    details = extract_video_page_details(source, allow_existing=True)
    poster = official_footballi_poster({**(details or {}), "source_url": source})
    if not poster:
        raise RuntimeError("The original Footballi page did not provide a trusted poster.")
    with tempfile.TemporaryDirectory(prefix="footballi-poster-") as work:
        path = call_prepare_thumbnail("", poster, os.path.join(work, "thumbnail.jpg"))
        if not path or not os.path.isfile(path):
            raise RuntimeError("Could not prepare the official poster.")
        get_youtube_client().thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(path, mimetype="image/jpeg"),
        ).execute()
    print(f"[THUMBNAIL] Official Footballi poster updated for YouTube video {video_id}.")


def call_generate_seo(title: str, desc: str, category: str, is_short: bool,
                      learning_context: str | None = None,
                      match_context: dict | None = None, *, description_source: str | None = None,
                      write_title: bool = False, rescue_title: bool = False, short_title_evidence=None,
                      description_title: str | None = None, preserve_description: bool = False,
                      fixed_title: str | None = None) -> dict:
    for fn_name in ["generate_seo_metadata", "ai_generate_seo_metadata", "build_seo_package"]:
        fn = getattr(ai_seo, fn_name, None)
        if fn:
            try:
                sig = inspect.signature(fn)
                if 'learning_context' in sig.parameters:
                    kwargs = {"learning_context": learning_context}
                    if "match_context" in sig.parameters:
                        kwargs["match_context"] = match_context
                    if "description_source" in sig.parameters:
                        kwargs["description_source"] = description_source
                    if "description_title" in sig.parameters:
                        kwargs["description_title"] = description_title
                    if "preserve_description" in sig.parameters:
                        kwargs["preserve_description"] = preserve_description
                    if "fixed_title" in sig.parameters:
                        kwargs["fixed_title"] = fixed_title
                    if "write_title" in sig.parameters:
                        kwargs["write_title"] = write_title
                    if "rescue_title" in sig.parameters:
                        kwargs["rescue_title"] = rescue_title
                    if "short_title_evidence" in sig.parameters:
                        kwargs["short_title_evidence"] = short_title_evidence
                    return fn(title, desc, category, is_short, **kwargs)
                if len(sig.parameters) >= 4:
                    return fn(title, desc, category, is_short)
                elif len(sig.parameters) == 3:
                    return fn(title, desc, category)
                else:
                    return fn(title, desc)
            except Exception:
                pass

    return ai_seo.source_seo_metadata(title, desc, category, is_short)


LARGE_MEDIA_HOSTS = {"footballi.net", "www.footballi.net", "cdn.oddrun.ir", "vod.cdnboks.com"}


def approved_large_media_retry(item, state):
    """Limit long transfers to retrying approved website videos with matching approval hashes."""
    key = telegram.source_id(item)
    if (not key.startswith("footballi:") or item.get("source") != "footballi_web"
            or item.get("is_short") or item.get("verified_is_short")):
        return None
    review = state.get("telegram_review", {}).get("items", {}).get(key, {})
    if preinsert_recovery.deferred(review):
        return None
    approval = review.get("approval", {})
    digest = str(approval.get("sha256") or "")
    if (review.get("status") != "approved" or review.get("preview")
            or telegram.approval_route(state, item) not in {"telegram_review", "manual_link", "trusted_show"}
            or approval.get("audio_rights_confirmed") is not True
            or approval.get("visual_rights_confirmed") is not True
            or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)
            or str(review.get("sha256") or "").lower() != digest.lower()):
        return None
    previously_rejected_after_download = (
        approval.get("route") == "telegram_review" and item.get("originals_decision") == "excluded_content"
        and item.get("category") == "VIDEO" and item.get("verified_is_short") is False
        and isinstance(item.get("duration_seconds"), (float, int)) and item["duration_seconds"] > 0
        and not originals.prohibited(item)
    )
    reviewed_large = (item.get("slow_review_transfer") is True and approval.get("route") == "telegram_review"
                      and item.get("long_review_attempt_at") and exact_source_retry_url(item))
    if not safe_int(item.get("download_failures")) and not previously_rejected_after_download and not reviewed_large:
        return None
    url = item.get("mp4_url") or ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc not in LARGE_MEDIA_HOSTS:
        return None
    return key, url


def download_candidate(top, path, state, deadline, *, max_seconds=105, exact_exception_url="",
                       review_download_failures=None, allow_slow_review=False):
    source_url = top.get("source_url") or top["url"]
    attempts = safe_int(top.get("download_failures"))
    needs_exact_raw = (official_instagram_short(top, top.get("is_short"), telegram.approval_route(state, top))
                       and instagram_caption_error(top) == "raw_caption_missing")
    candidates = ([exact_exception_url] if exact_exception_url else [top["mp4_url"], top.get("alternate_mp4_url")])
    pairs = {}
    was_muxed = originals.official_reel(top) and top.get("instagram_audio_muxed") is True
    if not exact_exception_url and originals.originals_only():
        if pair := instagram_audio.verified(top):
            pairs[pair["video_url"]] = pair
    if (not exact_exception_url and attempts and top.get("source") == "footballi_web" and is_trusted_source_url(source_url)
            and extract_numeric_id(source_url) and deadline - time.monotonic() > 120):
        review = state.get("telegram_review", {}).get("items", {}).get(telegram.source_id(top))
        refresh_options = {"allow_existing": True} if review and originals.originals_only() else {}
        fresh = extract_video_page_details(source_url, max_site_id=state.get("max_seen_video_id", 0),
                                           **refresh_options)
        if fresh:
            manual = telegram.approval_route(state, top) == "manual_link"
            programme = "" if manual else blocked_candidate_programme(fresh)
            if not manual and not programme and originals.originals_only():
                if telegram.owner_approval(telegram.source_id(top), review or {}):
                    programme = "excluded_programme" if originals.owner_programme_hold(fresh) else ""
                else:
                    programme = originals.prohibited(fresh)
            if programme:
                top["programme_hold"] = programme
                print(f"[PROGRAMME-HOLD] {programme}: refreshed source for candidate {top.get('video_id')}")
                return ""
            if fresh.get("exact_mp4") and telegram.source_id(fresh) == telegram.source_id(top):
                for field in ("source_website_title", "source_website_description", "source_website_og_description"):
                    if field in fresh and field not in top:
                        top[field] = fresh[field]
            candidates = [fresh["mp4_url"], fresh.get("alternate_mp4_url"), *candidates]
    elif (not exact_exception_url and review_download_failures is None
          and telegram.source_id(top).startswith("instagram:") and (attempts or needs_exact_raw)
          and deadline - time.monotonic() > 210):
        key = telegram.source_id(top)
        reel_url = f"https://www.instagram.com/reel/{key.split(':', 1)[1]}/"
        for fresh in fetch_instagram_reels(state, originals_review=True, refresh_url=reel_url):
            owner = (fresh.get("source_metadata") or {}).get("ownerUsername")
            if telegram.source_id(fresh) != key or str(owner).casefold() != "footballiapp":
                continue
            approved_owner = telegram.owner_approval(key, state.get("telegram_review", {}).get("items", {}).get(key, {}))
            hold = originals.review_prohibited(fresh) or (approved_owner and originals.owner_programme_hold(fresh))
            if originals.originals_only() and hold:
                if needs_exact_raw:
                    continue  # Keep the original approval/media; report missing raw text at publication.
                return ""
            top["source_metadata"] = fresh["source_metadata"]
            # Pair provenance is from the actual rendition row, not the
            # last URL seen. Retain an older pair only if its source/audio
            # identity still agrees with the selected candidate metadata.
            pairs.pop(fresh["mp4_url"], None)
            if originals.originals_only() and (pair := instagram_audio.verified(fresh)):
                pairs[pair["video_url"]] = pair
            instagram_cover.replace_from_refresh(top, fresh)
            if "instagram_raw_caption" in fresh and not isinstance(top.get("instagram_raw_caption"), str):
                top["instagram_raw_caption"] = fresh["instagram_raw_caption"]
            candidates.insert(0, fresh["mp4_url"])
            break
    for url in dict.fromkeys(filter(None, candidates)):
        failure_report = [] if review_download_failures is not None else None
        failure_options = {"failure_report": failure_report} if failure_report is not None else {}
        remaining = deadline - time.monotonic() - 75
        if remaining <= 0:
            break
        if url in state["seen_mp4s"] and url != exact_exception_url:
            continue
        pair = pairs.get(url)
        if pair and instagram_audio.verified({**top, "instagram_audio_pair":pair}, url):
            end = time.monotonic() + min(max_seconds, remaining)
            # The paired downloader emits sanitized HTTP/transport diagnostics
            # only when a failure report is requested. No additional network call.
            if failure_report is None:
                failure_report = []
            if not instagram_audio.download_track(url, path, end, instagram_audio.MAX_VIDEO,
                                                  failure_report=failure_report):
                if review_download_failures is not None:
                    review_download_failures.append(bool(failure_report and all(failure_report)))
                continue
            outcome = instagram_audio.recover_picture(path, pair, end)
            print(f"[IG-AUDIO-PAIR] {outcome}.")
            if outcome == "muxed":
                top["instagram_audio_pair"] = pair
                top["instagram_audio_muxed"] = True
            else:
                if was_muxed and outcome != "existing_audio":
                    continue  # Retry; do not terminally reject an approved muxed file.
                top["instagram_audio_pair"] = pair
                top.pop("instagram_audio_muxed", None)
            return url
        if allow_slow_review and url == exact_source_retry_url(top):
            # Speed, not file size, determines whether a review is slow.
            # The long worker still enforces the exact-source and 1 GiB limits.
            failure_options["review_size_range"] = (3_001, large_media.MAX_BYTES)
            failure_options["max_bytes"] = large_media.MAX_BYTES
        if media_utils.download_file(url, path, referer=source_url, max_seconds=min(max_seconds, remaining),
                                     **failure_options):
            if was_muxed and media_utils.inspect_audio_file(path)[0]:
                continue
            if originals.official_reel(top):
                top.pop("instagram_audio_pair", None)
                top.pop("instagram_audio_muxed", None)
            return url
        if review_download_failures is not None:
            review_download_failures.append(bool(failure_report and all(failure_report)))
    return ""


DIRECT_SOURCE_DOWNLOAD_FAILED = "دانلود فایل منبع انجام نشد. دوباره تلاش می‌شود."
EXACT_SOURCE_RETRY_SECONDS = 300


def exact_source_retry_url(candidate):
    """Only the verified MP4 for this official Footballi page can be retried."""
    source = candidate.get("source_url") or candidate.get("url")
    url = candidate.get("mp4_url") or ""
    if not candidate.get("exact_mp4") or not originals.source_key(source).startswith("footballi:"):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme == "https" and parts.netloc in LARGE_MEDIA_HOSTS and parts.path.lower().endswith(".mp4"):
        return url
    return ""


def media_throttled(item):
    return time.time() < item.get("media_retry_after", 0)


def defer_throttled_media(item, error):
    item["media_retry_after"] = error.until
    item["next_media_attempt"] = max(item.get("next_media_attempt") or 0, error.until)
    print("[LARGE-MEDIA] Source throttled transfer; respecting server backoff.")


def transfer_media(item, *args, **kwargs):
    try:
        return large_media.download(*args, **kwargs)
    except large_media.Throttled as error:
        defer_throttled_media(item, error)
        return "rate_limited"


def retry_exact_source(candidate, path, deadline):
    url = exact_source_retry_url(candidate)
    if not url or deadline - time.monotonic() < 150:
        return ""
    referer = candidate.get("source_url") or candidate["url"]
    if media_throttled(candidate):
        return ""
    try:
        representation = large_media.probe(url, referer)
    except large_media.Throttled as error:
        defer_throttled_media(candidate, error)
        return ""
    budget = min(EXACT_SOURCE_RETRY_SECONDS, deadline - time.monotonic() - 85)
    if budget <= 0:
        return ""
    video_id = candidate.get("video_id", "unknown")
    if representation and representation.size > large_media.MAX_BYTES:
        print(f"[MEDIA-RETRY] Video {video_id}: official file exceeds the 1 GiB transfer limit.")
        return ""
    if representation and representation.size >= large_media.MIN_BYTES:
        print(f"[MEDIA-RETRY] Video {video_id}: retrying the exact official file in ranges, up to {int(budget)}s.")
        result = transfer_media(candidate, url, referer, path, representation, max_seconds=budget)
        if result == "complete":
            return url
        print(f"[MEDIA-RETRY] Video {video_id}: range transfer stopped ({result}); incomplete file was not used.")
        return ""
    print(f"[MEDIA-RETRY] Video {video_id}: retrying the exact official file with a longer download window, up to {int(budget)}s.")
    return url if media_utils.download_file(url, path, referer=referer, max_seconds=budget,
                                           max_bytes=large_media.MAX_BYTES) else ""


def retain_media_retry(item, state, reason, *, priority=False):
    # Delay only this item, limiting repeated requests against broken source URLs.
    failures = safe_int(item.get("download_failures")) + 1
    item["download_failures"] = failures
    delay_minutes = 1 if priority else min(120, 20 * 2 ** min(failures - 1, 3))
    item["next_media_attempt"] = max(time.time() + delay_minutes * 60, item.get("media_retry_after", 0))
    delay_minutes = max(delay_minutes, math.ceil((item["next_media_attempt"] - time.time()) / 60))
    label = item.get("video_id") or item.get("source", "unknown")
    explanations = {
        "download_failed": "the source download failed",
        "review_download_failed": "the source download failed during review",
        "large_download_failed": "the large-file download failed",
    }
    print(f"[MEDIA-RETRY] Video {label}: {explanations.get(reason, reason.replace('_', ' '))}. "
          f"Kept in the queue; eligible to retry in {delay_minutes} min.")
    counts = state["last_run"]["media_retries"]
    counts[reason] = counts.get(reason, 0) + 1
    review = state.get("telegram_review", {}).get("items", {}).get(telegram.source_id(item))
    if review and review.get("request_message_id") and review["status"] == "approved":
        telegram.set_notice(review, "دریافت یا بررسی فایل موقتاً ناموفق بود. درخواست در صف می‌ماند.")
    save_state(state)


def platform_upload_block(state, quota_key):
    if state.get("quota_exhausted_date") == quota_key:
        return "YouTube API quota reached; awaiting recheck or midnight Pacific reset"
    if time.time() < float(state.get("upload_limit_cooldown_until", 0)):
        return "YouTube rejected uploads because of the channel limit"
    return ""


QUOTA_PROBE_INTERVAL = 2 * 3600
QUOTA_PROBE_MANUAL_INTERVAL = 5 * 60


def note_quota_exhausted(state, quota_key, origin):
    state["quota_exhausted_date"] = quota_key
    previous = state.get("quota_exhausted_origin") or {}
    # A read failure must not erase a known failed video insert: the upload
    # allowance may be exhausted separately from ordinary read requests.
    if previous.get("date") != quota_key or previous.get("kind") != "video_insert":
        state["quota_exhausted_origin"] = {"date": quota_key, "kind": origin}


def probe_youtube_quota(state, quota_key, *, force=False, now=None):
    """One read-only owner-channel probe per interval, never a dummy upload."""
    blocked = state.get("quota_exhausted_date") == quota_key
    if not (blocked or force) or telegram.preview_only():
        return None, False
    now = time.time() if now is None else now
    previous = state.get("youtube_quota_probe") or {}
    elapsed = now - float(previous.get("checked_at") or 0)
    interval = QUOTA_PROBE_MANUAL_INTERVAL if force else QUOTA_PROBE_INTERVAL
    if previous.get("date") == quota_key and 0 <= elapsed < interval:
        print(f"[QUOTA-PROBE] Recent check: {previous.get('status', 'unknown')}; next check in {math.ceil((interval-elapsed)/60)} min.")
        return None, False
    status = {"date": quota_key, "checked_at": now, "status": "checking"}
    state["youtube_quota_probe"] = status
    save_state(state)
    try:
        youtube = get_youtube_client()
        rows = youtube.channels().list(part="id", mine=True).execute(num_retries=0).get("items", [])
        if len(rows) != 1 or rows[0].get("id") != QUOTA_PROBE_CHANNEL_ID:
            status["status"] = "owner_channel_unverified"
            print(f"[QUOTA-PROBE] Owner channel could not be verified (returned {len(rows)} channels); no pause cleared.")
            return None, True
        origin = state.get("quota_exhausted_origin") or {}
        if blocked and origin.get("date") == quota_key and origin.get("kind") == "video_insert":
            status["status"] = "reads_available_upload_unverified"
            print("[QUOTA-PROBE] Reads available, but a prior video insert hit quota; upload pause retained.")
            return None, True
        if blocked:
            state["quota_exhausted_date"] = ""
            state.pop("quota_exhausted_origin", None)
        status["status"] = "read_available"
        print("[QUOTA-PROBE] Owner-channel read succeeded; ordinary publication gates may resume. Upload allowance is not proven.")
        return youtube, True
    except HttpError as exc:
        if any(reason in str(exc) for reason in ("quotaExceeded", "dailyLimitExceeded")):
            note_quota_exhausted(state, quota_key, "data_read")
            status["status"] = "quota_exhausted"
            print("[QUOTA-PROBE] API still reports quota exhaustion; queue remains paused.")
        else:
            status["status"] = f"http_{exc.resp.status}"
            print(f"[QUOTA-PROBE] HTTP {exc.resp.status}; no pause cleared.")
    except Exception as exc:
        status["status"] = "unavailable"
        print(f"[QUOTA-PROBE] Check unavailable ({type(exc).__name__}); no pause cleared.")
    finally:
        save_state(state)
    return None, True


def routine_maintenance_due(state, task, *, routine, now=None):
    """Keep delayed analytics and archive sweeps out of repeated upload runs."""
    if state.get("quota_exhausted_date") == get_quota_reset_key():
        print(f"[MAINTENANCE] {task}: YouTube API quota exhausted; deferred until reset.")
        return False
    if not routine:
        return True
    now = time.time() if now is None else now
    records = state.setdefault("routine_maintenance", {})
    last = records.get(task, {})
    try:
        elapsed = now - float(last.get("attempt_at", 0))
    except (TypeError, ValueError):
        elapsed = 4 * 3600
    interval = 4 * 3600 if last.get("complete") else 3600
    if 0 <= elapsed < interval:
        print(f"[MAINTENANCE] {task}: recent run; skipped redundant sweep.")
        return False
    records[task] = {"attempt_at": now, "complete": False}
    return True


def note_maintenance_quota(state, exc):
    if isinstance(exc, HttpError) and any(reason in str(exc) for reason in ("quotaExceeded", "dailyLimitExceeded")):
        # Analytics API has a different quota from Data API; only pause
        # uploads if the failing request is known to be a Data API call.
        uri = getattr(exc, "uri", "") or ""
        if "/youtube/v3/" in uri:
            note_quota_exhausted(state, get_quota_reset_key(), "data_read")
        return True
    return False


def queued_programme_hold(item, route):
    if route == "manual_link" or not programme_hold_enabled():
        return False
    hold = item.get("programme_hold")
    return (hold and (hold != "excluded_content" or route != "telegram_review")) or blocked_candidate_programme(item)


def has_exact_owner_review(state, candidate):
    source = telegram.source_id(candidate)
    review = state.get("telegram_review", {}).get("items", {}).get(source, {})
    return review.get("status") == "approved" and bool(telegram.owner_approval(source, review))


def skip_queue_duplicate(state, candidate, review, kind):
    print(f"♻️ [SKIP-DUPLICATE] {kind}: {candidate['title']}")
    if review and review["status"] == "approved":
        review.update(status="duplicate", duplicate_kind=kind)
        notices = {
            "source": "انتشار انجام نشد: همین منبع قبلاً منتشر شده است.",
            "file": "انتشار انجام نشد: لینک فایل قبلاً در ربات ثبت شده است.",
            "hash": "انتشار انجام نشد: همین فایل قبلاً منتشر شده یا نتیجهٔ آپلود آن هنوز مشخص نیست.",
            "title": "انتشار انجام نشد: عنوان مشابه پیدا شد و تفاوت مسابقه احراز نشد.",
        }
        telegram.set_notice(review, notices[kind])
    state["pending_queue"].remove(candidate)


def process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls, seen_mp4s,
                  media_directory, deadline, *, priority_only, trusted_only=False, prefetched=None, source_filter=None):
    if telegram.preview_only() or platform_upload_block(state, quota_key):
        return
    video_file = os.path.join(media_directory, "video.mp4")
    thumb_file = os.path.join(media_directory, "thumbnail.jpg")
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    counts = daily_publishing_counts(state, now)
    uploaded_sources = {originals.source_key(url) for url in uploaded_urls} - {""}
    strict = originals.originals_only()
    queue = [item for item in state["pending_queue"]
             if (priority_only if strict else is_priority_item(item, state, now) == priority_only)]
    if not strict and not trusted_only:
        forced = [item for item in state["pending_queue"] if telegram.force_approved_url(state, item)]
        queue = ([item for item in queue if item not in forced] if not priority_only else
                 [*forced, *(item for item in queue if item not in forced)])
    if source_filter is not None:
        queue = [item for item in queue if telegram.source_id(item) in source_filter]
    if prefetched:
        queue = [item for item in queue if approved_large_media_retry(item, state) == prefetched]
    if trusted_only:
        queue = [item for item in queue if telegram.approval_route(state, item) == "trusted_show"]
    if strict:
        review_items = state.get("telegram_review", {}).get("items", {})
        queue.sort(key=lambda item: (
            not telegram.force_approved_url(state, item),
            telegram.approval_route(state, item) != "trusted_show",
            not review_items.get(telegram.source_id(item), {}).get("request_message_id"),
            not footballi_show(item),
        ))
    if not priority_only and not strict:
        def format_order(item):
            fmt = "short" if item["is_short"] else "main"
            return counts[fmt] / ROUTINE_QUEUE_WEIGHTS[fmt], last_routine_timestamp(state, fmt)
        queue.sort(key=format_order)

    for top in queue:
        source = telegram.source_id(top)
        review_items = state.get("telegram_review", {}).get("items", {})
        review_item = review_items.get(source)
        if preinsert_recovery.deferred(review_item):
            continue
        if review_item and review_item.get("status") in {"published", "upload_uncertain"}:
            continue
        route = telegram.approval_route(state, top)
        if queued_programme_hold(top, route):
            continue
        if deadline - time.monotonic() < MIN_TIME_TO_START_CANDIDATE:
            print("[BUDGET] Leaving remaining candidates for the next half-hour run.")
            break

        priority_context = priority_item_context(top, state, datetime.now(ZoneInfo("Asia/Tehran")))
        priority_item = bool(priority_context)
        exact_owner_review = has_exact_owner_review(state, top)
        exception_url = telegram.force_approved_url(state, top)
        duplicate_kind = None
        if source in uploaded_sources or top["url"] in uploaded_urls:
            duplicate_kind = "source"
        elif (top["mp4_url"] in state.get("uploaded_mp4s", [])
              or (top["mp4_url"] in seen_mp4s and not exception_url)):
            duplicate_kind = "file"
        elif (not exact_owner_review and not exception_url and route != "trusted_show"
              and (not priority_item or route == "manual_link")
              and is_duplicate_title(top["title"], known_norm_titles,
                                     review_fixture=match_title_review.ai_confirms_different_fixture)):
            duplicate_kind = "title"
        if duplicate_kind:
            skip_queue_duplicate(state, top, review_item, duplicate_kind)
            continue
        if top.get("instagram_title_hold") and source.startswith("instagram:"):
            if (not telegram.approved_instagram_editorial_title(source, review_item or {})
                    and not automatic_instagram_title(top, review_item, held=True)
                    and not missing_reel_fact(top, review_item, held=True)
                    and not full_reel_attempt_key(top, review_item, held=True)):
                telegram.request_instagram_title(top, review_item or {})
                continue
        if official_instagram_short(top, top.get("verified_is_short") is True, route):
            reason = instagram_caption_error(top)
            if reason and reason != "raw_caption_missing":
                if top.get("instagram_caption_hold") != reason:
                    hold_instagram_caption(state, top, review_item, reason)
                continue
            if reason == "raw_caption_missing" and time.time() < float(top.get("instagram_caption_retry_at") or 0):
                continue
        tehran_now = datetime.now(ZoneInfo("Asia/Tehran"))
        cat_check = "SHORTS" if top.get("is_short") else top.get("category", "VIDEO")
        priority_context = priority_item_context(top, state, tehran_now)
        priority_item = bool(priority_context)
        next_attempt = timestamp(top.get("next_media_attempt"))
        if media_throttled(top) or (next_attempt and datetime.now(timezone.utc) < next_attempt and not priority_item):
            continue
        blocked = publication_block(top, cat_check, state, policy, tehran_now)
        # A website clip with unverified dimensions may turn out to be a Short.
        may_be_short = top.get("source") == "footballi_web" and "verified_is_short" not in top
        if blocked and may_be_short and not publication_block(top, "SHORTS", state, policy, tehran_now):
            blocked = ""
        if blocked:
            print(f"[TIMING] {cat_check}: {blocked}")
            if blocked == "Analytics preferred time":
                state["last_run"]["learning"]["timing_deferred"] = cat_check
            continue

        if not route and top.get("is_short"):
            if not is_strictly_domestic_short(top["title"], top.get("description", "")):
                print(f"🚫 [SHORT-REJECT] Blocked non-domestic Short before upload: {top['title']}")
                state["pending_queue"].remove(top)
                state["rejected_urls"].append(top["url"])
                continue
        elif not route:
            if not call_ai_copyright_audit(top["title"], top.get("description", "")):
                print(f"🚫 [AI-AUDIT-REJECT] Blocked unsafe video before upload: {top['title']}")
                state["pending_queue"].remove(top)
                state["rejected_urls"].append(top["url"])
                if review_item and review_item["status"] == "approved":
                    review_item["status"] = "rights_rejected"
                    telegram.set_notice(review_item, "فایل از بررسی کپی‌رایت اولیه عبور نکرد.")
                continue

        if not prefetched and os.getenv("FOOTBALLI_LARGE_MEDIA_STAGE") == "true":
            if approved_large_media_retry(top, state):
                try:
                    representation = large_media.probe(top["mp4_url"], top.get("source_url") or top["url"])
                except large_media.Throttled as error:
                    defer_throttled_media(top, error)
                    continue
                if representation and representation.size >= large_media.MIN_BYTES:
                    print("[LARGE-MEDIA] Approved retry left for the separate transfer stage.")
                    continue
        download_options = {"exact_exception_url": exception_url} if exception_url else {}
        if prefetched:
            downloaded_url = prefetched[1]
        elif (route == "manual_link" and safe_int(top.get("download_failures"))
              and exact_source_retry_url(top)):
            downloaded_url = retry_exact_source(top, video_file, deadline)
        else:
            downloaded_url = download_candidate(top, video_file, state, deadline, **download_options)
        if (not downloaded_url and not media_throttled(top) and not top.get("programme_hold") and priority_item
                and deadline - time.monotonic() > 150):
            top["download_failures"] = max(1, safe_int(top.get("download_failures")))
            print(f"[PRIORITY-RETRY] Refreshing source page for {top.get('video_id', 'candidate')}.")
            downloaded_url = download_candidate(top, video_file, state, deadline, **download_options)
        if not downloaded_url:
            if top.get("programme_hold"):
                continue
            retain_media_retry(top, state, "download_failed", priority=priority_item)
            continue

        if review_item and review_item["status"] == "approved" and not review_item["preview"]:
            try:
                digest = originals.file_sha256(video_file)
            except OSError:
                retain_media_retry(top, state, "file_unreadable", priority=priority_item)
                continue
            if digest != review_item["sha256"]:
                review_item["status"] = "file_changed"
                top["mp4_url"] = downloaded_url
                telegram.set_notice(review_item, "فایل منبع تغییر کرده است. نسخهٔ تازه دوباره بررسی می‌شود.")
                save_state(state)
                continue

            if exact_owner_review:
                # The verified file, not its title, is the identity here.
                # Also guard against a source refresh resolving to a known file.
                if (downloaded_url in state.get("uploaded_mp4s", [])
                        or (downloaded_url in seen_mp4s and downloaded_url != exception_url)):
                    skip_queue_duplicate(state, top, review_item, "file")
                    continue
                if any(key != source and previous.get("status") in {"published", "upload_uncertain"}
                       and str(previous.get("sha256") or "").lower() == digest
                       for key, previous in review_items.items()):
                    skip_queue_duplicate(state, top, review_item, "hash")
                    continue
                if not exception_url and known_norm_titles and is_duplicate_title(top["title"], known_norm_titles):
                    print(f"[DUPLICATE-CHECK] {source}: title similarity alone did not block the verified owner-reviewed file.")

        w, h, dur = get_exact_video_dimensions(video_file)
        if w <= 0 or h <= 0 or not math.isfinite(dur) or dur <= 0:
            retain_media_retry(top, state, "video_probe_failed", priority=priority_item)
            continue
        top["mp4_url"] = downloaded_url
        top.pop("next_media_attempt", None)
        if not prefetched:
            top.pop("download_failures", None)

        is_short = h >= w and dur <= 180
        top["verified_is_short"] = is_short
        top["is_short"] = is_short
        if prefetched and is_short:
            print("[LARGE-MEDIA] Verified as a Short; leaving it to the regular queue.")
            continue
        if not route and is_short and not is_strictly_domestic_short(top["title"], top.get("description", "")):
            state["pending_queue"].remove(top)
            state["rejected_urls"].append(top["url"])
            continue
        actual_category = detect_primary_category(top["title"], top.get("description", ""), is_short=is_short)
        if not is_short and route == "trusted_show":
            actual_category = review_item["programme"]
        if priority_context:
            top.update(priority_context)
        tehran_now = datetime.now(ZoneInfo("Asia/Tehran"))
        if publication_block(top, actual_category, state, policy, tehran_now, is_short=is_short):
            print(f"[TIMING] Verified {actual_category}: format is currently ineligible.")
            continue

        reason = ""
        if not exception_url and ((is_short and w < MIN_SHORTS_WIDTH_PX)
                                  or (not is_short and h < MIN_HORIZONTAL_HEIGHT_PX)):
            reason = "resolution_under_720p"
        elif not exception_url and not is_short and dur < MIN_HORIZONTAL_DURATION_SECONDS:
            reason = "horizontal_under_two_minutes"
        elif is_short or priority_only or strict or exception_url:
            audio_issue, peak = media_utils.inspect_audio_file(video_file)
            if audio_issue == "audio_probe_failed":
                retain_media_retry(top, state, audio_issue, priority=priority_item)
                continue
            if audio_issue:
                if exception_url and audio_issue in {"missing_audio", "silent_audio"}:
                    print("[AUDIO] The file has no audible track; the owner explicitly requested this exact file.")
                else:
                    reason = audio_issue
            else:
                print(f"[AUDIO] Decoded audio peak: {peak:.1f} dBFS")

        if reason:
            print(f"[MEDIA-REJECT] {reason}: {top['title']} ({w}x{h}, {dur:.0f}s)")
            state["pending_queue"].remove(top)
            state["rejected_urls"].append(top["url"])
            state["seen_mp4s"].append(top["mp4_url"])
            seen_mp4s.add(top["mp4_url"])
            rejected = state["last_run"]["rejected_by_reason"]
            rejected[reason] = rejected.get(reason, 0) + 1
            if review_item and review_item["status"] == "approved":
                review_item["status"] = "media_rejected"
                telegram.set_notice(review_item, f"فایل شرایط انتشار را ندارد. علت: {reason}")
                if reason in telegram.FORCEABLE_MEDIA_REASONS and route == "manual_link" and not exception_url:
                    review_item["media_rejected_url"] = downloaded_url
                    telegram.set_notice(review_item, telegram.MEDIA_REJECTION_PREFIX + reason + (
                        "\nبرای استثنای همین فایل، این فرمان را بفرست:\n/force "
                        + (top.get("source_url") or top["url"])))
            continue
        if exception_url:
            print(f"[MEDIA] Video {top.get('video_id', 'unknown')}: owner requested this exact file; optional selection filters were skipped.")
        if deadline - time.monotonic() < 60:
            print("[BUDGET] Video verified; deferring upload to allow a safe checkpoint.")
            break

        save_state(state)
        top["duration_seconds"] = round(dur, 3)
        published = publish_candidate(
            youtube, state, policy, quota_key, top, actual_category, is_short,
            priority_only and not strict, video_file, thumb_file, tehran_now, deadline
        )
        if not published:
            if top.get("instagram_title_hold") or top.get("instagram_caption_hold") or top.get("website_title_hold") or top.get("programme_hold") or (strict and top.get("originals_decision") != "approved"):
                continue
            break  # The platform-wide limit applies to every candidate.
        uploaded_urls.add(top["url"])
        if source := telegram.source_id(top):
            uploaded_sources.add(source)
        seen_mp4s.add(top["mp4_url"])
        known_norm_titles.add(normalize_persian(top["title"]).lower())
        if platform_upload_block(state, quota_key) or not priority_only:
            break  # One routine publication per scheduled run.

    save_state(state)


def publish_candidate(youtube, state, policy, quota_key, candidate, cat, is_short,
                      priority_summary, video_file, thumb_file, tehran_now, deadline):
    if telegram.preview_only():
        return False
    tehran_now = tehran_now or datetime.now(ZoneInfo("Asia/Tehran"))
    source_id = telegram.source_id(candidate)
    review_item = telegram.review_state(state)["items"].get(source_id)
    if review_item and not review_item["preview"]:
        if review_item["status"] != "approved":
            return False
    approval_card = (review_item if review_item and review_item["status"] == "approved"
                     and not review_item["preview"] else None)
    fmt = "short" if is_short else "main"
    priority_class = candidate.get("priority_class") or ("summary" if priority_summary else "")
    route = telegram.approval_route(state, candidate)
    approved_instagram = bool(approval_card and route == "telegram_review" and source_id.startswith("instagram:"))
    exact_instagram = bool(approved_instagram and official_instagram_short(candidate, is_short, route))
    owner_title = telegram.approved_instagram_editorial_title(source_id, approval_card or {}) if exact_instagram else ""
    recovered_title = (automatic_instagram_title(candidate, approval_card, held=bool(candidate.get("instagram_title_hold")))
                       if exact_instagram and not owner_title else "")
    recovery_fact = draft = ""
    full_caption_draft = False
    if exact_instagram:
        if reason := instagram_caption_error(candidate):
            hold_instagram_caption(state, candidate, approval_card, reason)
            return False
        candidate.pop("instagram_caption_hold", None)
        candidate.pop("instagram_caption_retry_at", None)
        if not (owner_title or recovered_title) and not footballi_show(candidate):
            recovery_fact = source_packaging.reel_followup_fact(
                candidate["instagram_raw_caption"], publication_source_title(candidate))
            if recovery_fact:
                recovered_title = recovery_fact
        if (not (owner_title or recovered_title) and not footballi_show(candidate)
                and source_packaging.speaker_quote_title(publication_source_title(candidate),
                                                        candidate["instagram_raw_caption"]) == ""):
            candidate["instagram_title_hold"] = True
            approval_card["instagram_title_required"] = True
        if candidate.get("instagram_title_hold") and not (owner_title or recovered_title):
            # Recompute after any media refresh. Never trust an old Telegram offer.
            recovery_fact = missing_reel_fact(candidate, approval_card, held=True)
            if not recovery_fact and not full_reel_attempt_key(candidate, approval_card, held=True):
                telegram.request_instagram_title(candidate, approval_card)
                return False
            recovered_title = recovery_fact
    title_category = approval_card.get("programme", cat) if approval_card else cat
    website_long = is_website_long(candidate, is_short)
    website_title = website_description = ""
    website_episode = False
    subject_first = False
    if website_long:
        original_title = candidate.get("source_website_title") or publication_source_title(candidate)
        editorial = candidate.get("source_website_description") or candidate.get("source_editorial_description") or ""
        # Identify episodes from the official page, never from a generated title or a mention.
        subject = source_packaging.trusted_episode_subject(original_title)
        trusted_show = route == "trusted_show" and title_category == "POSHTE_KHAT"
        same_page = originals.source_key(candidate.get("url") or candidate.get("source_url")) == source_id
        other_shows = {"VIDEOCAST", "FOOTBALL_BARTAR", "SHABHAYE_FOOTBALLI"}
        subject_first = (same_page and (trusted_show or candidate.get("exact_mp4") is True)
                         and title_category not in other_shows
                         and source_packaging.meaningful_source_headline(subject)
                         and (source_packaging.poshte_khat_episode(original_title)
                              or detect_primary_category(subject) not in other_shows))
        title_input = original_title
        if subject_first and not source_packaging.website_title_valid(
                source_packaging.canonicalize_poshte_khat(original_title, programme=True)):
            # Collapse repeated branding before the source length check can drop a section.
            title_input = source_packaging.subject_first_episode_title(original_title)
        website_title = source_packaging.website_source_title(title_input, editorial, title_category,
            programme_brand=footballi_show(candidate) == "POSHTE_KHAT")
        if subject_first and website_title == POSHTE_KHAT_TITLE:
            # A section-boundary fallback must never leave just the programme name.
            website_title = ""
        if not website_title:
            candidate["website_title_hold"] = True
            print("[TITLE] Website title deferred: no safe specific source title.")
            if approval_card:
                telegram.set_notice(approval_card, "عنوان اصلی برای یوتیوب معتبر نیست و عنوان کوتاهِ مستند در دسترس نیست.")
            save_state(state)
            return False
        candidate.pop("website_title_hold", None)
        website_episode = source_packaging.poshte_khat_episode(original_title)
        if website_episode:
            website_title = source_packaging.episode_title(website_title)
        website_description = website_copy(candidate, website_title, original_title,
            programme_brand=title_category == "POSHTE_KHAT")
    if website_long:
        # Owner-selected source copy supersedes both packaging pilots on this route only.
        trial = trial_arm = arm = None
        roster = ()
    else:
        trial_category = cat if cat == title_category and not footballi_show(candidate) else ""
        trial, roster, trial_arm = packaging_pilot.trial_assignment(
            state, source_id, is_short=is_short, priority_class=priority_class,
            route=route, category=trial_category,
        )
        arm = None if trial_arm else packaging_pilot.assignment(
            source_id, is_short=is_short, priority_class=priority_class, route=route, today=tehran_now.date(),
        )
    if priority_summary or originals.originals_only():
        style, explore = "direct", False
    else:
        style, explore = title_choice(candidate, policy, fmt, tehran_now)
    match_context = None
    if candidate.get("fixture_id"):
        match_context = {
            "fixture_id": candidate.get("fixture_id"),
            "home_team": candidate.get("home_team"),
            "away_team": candidate.get("away_team"),
            "competition": candidate.get("competition"),
            "kickoff_at": candidate.get("kickoff_at"),
        }
    source_title, source_description = publication_source_title(candidate), candidate.get("description") or ""
    if exact_instagram:
        source_description = candidate["instagram_raw_caption"]
    repaired_headline = False
    if website_long:
        source_title = website_title
    elif exact_instagram:
        lead = source_packaging.instagram_caption_headline(source_description)
        if (not source_packaging.meaningful_source_headline(source_title)
                or source_packaging.generic_instagram_title(source_title)
                or (len(source_title) == 95 and lead.startswith(source_title) and len(lead) > len(source_title))):
            source_title = lead or source_title
        clean_headline = source_packaging.recover_source_headline(source_title, source_description, instagram=True)
        repaired_headline = clean_headline != source_title
        source_title = clean_headline
    elif approved_instagram or route == "trusted_show" or source_id.startswith("footballi:"):
        clean_headline = recovered_publication_title(candidate)
        repaired_headline = clean_headline != source_title
        source_title = clean_headline
    short_topic = short_narrative = ""
    short_title_evidence = None
    short_editorial = (is_short and approved_instagram and not footballi_show(candidate)
                       and not source_packaging.programme_label(source_title, title_category))
    fitted_source = source_packaging.fit_headline(source_title, title_category)
    short_rescue = (short_editorial and not (source_packaging.specific_instagram_title(fitted_source)
                     if exact_instagram else source_packaging.usable_source_headline(fitted_source)))
    if short_editorial:
        evidence_topic, short_narrative, authoring = short_caption_packaging(candidate)
        if short_rescue:
            short_topic = evidence_topic
            short_title_evidence = authoring if authoring and (short_topic or short_narrative) else None
            print(f"[SHORT-SOURCE] title_tier={authoring.get('tier', 'none')} "
                  f"narrative={'verified' if short_narrative else 'unavailable'}")
            if short_topic:
                source_title = short_topic
                repaired_headline = True
    fallback = packaging_pilot.build_metadata(None, source_title, source_description, title_category) if arm else None
    if not fallback:
        arm = None
    editorial_description = (candidate.get("source_editorial_description")
                             if candidate.get("exact_mp4") and source_id.startswith("footballi:") else None)
    description_source = None
    manual_primary = False
    if route == "manual_link" and candidate.get("exact_mp4") and source_id.startswith("footballi:"):
        _, primary_headline, primary_options = source_packaging.description_evidence(
            publication_source_title(candidate), editorial_description or source_description)
        manual_primary = source_packaging.primary_description_statement(primary_headline, primary_options)
    if not exact_instagram and not trial_arm and (route != "manual_link" or manual_primary):
        if candidate.get("exact_mp4") and source_id.startswith("footballi:"):
            description_source = editorial_description or source_description
        elif approved_instagram:
            reaction_context = (source_packaging.instagram_reaction_context(source_title, source_description)
                                if repaired_headline else "")
            description_source = (source_description if source_packaging.attributed_caption_prose(publication_source_title(candidate), source_description) else
                                  (source_description if short_rescue and short_narrative else "") or reaction_context
                                  or source_packaging.instagram_editorial_context(source_title, source_description)
                                  or source_description)
    if website_long:
        description_source = None if website_description else (editorial_description or source_packaging.website_og_prose(source_description))
    if owner_title or recovered_title:
        selected_title = owner_title or recovered_title
        seo = ai_seo.source_seo_metadata(selected_title, source_description, cat, is_short) or {
            "title": selected_title, "description": "", "tags": ["فوتبالی", "Footballi"]}
    elif exact_instagram and ((candidate.get("instagram_title_hold") and
            source_packaging.attributed_reel_body(candidate["instagram_raw_caption"])) or (
            short_rescue and not source_packaging.specific_instagram_title(short_topic))):
        # The model can only choose among verified alternatives; an artificial
        # topic label provides no safe final title and does not warrant a call.
        seo = ai_seo.source_seo_metadata(source_title, source_description, cat, is_short) or {
            "title": source_title, "description": "", "tags": ["فوتبالی", "Footballi"]}
    elif website_description:
        seo = {"title": website_title, "description": "", "tags": ["فوتبالی", "Footballi"]}
    elif arm == "treatment":
        seo = ai_seo.generate_seo_metadata(source_title, source_description, title_category, False,
                                           packaging_arm=arm, description_source=description_source,
                                           rescue_title=repaired_headline,
                                           description_title=publication_source_title(candidate)) or fallback
    else:
        seo_category = title_category
        if seo_category != "POSHTE_KHAT" and footballi_show(candidate) == "POSHTE_KHAT":
            seo_category = "POSHTE_KHAT"
        seo = call_generate_seo(source_title, editorial_description or source_description, seo_category, is_short,
                                learning_context=style, match_context=match_context,
                                description_source=description_source, write_title=approved_instagram,
                                rescue_title=repaired_headline, short_title_evidence=short_title_evidence,
                                description_title=(candidate.get("source_website_title") or publication_source_title(candidate)) if website_long else publication_source_title(candidate),
                                preserve_description=exact_instagram,
                                fixed_title=website_title if website_long else None)
    source_url = candidate.get("source_url") or candidate.get("url")
    marker = f"Footballi ID: {approval_card['button_id']}" if approval_card else ""
    long_source_fallback = (not is_short and source_id.startswith(("footballi:", "instagram:"))
                            and route in {"telegram_review", "trusted_show", "manual_link"})
    # Only an explicitly approved exact website Short with a canonical
    # source link may deliberately omit the editorial body.
    allow_link_only = bool(is_short and approval_card and route == "telegram_review"
                           and candidate.get("exact_mp4") and source_id.startswith("footballi:")
                           and source_url and description_source is not None)
    description_options = {"description_source": description_source} if description_source is not None else {}
    if website_long:
        description_options.update(website_long=True, website_title=website_title,
                                   website_description=website_description,
                                   reconciliation_tag=instagram_reconciliation_tag(approval_card) if approval_card else "")
    if exact_instagram:
        description_options.update(exact_caption=candidate["instagram_raw_caption"],
                                   reconciliation_tag=instagram_reconciliation_tag(approval_card))
    if allow_link_only:
        description_options["allow_link_only"] = True
    if short_topic:
        description_options["short_topic"] = short_topic
    if short_narrative:
        description_options["short_narrative"] = short_narrative
    description_trace = {}
    metadata = format_publish_metadata(
        seo, candidate, title_category, source_url, marker, long_source_fallback=long_source_fallback,
        description_trace=description_trace, visible_short=is_short,
        **description_options,
    )
    if not exact_instagram and description_options and seo.get("description_draft") and (
            originals.prohibited(candidate, metadata)
            or blocked_candidate_programme(candidate, metadata["description"])):
        # Keep the existing title and keyword choices when a draft fails policy.
        metadata = format_publish_metadata(
            {**seo, "description_draft": ""}, candidate, title_category, source_url, marker, **description_options,
            long_source_fallback=long_source_fallback,
            description_trace=description_trace,
        )
    verify_required = originals.originals_only() or bool(approval_card)
    if verify_required:
        approvals = telegram.approvals_for(state)
        approved = approvals.get(source_id, {})
        if originals.owner_review(approved) and originals.prohibited(candidate, metadata):
            source_seo = ai_seo.source_seo_metadata(source_title, source_description, cat, is_short)
            if source_seo:
                seo = {**source_seo, "packaging_outcome": "vetted_source_fallback"}
                # Retain source disclosures when the source itself triggered the policy.
                source_conflict = originals.prohibited(candidate)
                metadata = format_publish_metadata(
                    seo, candidate, title_category, source_url, marker,
                    description_source=description_source if website_long else None if source_conflict else description_source,
                    long_source_fallback=long_source_fallback and not source_conflict,
                    description_trace=description_trace, short_topic=short_topic,
                    short_narrative="" if source_conflict else short_narrative,
                    allow_link_only=allow_link_only and not source_conflict, visible_short=is_short,
                    **({"website_long": True, "website_title": website_title, "website_description": website_description,
                        "reconciliation_tag": instagram_reconciliation_tag(approval_card)} if website_long else {}),
                    **({"exact_caption": candidate["instagram_raw_caption"],
                        "reconciliation_tag": instagram_reconciliation_tag(approval_card)} if exact_instagram else {}),
                )
                print("[ORIGINALS] Using source metadata for an explicit owner-approved upload.")
        if owner_title or recovered_title:
            metadata["title"] = source_packaging.canonicalize_poshte_khat(owner_title or recovered_title,
                programme=title_category == "POSHTE_KHAT")
        elif exact_instagram and not source_packaging.specific_instagram_title(metadata["title"]):
            for supported in (short_topic, source_title):
                if source_packaging.specific_instagram_title(supported):
                    metadata["title"] = source_packaging.canonicalize_poshte_khat(supported,
                        programme=title_category == "POSHTE_KHAT")
                    break
        if (exact_instagram and not owner_title and not recovered_title
                and not source_packaging.specific_instagram_title(metadata["title"])):
            recovery_fact = missing_reel_fact(candidate, approval_card, held=False)
            if recovery_fact:
                metadata["title"] = recovery_fact
    if subject_first:
        # Keep the original inputs to prose and hashtag selection. Verify the exact outgoing title.
        website_title = source_packaging.subject_first_episode_title(website_title)
        metadata["title"] = source_packaging.subject_first_episode_title(metadata["title"])
        if not website_episode:
            website_episode = True
            metadata["description"] = source_packaging.episode_intro(metadata["description"])
    if verify_required:
        decision = originals.verify_upload(candidate, video_file, metadata, approvals)
        if recovery_fact and decision == "approved":
            # Only spend after the exact bytes, rights and source have passed.
            result = {}
            if deadline - time.monotonic() >= 30:
                result = ai_seo.generate_seo_metadata(
                    recovery_fact, candidate["instagram_raw_caption"], cat, True,
                    preserve_description=True, reel_recovery=True) or {}
            draft = source_packaging.validated_reel_draft(result.get("title"), recovery_fact)
            recovered_title = draft or recovery_fact
            if recovered_title != metadata["title"]:
                metadata = {**metadata, "title": recovered_title}
                decision = originals.verify_upload(candidate, video_file, metadata, approvals)
        if (decision == "approved" and exact_instagram and not (owner_title or recovered_title)
                and (candidate.get("instagram_title_hold")
                     or not source_packaging.specific_instagram_title(metadata["title"]))):
            attempt = full_reel_attempt_key(candidate, approval_card, held=bool(candidate.get("instagram_title_hold")))
            if attempt and deadline - time.monotonic() < 30:
                candidate["instagram_title_hold"] = True
                approval_card["instagram_title_required"] = True
                print("[TITLE] Full-caption AI deferred to next run (time budget).")
                save_state(state)
                return False
            if attempt:
                # Persist attempt before provider calls to bound cost across normal retries.
                candidate["full_reel_attempt_key"] = attempt
                save_state(state)
                authored = ai_seo.author_full_reel_title(candidate["instagram_raw_caption"])
                if authored:
                    metadata = {**metadata, "title": authored}
                    recovered_title = authored
                    full_caption_draft = True
                    decision = originals.verify_upload(candidate, video_file, metadata, approvals)
                else:
                    print("[TITLE] Full-caption AI draft unavailable or unsupported.")
                    # Independently derive a factual neutral report, never
                    # publish the unsupported model output.
                    fallback = source_packaging.neutral_reel_report_headline(candidate["instagram_raw_caption"])
                    if fallback:
                        metadata = {**metadata, "title": fallback}
                        recovered_title = fallback
                        decision = originals.verify_upload(candidate, video_file, metadata, approvals)
                        print("[TITLE] Full-caption neutral source fallback.")
        candidate["originals_decision"] = decision
        if decision != "approved":
            fields = (originals.exclusion_fields(candidate, metadata, video_file, decision)
                      if decision in originals.ARCHIVED_REASONS else "")
            detail = f" | inputs={fields}" if fields else ""
            print(f"[ORIGINALS] skipped {source_id} | {decision}{detail}")
            rejections = state.setdefault("last_run", {}).setdefault("rejected_by_reason", {})
            rejections[decision] = rejections.get(decision, 0) + 1
            if approval_card:
                changed = decision == "file_hash_mismatch"
                if changed:
                    approval_card["status"] = "file_changed"
                telegram.set_notice(approval_card, (
                    "فایل منبع تغییر کرده است. نسخهٔ تازه دوباره بررسی می‌شود." if changed
                    else f"انتشار متوقف شد. نتیجهٔ بررسی نهایی: {decision}"
                ))
            save_state(state)
            return False

    final_title, final_desc, final_tags = metadata["title"], metadata["description"], metadata["tags"]
    programme = ("" if route == "manual_link" else
                 blocked_candidate_programme(candidate, video_file, final_title, final_desc, final_tags))
    if programme:
        candidate["programme_hold"] = programme
        if approval_card:
            telegram.set_notice(approval_card, "انتشار متوقف شد. متادیتای نهایی مشمول فیلتر برنامه‌هاست.")
        print(f"[PROGRAMME-HOLD] {programme}: skipped before upload ({candidate.get('video_id', 'candidate')})")
        save_state(state)
        return False

    baseline_title = final_title
    variant = trial_outcome = "baseline"
    if not (owner_title or recovered_title) and trial == packaging_pilot.TITLE_PILOT_VERSION and trial_arm == "treatment":
        proposal = packaging_pilot.source_title_variant(source_title)
        trial_outcome = "no_safe_source_title"
        if proposal:
            proposed, variant = proposal
            proposed = source_packaging.canonicalize_poshte_khat(proposed, programme=title_category == "POSHTE_KHAT")
            trial_outcome = "same_as_control"
            if proposed != baseline_title:
                proposed_metadata = {"title": proposed, "description": final_desc, "tags": final_tags}
                if (originals.prohibited(candidate, proposed_metadata)
                        or blocked_candidate_programme(candidate, proposed)):
                    trial_outcome = "safety_fallback"
                else:
                    final_title = proposed
                    trial_outcome = "applied"

    if not exact_instagram and trial == packaging_pilot.DESCRIPTION_PILOT_VERSION and trial_arm == "treatment":
        context, trial_outcome = packaging_pilot.source_description_variant(final_title, source_title, source_description)
        if context and source_packaging.contains_headline_filler(context):
            context, trial_outcome = "", "safety_fallback"
        if context:
            variant = "source_context"
            proposed = format_source_description(context, source_url) + "\n\n" + marker
            proposed = source_packaging.canonicalize_poshte_khat(proposed, programme=title_category == "POSHTE_KHAT")
            proposed_metadata = {"title": final_title, "description": proposed, "tags": final_tags}
            # A different position for the reconciliation marker is not an editorial variant.
            if ([line for line in proposed.splitlines() if line and line != marker]
                    == [line for line in final_desc.splitlines() if line and line != marker]):
                trial_outcome = "same_as_control"
            elif (len(proposed) > 4900 or originals.prohibited(candidate, proposed_metadata)
                  or blocked_candidate_programme(candidate, proposed)):
                trial_outcome = "safety_fallback"
            else:
                final_desc = proposed
                trial_outcome = "applied"
                description_trace["basis"] = "trial_source_context"

    programme_brand = title_category == "POSHTE_KHAT" or footballi_show(candidate) == "POSHTE_KHAT"
    final_title = source_packaging.canonicalize_poshte_khat(final_title, programme=programme_brand)
    # The plain website episode intro has already passed verification.
    if not exact_instagram and not website_episode:
        final_desc = source_packaging.canonicalize_poshte_khat(final_desc, programme=programme_brand)
    link_only = (allow_link_only and description_trace.get("basis") == "source_link_only"
                 and marker in final_desc.splitlines()
                 and final_desc.splitlines()[-1:] == [format_source_description("", source_url)])
    if website_long and not website_description and description_trace.get("basis") == "source_link_only":
        # No defensible sentence. Accept only the bot's compact hashtag line
        # and the canonical same-source credit. The hidden reconciliation tag
        # is checked independently below.
        lines = final_desc.splitlines()
        link_only = (len(lines) == 3 and lines[1] == ""
                     and re.fullmatch(r"#فوتبالی(?: #[\w\u200c]+){0,3}", lines[0]) is not None
                     and lines[2] == format_source_description("", website_canonical_link(candidate)))
    if exact_instagram and (not source_packaging.specific_instagram_title(final_title)
                            or (candidate.get("instagram_title_hold") and not (owner_title or recovered_title))):
        candidate["instagram_title_hold"] = True
        approval_card["instagram_title_required"] = True
        telegram.request_instagram_title(candidate, approval_card)
        print("[TITLE] Exact Instagram Short deferred | reason=editorial_title_required")
        save_state(state)
        return False
    candidate.pop("instagram_title_hold", None)
    if website_episode and website_description:
        website_description = source_packaging.episode_intro(website_description)
    if ((not website_long and (not source_packaging.readable_headline(final_title)
            or source_packaging.clipped_source_prefix(final_title, source_title)))
            or (website_long and (final_title != website_title or not source_packaging.website_title_valid(final_title)
                                 or (website_description and final_desc != website_description)
                                 or (approval_card and instagram_reconciliation_tag(approval_card) not in final_tags)))
            or (not exact_instagram and ((POSHTE_KHAT_TITLE in final_desc and len(final_desc) > 5000) or
                (not link_only and not source_packaging.has_description_prose(final_desc))))
            or (exact_instagram and (final_desc != candidate["instagram_raw_caption"]
                                     or instagram_reconciliation_tag(approval_card) not in final_tags))):
        print(f"[UPLOAD] Deferred {source_id}: incomplete metadata.")
        if approval_card:
            telegram.set_notice(approval_card, "انتشار تا آماده شدن عنوان و توضیح کامل به تعویق افتاد.")
        save_state(state)
        return False

    source_published = timestamp(candidate.get("source_published_at") or candidate.get("published_at"))
    thumb_measurement = {"source": "not_applicable" if is_short else "unknown",
                         "outcome": "not_applicable" if is_short else "pending"}
    cover_requested = exact_instagram and bool(instagram_cover.verified(candidate))
    if exact_instagram:
        thumb_measurement.update(source="instagram_original" if cover_requested else "youtube_default",
                                 outcome="pending" if cover_requested else "missing_or_unverified_cover")
    measurement = {
        "category": cat,
        "format": fmt,
        "source_published_at": source_published.isoformat() if source_published else None,
        "duration_seconds": candidate.get("duration_seconds"),
        "packaging_prompt_version": (packaging_pilot.TREATMENT_VERSION if arm == "treatment"
                                     else packaging_pilot.CONTROL_VERSION),
        "packaging_experiment": packaging_pilot.PILOT_VERSION if arm else None,
        "packaging_arm": arm,
        "packaging_outcome": seo.get("packaging_outcome"),
        "thumbnail": thumb_measurement,
    }

    if trial_arm:
        measurement.update(
            packaging_experiment=trial,
            packaging_arm=trial_arm,
            packaging_prompt_version=trial if trial_outcome == "applied" else packaging_pilot.CONTROL_VERSION,
            packaging_variant=variant,
            packaging_outcome=trial_outcome,
        )
        _, state_key = packaging_pilot.PILOT_SETTINGS[trial]
        state.setdefault(state_key, list(roster))

    print(f"[DESCRIPTION] basis={description_trace.get('basis', 'existing')} "
          f"contract={source_packaging.DESCRIPTION_PROMPT_VERSION}")
    if website_long:
        reason = "preserved" if final_title == original_title else "source_safe_fallback"
        print(f"[TITLE] basis=website_source_title reason={reason}")
    elif full_caption_draft:
        print("[TITLE] basis=full_caption_ai_verified")
    elif recovered_title and not recovery_fact:
        print("[TITLE] basis=official_caption_recovery")
    elif recovery_fact:
        print("[TITLE] basis=validated_draft" if draft else "[TITLE] basis=caption_fallback")
    elif not source_packaging.usable_source_headline(final_title):
        print("[TITLE] basis=generic_fallback reason=no_safe_complete_source_title")
    elif short_topic:
        print(f"[TITLE] basis=source_{short_title_evidence.get('tier', 'topic')} reason=no_safe_complete_headline")
    elif repaired_headline:
        print("[TITLE] basis=recovered_source_title")
    print(f"[UPLOAD] Publishing {cat} ({'priority' if priority_summary else fmt} | Score: {candidate.get('ai_score', 6)}/10): {final_title}")

    title_style = None if final_title != baseline_title else seo.get("title_style")
    try:
        body = {
            "snippet": {
                "title": final_title,
                "description": final_desc,
                "tags": final_tags,
                "categoryId": "17",
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
            },
        }
        media = MediaFileUpload(video_file, chunksize=32 * 1024 * 1024, resumable=True, mimetype="video/mp4")
        if approval_card:
            prior_card = approval_card.copy()
            candidate["pending_publication_measurement"] = measurement
            approval_card["status"] = "upload_uncertain"
            if exact_instagram:
                approval_card["upload_reconciliation"] = INSTAGRAM_TAG_RECONCILIATION
            elif website_long:
                approval_card["upload_reconciliation"] = WEBSITE_TAG_RECONCILIATION
            else:
                approval_card.pop("upload_reconciliation", None)
            telegram.set_notice(approval_card, "در حال تطبیق نتیجهٔ آپلود با کانال یوتیوب.")
            try:
                telegram.checkpoint(state, save_state)
            except Exception:
                # This boundary is strictly before insert. Never restore approval
                # on an exception from insert, next_chunk or response handling.
                approval_card.clear()
                approval_card.update(prior_card)
                candidate.pop("pending_publication_measurement", None)
                telegram.set_notice(approval_card, "ذخیره وضعیت انجام نشد. آپلود شروع نشده و تأیید برای تلاش بعدی محفوظ است.")
                print("[CHECKPOINT] Upload not started. Approval retained for the next run.")
                raise
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            status, response = req.next_chunk(num_retries=3)
            if status:
                print(f"⬆️ [UPLOADING] {int(status.progress() * 100)}% complete...")

        vid_id = response["id"]
        new_upload_playlists.record_confirmed_upload(
            state, vid_id, candidate.get("source_website_title") or source_title,
            candidate.get("source_editorial_description") or candidate.get("source_website_description"),
            programme=route == "trusted_show" or bool(footballi_show(candidate)),
            trusted_source=website_long or official_instagram_short(candidate, is_short, route)
            or (is_trusted_source_url(source_url) and urlsplit(source_url).hostname in {"footballi.net", "www.footballi.net"}),
        )
        if approval_card:
            telegram.mark_published(approval_card, vid_id, is_short=is_short)
        if route:
            counters = state["last_run"].setdefault("publication_routes", {})
            counters[route] = counters.get(route, 0) + 1
        print(f"✅ [SUCCESS] Uploaded Video ID: {vid_id}")

        state["pending_queue"].remove(candidate)
        state["uploaded_urls"].append(candidate["url"])
        state["seen_mp4s"].append(candidate["mp4_url"])
        state["uploaded_titles"].append(final_title)
        state["seen_raw_titles"].append(candidate["title"])
        state.setdefault("published_metadata", {})[vid_id] = {
            **measurement,
            "title": final_title,
            "priority_summary": priority_class == "summary",
            "priority_class": priority_class,
            "priority_reason": candidate.get("priority_reason"),
            "fixture_id": candidate.get("fixture_id"),
            "fixture_relation": candidate.get("fixture_relation"),
            "priority_until": candidate.get("priority_until"),
            "home_team": candidate.get("home_team"),
            "away_team": candidate.get("away_team"),
            "competition": candidate.get("competition"),
            "kickoff_at": candidate.get("kickoff_at"),
            "rights_audit": candidate.get("rights_audit", "approved"),
            "source": candidate.get("source"),
            "source_url": source_url,
            "rights_status": candidate.get("rights_status"),
            "originals_decision": candidate.get("originals_decision") if originals.originals_only() else None,
            "publication_route": route or None,
            "published_at": (response.get("snippet") or {}).get("publishedAt")
                            or datetime.now(timezone.utc).isoformat(),
            "title_style": title_style,
            "title_experiment": explore and title_style == style,
            "learning_revision": policy["revision"],
            "topic": topic_for(candidate["title"]),
            "source_title": candidate["title"],
        }
        remember_static_matches(state["published_metadata"][vid_id], candidate.get("source_website_title") or candidate["title"])
        if cover_requested and not instagram_cover.schedule(state, vid_id, candidate, approval_card):
            thumb_measurement.update(source="youtube_default", outcome="cover_not_scheduled")
        tehran_now = datetime.now(ZoneInfo("Asia/Tehran"))
        day = tehran_now.date().isoformat()
        if state["daily_uploads"].get("date") != day:
            state["daily_uploads"] = {"date": day, "count": 0}
        state["daily_uploads"]["count"] += 1
        if not priority_class:
            state["last_short_upload_timestamp" if is_short else "last_upload_timestamp"] = tehran_now.timestamp()
        upload_key = f"priority_{priority_class}" if priority_class else fmt
        state["last_run"]["uploads"].setdefault(upload_key, 0)
        state["last_run"]["uploads"][upload_key] += 1
        if not is_short:
            state["last_run"].setdefault("end_screen_video_ids", []).append(vid_id)
            print(f"[END-SCREEN] Add Best for viewer and Subscribe in Studio: "
                  f"https://studio.youtube.com/video/{vid_id}/editor")
        # Late owner approvals move directly from originals_waiting into the
        # publish queue without ranking. Learning telemetry must not prevent
        # persisting a confirmed upload or continuing with the next candidate.
        factor = candidate.get("learning_factor")
        if type(factor) not in (int, float) or not 0.8 <= factor <= 1.2:
            factor = 1.0
        state["last_run"].setdefault("learning", {}).update(
            title_style=title_style, selected_factor=factor,
            published_tehran=tehran_now.strftime("%H:%M"))
        state["upload_limit_cooldown_until"] = 0
        state.pop("upload_limit_rejections", None)
        save_state(state)

        thumb_to_use = None
        if not is_short and deadline - time.monotonic() >= 35:
            poster = (official_footballi_poster(candidate) if originals.originals_only()
                      else candidate.get("poster_url", ""))
            thumb_to_use = call_prepare_thumbnail(video_file, poster, thumb_file, measurement=thumb_measurement)
            thumb_measurement.update(source="youtube_default", outcome="preparation_failed")
        elif not is_short:
            thumb_measurement.update(source="youtube_default", outcome="deadline")
        if thumb_to_use and os.path.exists(thumb_to_use):
            try:
                youtube.thumbnails().set(
                    videoId=vid_id,
                    media_body=MediaFileUpload(thumb_to_use, mimetype="image/jpeg"),
                ).execute(num_retries=int(deadline - time.monotonic() >= 15))
                thumb_measurement.update(source=thumb_measurement.get("attempted_source", "unknown"),
                                         outcome="attached")
                print("🖼️ [THUMBNAIL] Custom thumbnail attached to video.")
            except Exception as te:
                thumb_measurement["outcome"] = "attachment_failed"
                print(f"[THUMB-WARN] Could not attach custom thumbnail: {te}")
        if not is_short:
            save_state(state)

        matched_playlists = detect_all_matching_playlists(
            baseline_title, is_short=is_short, source_title=candidate.get("source_website_title") or candidate["title"]
        )
        if deadline - time.monotonic() >= 20:
            add_video_to_playlists(youtube, vid_id, matched_playlists, state.get("playlists", {}), state)

        print(f"[DONE] Uploaded: 1 | Remaining in Queue: {len(state['pending_queue'])}")
        return True

    except HttpError as e:
        err_str = str(e)
        print(f" YouTube API Upload error: {e}")
        if "uploadLimitExceeded" in err_str:
            if approval_card:
                approval_card["status"] = "approved"
                telegram.set_notice(approval_card, "به سقف آپلود یوتیوب رسیدیم. بعداً دوباره تلاش می‌شود.")
            rejections = safe_int(state.get("upload_limit_rejections")) + 1
            state["upload_limit_rejections"] = rejections
            retry_minutes = 60 if rejections == 1 else 120
            state["upload_limit_cooldown_until"] = time.time() + retry_minutes * 60
            print(f"[QUOTA-SHIELD] YouTube channel limit; retry in {retry_minutes} minutes.")
            save_state(state)
            return False
        elif "quotaExceeded" in err_str or "dailyLimitExceeded" in err_str:
            if approval_card:
                approval_card["status"] = "approved"
                telegram.set_notice(approval_card, "سهمیهٔ یوتیوب تمام شده است. بعد از بازنشانی دوباره تلاش می‌شود.")
            note_quota_exhausted(state, quota_key, "video_insert")
            print("⏸️ [QUOTA-GUARD] Video insertion quota reached; queue preserved until reset.")
            save_state(state)
            return False
        else:
            print("[UPLOAD-WARN] Retaining candidate after API failure for retry.")
            save_state(state)
            raise
    except Exception:
        save_state(state)
        raise


def reconcile_telegram_uploads(state, channel_videos):
    items = telegram.review_state(state)["items"]
    for key, record in items.items():
        if record["status"] != "upload_uncertain":
            continue
        mode = record.get("upload_reconciliation")
        if mode in {INSTAGRAM_TAG_RECONCILIATION, WEBSITE_TAG_RECONCILIATION}:
            marker = instagram_reconciliation_tag(record)
            # Never infer from the title or public caption; do not reconcile
            # when the authenticated channel tag index is incomplete.
            matches = ([row for row in channel_videos
                        if marker in row.get("reconciliation_tags", [])]
                       if channel_videos and all(row.get("owner_tag_scan_complete") for row in channel_videos) else [])
        elif mode is None:
            marker = f"Footballi ID: {record['button_id']}"
            matches = [row for row in channel_videos if row.get("public")
                       and marker in row.get("description", "").splitlines()]
        else:
            matches = []
        if len(matches) != 1 or not matches[0].get("public"):
            telegram.set_notice(record, "نتیجهٔ آپلود هنوز مشخص نیست. برای جلوگیری از تکرار، آپلود دوباره انجام نمی‌شود.")
            continue
        row = matches[0]
        # Only an actual format measured before insert authorizes the long
        # video receipt. Do not infer from the source URL or an old card.
        pending_item = next((item for item in state["pending_queue"]
                             if telegram.source_id(item) == key), None)
        pending_format = ((pending_item or {}).get("pending_publication_measurement") or {}).get("format")
        is_short = False if pending_format == "main" else True if pending_format == "short" else None
        telegram.mark_published(record, row["video_id"], is_short=is_short)
        for item in state["pending_queue"]:
            if telegram.source_id(item) == key:
                state["uploaded_urls"].append(item["url"])
                state["seen_mp4s"].append(item["mp4_url"])
                state["uploaded_titles"].append(row["title"])
                state["seen_raw_titles"].append(item["title"])
                state["published_metadata"].setdefault(row["video_id"], {
                    "title": row["title"], "source": item.get("source"),
                    "source_url": item.get("source_url") or item["url"],
                    "source_title": item["title"], "originals_decision": "approved",
                    "category": detect_primary_category(item["title"], is_short=item.get("is_short", False)),
                    "format": "short" if item.get("is_short") else "main",
                    **item.get("pending_publication_measurement", {}),
                    "published_at": row.get("published_at"),
                })
                remember_static_matches(state["published_metadata"][row["video_id"]],
                                        item.get("source_website_title") or item["title"])
                # A unique owner-tag match resolves the same pending upload.
                # Never enqueue from a public description marker alone.
                if ((mode == WEBSITE_TAG_RECONCILIATION and is_short is False and is_website_long(item, False))
                        or (mode == INSTAGRAM_TAG_RECONCILIATION and is_short is True
                            and official_instagram_short(item, True, "telegram_review"))):
                    new_upload_playlists.record_confirmed_upload(
                        state, row["video_id"], item.get("source_website_title") or publication_source_title(item),
                        item.get("source_editorial_description") or item.get("source_website_description"), trusted_source=True,
                        programme=bool(footballi_show(item) or record.get("programme") in {"VIDEOCAST", "POSHTE_KHAT"}))
                measurement = item.get("pending_publication_measurement", {}).get("thumbnail", {})
                if (mode == INSTAGRAM_TAG_RECONCILIATION and measurement.get("source") == "instagram_original"
                        and measurement.get("outcome") == "pending" and instagram_cover.verified(item)):
                    state["published_metadata"][row["video_id"]]["publication_route"] = "telegram_review"
                    instagram_cover.schedule(state, row["video_id"], item, record)
                break
        state["pending_queue"] = [item for item in state["pending_queue"] if telegram.source_id(item) != key]


INSTAGRAM_LINK_MAX_ATTEMPTS = 3
INSTAGRAM_LINK_EXPIRY = 48 * 3600


def prepare_telegram_link_requests(reviewer, state, media_directory, deadline, *, instagram_only=False):
    """Bind authenticated publishing requests to the actual bytes before queue admission."""
    review = telegram.review_state(state)
    requests = review.get("link_requests", {})
    prepared = []
    extended_used = False
    instagram_used = False
    path = os.path.join(media_directory, "telegram-request.mp4")
    for key, request in list(requests.items()):
        if telegram.preview_only() or deadline - time.monotonic() < 210:
            break
        reel_review = request.get("instagram_review") is True and key.startswith("instagram:")
        if instagram_only and not reel_review:
            continue
        old = review["items"].get(key)
        if reel_review:
            now = time.time()
            received = request.setdefault("received_at", now)
            attempts = safe_int(request.get("attempts"))
            receipt = str(request["message_id"])
            receipts = review.setdefault("receipts", {})
            if (old or any(originals.source_key(url) == key for url in
                           state.get("uploaded_urls", []) + state.get("rejected_urls", []))
                    or any(telegram.source_id(item) == key and item.get("instagram_private_review_required")
                           for item in state.get("originals_waiting", []) + state.get("pending_queue", []))):
                requests.pop(key)
                receipts[receipt] = "این ریل قبلاً ثبت یا بررسی شده است."
                continue
            if state.get("originals_exclusions", {}).get(key) == "excluded_programme":
                requests.pop(key)
                receipts[receipt] = "این برنامه برای بررسی انتشار در دسترس نیست."
                continue
            if now >= received + INSTAGRAM_LINK_EXPIRY or (
                    attempts >= INSTAGRAM_LINK_MAX_ATTEMPTS and now >= request.get("retry_at", 0)):
                requests.pop(key)
                receipts[receipt] = "مهلت دریافت ریل تمام شد؛ اگر هنوز نیاز است، لینک را دوباره بفرست."
                print("[INSTAGRAM] Direct review request expired or exhausted its attempts.")
                continue
            if instagram_used or request.get("retry_at", 0) > now:
                continue
            health = state.get("instagram_discovery", {})
            if health.get("provider_block") and health.get("retry_at", 0) > now:
                print("[INSTAGRAM] Direct review request retained during provider backoff.")
                continue
            instagram_used = True
            # Checkpoint the attempt before any paid request. Leave the original
            # authenticated receipt in place until a result can be committed.
            request["attempts"] = attempts + 1
            request["retry_at"] = now + (2 ** attempts) * 3600
            telegram.checkpoint(state, save_state)
            fetch_status = {}
            results = fetch_instagram_reels(state, originals_review=True, refresh_url=request["url"],
                                            fetch_status=fetch_status)
            for fresh in results:
                if (telegram.source_id(fresh) != key or not originals.official_reel(fresh)
                        or originals.review_prohibited(fresh) or not fresh.get("mp4_url")
                        or fresh["mp4_url"] in state.get("seen_mp4s", [])):
                    continue
                published = timestamp(fresh.get("source_published_at") or fresh.get("published_at"))
                if not published or not 0 <= time.time() - published.timestamp() <= 48 * 3600:
                    continue
                existing = next((item for item in state.get("originals_waiting", [])
                                 if telegram.source_id(item) == key), {})
                # Do not reset the autonomous audio attempt counter.
                fresh["instagram_audio_refresh_attempts"] = safe_int(existing.get("instagram_audio_refresh_attempts"))
                instagram_cover.replace_from_refresh(fresh, fresh)
                fresh["instagram_private_review_required"] = True
                fresh["instagram_review_request_message_id"] = request["message_id"]
                fresh["originals_decision"] = "editorial_approval_missing"
                if state.get("originals_exclusions", {}).get(key) == "excluded_content":
                    state["originals_exclusions"].pop(key)
                prepared.append(fresh)
                requests.pop(key)
                receipts[receipt] = "ریل رسمی در صف بررسی فایل قرار گرفت؛ انتشار خودکار انجام نمی‌شود."
                break
            else:
                outcome = fetch_status.get("outcome", "unavailable")
                if results or outcome == "complete":
                    requests.pop(key)
                    receipts[receipt] = "ریل رسمی واجد شرایط برای بررسی پیدا نشد."
                    print("[INSTAGRAM] Direct review fetch completed without an eligible Reel.")
                elif request["attempts"] >= INSTAGRAM_LINK_MAX_ATTEMPTS:
                    requests.pop(key)
                    receipts[receipt] = "دریافت ریل پس از چند تلاش ممکن نشد؛ اگر هنوز نیاز است، لینک را دوباره بفرست."
                    print(f"[INSTAGRAM] Direct review attempts exhausted: {outcome}.")
                else:
                    print(f"[INSTAGRAM] Direct review request retained: {outcome}.")
            continue
        if request.get("retry_at", 0) > time.time():
            continue
        force = request.get("force") is True
        requested_digest = request.get("force_sha256") if force else None
        if force and any(originals.source_key(url) == key for url in state.get("uploaded_urls", [])):
            review.setdefault("receipts", {})[str(request["message_id"])] = "این ویدیو قبلاً منتشر شده است."
            requests.pop(key)
            continue
        if force and (not telegram.force_can_request(key, old)
                      or ((old or {}).get("status") == "media_rejected" and not requested_digest)
                      or (requested_digest and (not old or not telegram.prior_manual_media_rejection(key, old)
                                                or requested_digest != old["sha256"]))):
            review.setdefault("receipts", {})[str(request["message_id"])] = (
                "استثنا منقضی شده و فایل دوباره باید بررسی شود."
            )
            requests.pop(key)
            continue
        if not force and old and not old["preview"] and not telegram.link_request_can_reopen(old):
            review.setdefault("receipts", {})[str(request["message_id"])] = (
                old.get("result") or "این ویدیو قبلاً بررسی شده است."
            )
            requests.pop(key)
            continue
        url = request["url"]
        details = extract_video_page_details(url, allow_existing=True)
        reason = ""
        if not details:
            reason = "صفحه یا فایل منبع فعلاً در دسترس نیست. دوباره تلاش می‌شود."
        elif telegram.source_id(details) != key or not (details.get("title") and details.get("mp4_url")):
            reason = "اطلاعات منبع کامل نیست. دوباره تلاش می‌شود."
        elif force and (not details.get("exact_mp4")
                                   or (old and old.get("media_rejected_url")
                                       and details["mp4_url"] != old["media_rejected_url"])
                                   or state.get("seen_mp4s", []).count(details["mp4_url"]) > int(bool(requested_digest))
                                   or details["mp4_url"] in state.get("uploaded_mp4s", [])):
            review.setdefault("receipts", {})[str(request["message_id"])] = (
                "فایل رسمی قبلی تأیید نشد یا قبلاً ثبت شده است. این استثنا اعمال نشد."
            )
            requests.pop(key)
            continue
        else:
            category = detect_primary_category(details["title"])
            candidate = {**details, "source": "footballi_web", "source_url": url,
                         "category": category, "is_short": False, "learning_factor": 1}
            options = {"exact_exception_url": candidate["mp4_url"]} if force else {}
            extended = (request.get("source_download_failed") is True
                        or request.get("last_reason") == DIRECT_SOURCE_DOWNLOAD_FAILED)
            extended = extended and bool(exact_source_retry_url(candidate))
            if extended and extended_used:
                continue
            if extended:
                extended_used = True
                downloaded = retry_exact_source(candidate, path, deadline)
                if media_throttled(candidate):
                    request["retry_at"] = candidate["media_retry_after"]
            else:
                downloaded = download_candidate(candidate, path, state, deadline, **options)
            if not downloaded:
                request["source_download_failed"] = True
                reason = DIRECT_SOURCE_DOWNLOAD_FAILED
            else:
                candidate["mp4_url"] = downloaded
                try:
                    digest = originals.file_sha256(path)
                except OSError:
                    reason = "بررسی فایل ممکن نبود. دوباره تلاش می‌شود."
                else:
                    width, height, seconds = get_exact_video_dimensions(path)
                    if force and ((requested_digest and digest != requested_digest)
                                       or downloaded != details["mp4_url"]
                                       or not (width > 0 and height > 0 and math.isfinite(seconds) and seconds > 0)):
                        review.setdefault("receipts", {})[str(request["message_id"])] = (
                            "فایل با نسخهٔ قبلی یکی نیست یا شرایط این استثنا را ندارد؛ منتشر نشد."
                        )
                        requests.pop(key)
                        continue
                    card = telegram.prepare_card(
                        candidate, format_upload_title(candidate["title"], candidate, category),
                        (width, height, seconds, height >= width and seconds <= 180), digest,
                        ("The reviewer requested a one-file exception to optional publishing filters."
                         if force else "The reviewer supplied the exact official source link."),
                        previous=old,
                    )
                    card["request_message_id"] = request["message_id"]
                    reviewer.record_decision(card, "a")
                    if force:
                        card["approval"]["force"] = {
                            "url": downloaded, "sha256": digest, "retry_rejected_file": bool(requested_digest),
                        }
                    card.pop("notice", None)
                    review["items"][key] = card
                    if extended:
                        # Keep the existing approved large-media stage available for upload.
                        candidate["download_failures"] = 1
                    prepared.append(candidate)
                    requests.pop(key)
        if reason and request.get("last_reason") != reason:
            review.setdefault("receipts", {})[str(request["message_id"])] = reason
            request["last_reason"] = reason
        if key in requests:
            request["retry_at"] = max(time.time() + 25 * 60, request.get("retry_at", 0))
    return prepared


def can_recheck_exact_review(candidate, record, now):
    """Retry recent ambiguous website reviews without reopening real decisions."""
    if (record or candidate.get("source") != "footballi_web"
            or candidate.get("originals_decision") != "editorial_approval_missing"
            or originals.review_prohibited(candidate)
            or candidate.get("telegram_screening") not in {"quality_or_format_rejected", "exact_media_recheck"}
            or candidate.get("telegram_screening_version") == 3
            or not candidate.get("alternate_mp4_url")
            or candidate.get("alternate_mp4_url") == candidate.get("mp4_url")
            or not originals.editorial_review_topic(candidate)):
        return False
    seen = timestamp(candidate.get("source_first_seen_at") or candidate.get("discovered_at"))
    return bool(seen and 0 <= now - seen.timestamp() <= 48 * 3600)


INSTAGRAM_AUDIO_RETRY_REASONS = {"missing_audio", "silent_audio", "audio_probe_failed"}
INSTAGRAM_AUDIO_REFRESH_LIMIT = 2
INSTAGRAM_AUDIO_REFRESH_DELAY = 8 * 3600


def can_refresh_reel_audio(candidate, record, state, now):
    key = telegram.source_id(candidate)
    if (record or not originals.official_reel(candidate)
            or candidate.get("originals_decision") != "editorial_approval_missing"
            or candidate.get("telegram_screening") not in INSTAGRAM_AUDIO_RETRY_REASONS
            or safe_int(candidate.get("instagram_audio_refresh_attempts")) >= INSTAGRAM_AUDIO_REFRESH_LIMIT
            or float(candidate.get("instagram_audio_refresh_at") or 0) > now
            or key in state.get("originals_exclusions", {})):
        return False
    seen = timestamp(candidate.get("source_published_at") or candidate.get("published_at"))
    blocked = {originals.source_key(url) for url in (
        state.get("uploaded_urls", []) + state.get("rejected_urls", []))}
    return bool(seen and 0 <= now - seen.timestamp() <= 48 * 3600 and key not in blocked)


def refresh_review_reel(candidate, state, path, deadline, *, replace_failed_url=False):
    """Retrieve only a matching official rendition for review."""
    key = telegram.source_id(candidate)
    if replace_failed_url:
        candidate["instagram_review_media_refresh_attempted"] = True
    else:
        candidate["instagram_audio_refresh_attempts"] = safe_int(candidate.get("instagram_audio_refresh_attempts")) + 1
        candidate["instagram_audio_refresh_at"] = time.time() + INSTAGRAM_AUDIO_REFRESH_DELAY
    telegram.checkpoint(state, save_state)
    reel_url = f"https://www.instagram.com/reel/{key.split(':', 1)[1]}/"
    for fresh in fetch_instagram_reels(state, originals_review=True, refresh_url=reel_url):
        url = fresh.get("mp4_url")
        if (telegram.source_id(fresh) != key or not originals.official_reel(fresh)
                or originals.review_prohibited(fresh) or not url or url in state.get("seen_mp4s", [])
                or (replace_failed_url and url in {candidate.get("mp4_url"), candidate.get("alternate_mp4_url")})):
            continue
        # Never fall back to known bad bytes or pair them with fresh metadata.
        current = {**fresh, "download_failures": 0, "alternate_mp4_url": ""}
        downloaded = download_candidate(current, path, state, deadline)
        if not downloaded:
            print("[TELEGRAM-REEL] Refreshed media could not be downloaded.")
            return "", None
        return downloaded, current
    print("[TELEGRAM-REEL] No eligible same-Reel rendition available from the provider.")
    return "", None


def refresh_reel_audio(candidate, state, path, deadline):
    return refresh_review_reel(candidate, state, path, deadline)


def can_refresh_review_reel_media(candidate, state, now):
    health = state.get("instagram_discovery", {})
    published = timestamp(candidate.get("source_published_at") or candidate.get("published_at"))
    key = telegram.source_id(candidate)
    return (bool(os.getenv("APIFY_TOKEN", "").strip())
            and not candidate.get("instagram_review_media_refresh_attempted")
            and key not in state.get("originals_exclusions", {})
            and safe_int(candidate.get("download_failures")) > 0
            and published and 0 <= now - published.timestamp() <= 48 * 3600
            and not (health.get("provider_block") and health.get("retry_at", 0) > now)
            and not any(originals.source_key(url) == key for url in
                        state.get("uploaded_urls", []) + state.get("rejected_urls", [])))


def long_review_candidate(item, state, *, first_attempt=False):
    key = telegram.source_id(item)
    stamp = _fresh_item_timestamp(item)
    return (item.get("source") == "footballi_web" and exact_source_retry_url(item)
            and (first_attempt or safe_int(item.get("download_failures")) > 0
                 or item.get("slow_review_transfer") is True)
            and item.get("originals_decision") == "editorial_approval_missing"
            and key not in state.get("originals_exclusions", {})
            and item.get("programme_hold") != "excluded_programme" and not blocked_candidate_programme(item)
            and not item.get("telegram_screening") and not item.get("verified_is_short")
            and not item.get("is_short") and key not in state.get("telegram_review", {}).get("items", {})
            and stamp and 0 <= time.time() - stamp.timestamp() <= 48 * 3600
            and not trusted_episode(item, datetime.now(timezone.utc))
            and not originals.review_prohibited(item))


def long_review_order(item, now):
    """Prefer time-sensitive first attempts without repeatedly jumping the retry queue."""
    stamp = _fresh_item_timestamp(item)
    age = now - stamp.timestamp() if stamp else float("inf")
    attempted = item.get("long_review_attempt_at") or 0
    due_at = item.get("next_media_attempt") or 0
    priority = 2
    if not attempted and 0 <= age <= 4 * 3600:
        title = normalize_persian(item.get("title") or item.get("source_title") or "")
        if originals.source_press_conference(item) or "نشست خبری" in title:
            priority = 0
        elif item.get("slow_review_transfer") is True:
            priority = 1
    return (priority, attempted, due_at)


def process_long_review(state, transfer_deadline, handoff=None):
    """Use one shared transfer budget for up to three due review files."""
    for _ in range(3):
        if transfer_deadline - time.monotonic() < 150:
            break
        if not process_one_long_review(state, transfer_deadline, handoff):
            break


def process_one_long_review(state, transfer_deadline, handoff=None):
    """Attempt one eligible exact source; stop on throttling or no due work."""
    if not originals.originals_only() or telegram.preview_only():
        return
    reviewer = telegram.TelegramReview.from_env()
    stats = state.setdefault("last_run", {}).setdefault("telegram_proposals", {})
    if not reviewer or safe_int(stats.get("sent")) >= MAX_TELEGRAM_PROPOSALS_PER_RUN:
        return
    used = {originals.source_key(url) for url in state["uploaded_urls"] + state.get("rejected_urls", [])}
    used.update(telegram.source_id(c) for c in state["pending_queue"])
    due = (c for c in state.get("originals_waiting", [])
           if float(c.get("next_media_attempt") or 0) <= time.time()
           and telegram.source_id(c) not in used and long_review_candidate(c, state))
    ordering_now = time.time()
    item = min(due, key=lambda c: long_review_order(c, ordering_now), default=None)
    if not item or transfer_deadline - time.monotonic() < 150:
        return
    key = telegram.source_id(item)
    item["long_review_attempt_at"] = time.time()
    item["next_media_attempt"] = time.time() + large_media.TRANSFER_SECONDS
    state["last_run"].setdefault("media_retries", {})
    telegram.checkpoint(state, save_state)
    source = item.get("source_url") or item["url"]
    fresh = extract_video_page_details(source, allow_existing=True)
    url = exact_source_retry_url(fresh) if fresh and telegram.source_id(fresh) == key else ""
    if not url:
        reason = "review_exact_source_unavailable"
    elif originals.prohibited(fresh) or blocked_candidate_programme(fresh) or trusted_episode(fresh, datetime.now(timezone.utc)):
        reason = "review_source_policy_hold"
    elif url in state["seen_mp4s"] or url in state.get("uploaded_mp4s", []):
        reason = "review_prior_media"
    else:
        reason = ""
    if reason:
        retain_media_retry(item, state, reason)
        telegram.checkpoint(state, save_state)
        return True
    with tempfile.TemporaryDirectory(prefix="footballi-review-", dir=os.getenv("RUNNER_TEMP")) as directory:
        try:
            representation = large_media.probe(url, source, review=True)
        except large_media.Throttled as error:
            defer_throttled_media(item, error)
            telegram.checkpoint(state, save_state)
            return
        except large_media.SourceUnavailable:
            retain_media_retry(item, state, "review_source_unreachable")
            telegram.checkpoint(state, save_state)
            return True
        if representation and representation.size < large_media.MIN_BYTES:
            representation = None
        print(f"[LONG-REVIEW] {key} starting {'ranges' if representation else 'full transfer'}")
        result = transfer_media(item, url, source, os.path.join(directory, "review.mp4"), representation,
                                      max_seconds=transfer_deadline - time.monotonic(), review=True)
        if result != "complete":
            print(f"[LONG-REVIEW] {key} stopped: {result}")
            retain_media_retry(item, state, "review_download_failed")
        else:
            item.pop("next_media_attempt", None)
            propose_telegram_reviews(reviewer, state, directory, time.monotonic() + 240,
                                     prefetched_review=(item, url))
        telegram.checkpoint(state, save_state)
        if key in telegram.review_state(state)["items"]:
            reviewer.refresh_keyboard(state)
            save_state(state)
            if (handoff and result == "complete" and not item.get("is_short")
                    and not item.get("verified_is_short") and exact_source_retry_url(item)):
                handoff.stage(key, telegram.review_state(state)["items"][key], os.path.join(directory, "review.mp4"))
        # Retry-After may apply to an entire source host, not only this item.
        return result != "rate_limited"


def propose_telegram_reviews(reviewer, state, media_directory, deadline, *, trusted_only=False, prefetched_review=None):
    items = telegram.review_state(state)["items"]
    sent = 0
    trusted_staged = 0
    extended_used = False
    reel_refresh_used = False
    def review_order(item):
        discovered = timestamp(item.get("discovery_timestamp") or item.get("discovered_at"))
        record = items.get(telegram.source_id(item), {})
        revision = record.get("status") == "file_changed" and record.get("request_message_id")
        direct_reel = originals.official_reel(item) and item.get("instagram_private_review_required") is True
        return (not revision, not direct_reel, not footballi_show(item), not originals.editorial_review_topic(item),
                discovered.timestamp() if discovered else 0)

    waiting = ([prefetched_review[0]] if prefetched_review else
               sorted(state.get("originals_waiting", []), key=review_order))
    path = os.path.join(media_directory, "review.mp4")
    for candidate in waiting:
        if deadline - time.monotonic() < 120:
            break
        key = telegram.source_id(candidate)
        record = items.get(key)
        exact_recheck = can_recheck_exact_review(candidate, record, time.time())
        audio_refresh = can_refresh_reel_audio(candidate, record, state, time.time())
        manual_revision = bool(record and record.get("request_message_id")
                               and record["status"] in {"file_changed", "waiting"}
                               and key.startswith("footballi:"))
        changed_revision = bool(manual_revision and record["status"] == "file_changed"
                                and record.get("preview") is False
                                and candidate.get("source") == "footballi_web")
        revision_screened = (changed_revision and
                             candidate.get("telegram_screening_generation") == record["generation"])
        if (not key or (not manual_revision and (originals.review_prohibited(candidate)
                or candidate.get("originals_decision") != "editorial_approval_missing"))
                or (((not exact_recheck and not changed_revision) or revision_screened)
                    and not audio_refresh and candidate.get("telegram_screening") in {
                    "quality_or_format_rejected", "exact_media_recheck", "missing_audio", "silent_audio"})
                or (not audio_refresh and originals.official_reel(candidate)
                    and candidate.get("telegram_screening") == "audio_probe_failed")
                or float(candidate.get("next_media_attempt") or 0) > time.time()):
            continue
        if key.startswith("instagram:"):
            owner = (candidate.get("source_metadata") or {}).get("ownerUsername")
            if not isinstance(owner, str) or owner.casefold() != "footballiapp":
                continue
        episode = "" if (manual_revision or telegram.preview_only() or audio_refresh
                         or candidate.get("instagram_private_review_required")
                         or candidate.get("instagram_manual_decision_required")
                         or (originals.official_reel(candidate) and originals.prohibited(candidate))) else trusted_episode(candidate, datetime.now(timezone.utc))
        if prefetched_review and (episode or record):
            continue
        if trusted_only and not episode:
            continue
        if not episode and sent >= MAX_TELEGRAM_PROPOSALS_PER_RUN:
            continue
        if (record and record["preview"] == telegram.preview_only()
                and not (episode and record["status"] == "waiting")):
            if record["status"] == "waiting" and not record.get("message_id"):
                sent += reviewer.send_card(record)
            if record["status"] != "file_changed":
                continue
        exact_retry = (candidate.get("exact_mp4") and candidate.get("source") == "footballi_web"
                       and safe_int(candidate.get("download_failures"))
                       and originals.editorial_review_topic(candidate))
        fresh_reel = None
        if prefetched_review:
            downloaded = prefetched_review[1]
        elif (not telegram.preview_only() and os.getenv("FOOTBALLI_LARGE_MEDIA_STAGE") == "true"
              and long_review_candidate(candidate, state)):
            continue
        elif audio_refresh:
            if reel_refresh_used or deadline - time.monotonic() < 255:
                continue
            reel_refresh_used = True
            downloaded, fresh_reel = refresh_reel_audio(candidate, state, path, deadline)
            if not downloaded:
                continue
        elif exact_recheck or exact_retry or changed_revision:
            if extended_used:
                continue
            extended_used = True
            fresh = extract_video_page_details(candidate.get("source_url") or candidate["url"], allow_existing=True)
            if (not fresh or not fresh.get("exact_mp4") or telegram.source_id(fresh) != key
                    or (not changed_revision and originals.prohibited(fresh))):
                if exact_recheck:
                    candidate["telegram_screening"] = "exact_media_recheck"
                retain_media_retry(candidate, state, "review_exact_source_unavailable")
                continue
            exact_candidate = {**candidate, "mp4_url": fresh["mp4_url"], "alternate_mp4_url": "",
                               "exact_mp4": True, "download_failures": 0}
            if exact_retry and not exact_recheck and not changed_revision and exact_source_retry_url(exact_candidate):
                downloaded = retry_exact_source(exact_candidate, path, deadline)
                if media_throttled(exact_candidate):
                    candidate["media_retry_after"] = exact_candidate["media_retry_after"]
            else:
                downloaded = download_candidate(exact_candidate, path, state, deadline, max_seconds=210)
        else:
            profile_reel = (not record and originals.official_reel(candidate)
                            and not candidate.get("instagram_private_review_required"))
            if profile_reel:
                failures = []
                downloaded = download_candidate(candidate, path, state, deadline,
                                                review_download_failures=failures)
                if (not downloaded and failures and all(failures) and not trusted_only
                        and not telegram.preview_only() and not reel_refresh_used
                        and sent < MAX_TELEGRAM_PROPOSALS_PER_RUN
                        and deadline - time.monotonic() >= 210
                        and can_refresh_review_reel_media(candidate, state, time.time())):
                    reel_refresh_used = True
                    print("[TELEGRAM-REEL] Repeated transient download failure; requesting one fresh rendition.")
                    downloaded, fresh_reel = refresh_review_reel(candidate, state, path, deadline,
                                                                 replace_failed_url=True)
                    if fresh_reel is not None:
                        episode = ""  # Fresh bytes always need the owner's review.
                        candidate["instagram_private_review_required"] = True
                        candidate["alternate_mp4_url"] = ""
            elif (not record and not episode and not trusted_only
                  and not telegram.preview_only() and originals.originals_only()
                  and os.getenv("FOOTBALLI_LARGE_MEDIA_STAGE") == "true"
                  and not safe_int(candidate.get("download_failures"))
                  and long_review_candidate(candidate, state, first_attempt=True)):
                try:
                    downloaded = download_candidate(candidate, path, state, deadline, allow_slow_review=True)
                except media_utils.SlowReviewTransfer:
                    candidate["slow_review_transfer"] = True
                    candidate["next_media_attempt"] = time.time()  # Join behind older due transfers.
                    print(f"[LONG-REVIEW] {key} slow source transfer deferred; continuing ordinary review.")
                    save_state(state)
                    continue
            else:
                downloaded = download_candidate(candidate, path, state, deadline)
        if not downloaded:
            retain_media_retry(candidate, state, "review_download_failed", priority=False)
            continue
        if prefetched_review or exact_recheck or exact_retry or changed_revision:
            candidate.update(mp4_url=downloaded, alternate_mp4_url="", exact_mp4=True)
            candidate.pop("telegram_screening", None)
        width, height, seconds = get_exact_video_dimensions(path)
        if width <= 0 or height <= 0 or not math.isfinite(seconds) or seconds <= 0:
            retain_media_retry(candidate, state, "review_probe_failed", priority=False)
            continue
        short = height >= width and seconds <= 180
        if (short and width < MIN_SHORTS_WIDTH_PX) or (
                not short and (height < MIN_HORIZONTAL_HEIGHT_PX or seconds < MIN_HORIZONTAL_DURATION_SECONDS)):
            candidate["telegram_screening"] = "quality_or_format_rejected"
            if changed_revision:
                candidate["telegram_screening_generation"] = record["generation"]
            if candidate.get("exact_mp4"):
                candidate["telegram_screening_version"] = 3
            variant = "exact" if candidate.get("exact_mp4") else (
                "alternate" if downloaded == candidate.get("alternate_mp4_url") else "primary")
            print(f"[TELEGRAM] {key}: quality/format rejected ({variant}, {width}x{height}, {seconds:.1f}s).")
            continue
        audio_issue, _ = media_utils.inspect_audio_file(path)
        if audio_issue:
            print(f"[TELEGRAM-AUDIO] source={'instagram' if originals.official_reel(candidate) else 'other'} result={audio_issue}.")
            if originals.official_reel(candidate):
                candidate["telegram_screening"] = audio_issue
                candidate.setdefault("instagram_audio_refresh_at", time.time() + 30 * 60)
                if audio_issue == "missing_audio" and not instagram_audio.verified(fresh_reel or candidate):
                    print("[IG-AUDIO-PAIR] no_verified_same_row_audio.")
                request_message = candidate.get("instagram_review_request_message_id")
                if type(request_message) is int and candidate.get("instagram_audio_notice_reason") != audio_issue:
                    telegram.review_state(state).setdefault("receipts", {})[str(request_message)] = (
                        "فایل دریافت‌شده صدای قابل‌تأیید ندارد و منتشر نمی‌شود. "
                        "ربات بازیابی محدود از همان ریل را امتحان می‌کند؛ اگر صدای معتبر در دسترس نبود، فایل اصلی صدا‌دار لازم است.")
                    candidate["instagram_audio_notice_reason"] = audio_issue
                telegram.checkpoint(state, save_state)
            elif audio_issue == "audio_probe_failed":
                retain_media_retry(candidate, state, audio_issue, priority=False)
            else:
                candidate["telegram_screening"] = audio_issue
                if changed_revision:
                    candidate["telegram_screening_generation"] = record["generation"]
            continue
        if fresh_reel is not None:
            # Recovered media and its authoritative caption travel together.
            for field in ("mp4_url", "title", "description", "source_metadata", "poster_url", "instagram_raw_caption"):
                if field in fresh_reel:
                    candidate[field] = fresh_reel[field]
                elif field == "instagram_raw_caption":
                    candidate.pop(field, None)
            instagram_cover.replace_from_refresh(candidate, fresh_reel)
            for field in ("instagram_audio_pair", "instagram_audio_muxed"):
                if field in fresh_reel:
                    candidate[field] = fresh_reel[field]
                else:
                    candidate.pop(field, None)
            print("[TELEGRAM-REEL] Same-Reel rendition passed the decoded audio check.")
        topic = short_caption_packaging(candidate)[0] if short and not episode and not manual_revision else ""
        title = format_upload_title(candidate["title"], candidate, episode, short_topic=topic)
        if short and not episode and not manual_revision and originals.official_reel(candidate):
            quote = source_packaging.speaker_quote_title(publication_source_title(candidate),
                                                        candidate.get("instagram_raw_caption") or "")
            if quote:
                title = quote
            elif not source_packaging.specific_instagram_title(title):
                title = source_packaging.reel_section_fallback(candidate.get("instagram_raw_caption")) or title
            if footballi_show(candidate) == "POSHTE_KHAT":
                title = source_packaging.reel_episode_title(
                    publication_source_title(candidate), candidate.get("instagram_raw_caption")) or title
        review_trace = {}
        hold = (originals.review_prohibited(candidate, downloaded, {"title": title}, diagnostic=review_trace)
                if originals.official_reel(candidate) else originals.prohibited(candidate, downloaded, title))
        if not manual_revision and hold:
            if prefetched_review:
                retain_media_retry(candidate, state, "review_source_policy_hold")
            continue
        try:
            digest = originals.file_sha256(path)
        except OSError:
            retain_media_retry(candidate, state, "file_unreadable")
            continue
        if prefetched_review and any(r.get("sha256") == digest and r.get("status") in {
                "published", "approved", "waiting", "upload_uncertain", "rejected"} for r in items.values()):
            retain_media_retry(candidate, state, "review_duplicate_file")
            continue
        if review_trace.get("private_review"):
            episode = ""
            evidence = ("⚠️ اشارهٔ متنی به مسابقه مبهم است. خود ویدیو را بررسی کن. "
                        "اگر تصاویر بازی یا بازپخش دارد یا حقوق تصویر و صدا مشخص نیست، رد کن.")
        elif episode:
            evidence = "هویت برنامهٔ اختصاصی از عنوان یا برچسب رسمی احراز شد."
        elif manual_revision:
            evidence = "فایل لینک مستقیم عوض شده است. حقوق تصویر و صدای نسخهٔ جدید را بررسی کن."
        else:
            verdict = originals.audit_with_ai(candidate, {"title": title},
                "Review the official source title and description; rights are unconfirmed.", screening=True)
            evidence = {
                "approved": "بررسی هوش مصنوعی نشانه‌های تولید فوتبالی را تأیید کرد.",
                "ai_unavailable": "⚠️ بررسی هوش مصنوعی در دسترس نبود. منبع تصویر و صدا را بررسی کن.",
                "ai_third_party": "⚠️ هوش مصنوعی احتمال بازنشر یا محتوای شخص ثالث را گزارش کرد.",
            }.get(verdict, "⚠️ تولید اختصاصی یا نبود بازنشر برای هوش مصنوعی احراز نشد.")
            topic = {
                "fan": "هواداران و واکنش‌ها", "matchday": "حواشی قبل یا بعد بازی",
                "interview": "مصاحبه و گفت‌وگو",
            }.get(originals.editorial_review_topic(candidate))
            if topic:
                evidence = f"{topic}\n{evidence}"
        candidate.pop("telegram_screening", None)
        candidate.pop("telegram_screening_version", None)
        candidate.pop("telegram_screening_generation", None)
        if changed_revision:
            candidate.pop("download_failures", None)
            candidate.pop("next_media_attempt", None)
        new_record = telegram.prepare_card(candidate, title, (width, height, seconds, short),
                                           digest, evidence, previous=record)
        if episode:
            trusted_staged += 1
            new_record.update(status="approved", programme=episode, approval={
                "route": "trusted_show", "sha256": digest, "production_evidence": evidence,
                "visual_rights_confirmed": True, "audio_rights_confirmed": True,
            })
        elif manual_revision:
            new_record["request_message_id"] = record["request_message_id"]
        items[key] = new_record
        candidate["mp4_url"] = downloaded
        telegram.checkpoint(state, save_state)
        if not episode:
            sent += reviewer.send_card(new_record)
    if prefetched_review:
        stats = state["last_run"]["telegram_proposals"]
        stats["sent"] = safe_int(stats.get("sent")) + sent
        print(f"[LONG-REVIEW] {sent} review cards sent.")
        return 0
    if trusted_only:
        return trusted_staged
    print(f"[TELEGRAM] {sent} review cards sent.")
    reasons = {}
    for item in waiting:
        label = item.get("telegram_screening") or item.get("originals_decision", "unreviewed")
        reasons[label] = reasons.get(label, 0) + 1
    state.setdefault("last_run", {})["telegram_proposals"] = {
        "sent": sent, "trusted_staged": trusted_staged, "waiting_by_reason": reasons,
    }
    print(f"[TELEGRAM] Waiting candidates by reason: {json.dumps(reasons, sort_keys=True)}")
    if not sent and deadline - time.monotonic() > 65:
        reviewer.send_preview_probe(state, lambda: telegram.checkpoint(state, save_state))
    return trusted_staged


def eligible_approved_transfers(state, policy, uploaded, seen, tried):
    """Recheck approval, identity, timing and source holds after every publication."""
    for item in list(state["pending_queue"]):
        now = datetime.now(ZoneInfo("Asia/Tehran"))
        identity = approved_large_media_retry(item, state)
        sources = {originals.source_key(url) for url in uploaded}
        if (not identity or identity[0] in tried or identity[0] in sources
                or item["url"] in uploaded or identity[1] in seen):
            continue
        priority = is_priority_item(item, state, now)
        next_attempt = timestamp(item.get("next_media_attempt"))
        if media_throttled(item) or (next_attempt and now < next_attempt and not priority):
            continue
        route = telegram.approval_route(state, item)
        if queued_programme_hold(item, route):
            continue
        if publication_block(item, item.get("category", "VIDEO"), state, policy, now):
            continue
        yield item, identity, priority


def poll_late_review_decisions(state, reviewer, deadline):
    """Drain decisions that arrived while this run was preparing the files."""
    if (not reviewer or not originals.originals_only() or telegram.preview_only()
            or deadline - time.monotonic() < 45):
        return set()
    records = state.get("telegram_review", {}).get("items", {})
    if not any(r.get("status") == "waiting" and r.get("message_id")
               or r.get("status") == "approved" and r.get("instagram_title_required")
               and not r.get("instagram_editorial_title") for r in records.values()):
        return set()
    before = {key: (r.get("status"), bool(r.get("instagram_editorial_title"))) for key, r in records.items()}
    reviewer.poll(state, lambda: telegram.checkpoint(state, save_state),
                  retry_handler=lambda: preinsert_recovery.request(state, get_youtube_client))
    ready = {key for key, r in records.items() if r.get("status") == "approved"
             and before.get(key) != ("approved", bool(r.get("instagram_editorial_title")))}
    if ready:
        originals.repartition_queue(state, approvals=telegram.approvals_for(state),
                                    rejected=telegram.rejected_sources(state))
        save_state(state)
        print(f"[TELEGRAM] {len(ready)} additional approvals ready in this run.")
    reviewer.flush_receipts(state, min(deadline, time.monotonic() + 15))
    return ready


def process_large_media(*, handoff=None):
    """Publish up to three approved transfers, cached first, under one deadline."""
    if telegram.preview_only():
        print("[LARGE-MEDIA] Skipped: Telegram is in preview mode.")
        return
    state = load_state()
    transfer_deadline = time.monotonic() + large_media.TRANSFER_SECONDS
    publication_deadline = transfer_deadline + PUBLISHING_BUDGET_SECONDS
    if handoff is None and os.getenv("FOOTBALLI_DROPBOX_BUNDLE"):
        import dropbox_review
        handoff = dropbox_review.from_environment(state, save_state)
    if handoff:
        handoff.prune(state.get("telegram_review", {}).get("items", {}))
    if os.getenv("FOOTBALLI_LATE_REVIEW_POLL") == "true":
        reviewer = telegram.TelegramReview.from_env()
        ready = poll_late_review_decisions(state, reviewer, transfer_deadline)
        if ready and not platform_upload_block(state, get_quota_reset_key()):
            publish_late_regular_approvals(state, ready, transfer_deadline)
    quota_key = get_quota_reset_key()
    if blocked := platform_upload_block(state, quota_key):
        print(f"[LARGE-MEDIA] Not attempted: {blocked}.")
        return process_long_review(state, transfer_deadline, handoff)
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    policy = state.get("learning") or build_policy(state, now)
    uploaded = set(state["uploaded_urls"])
    seen = set(state["seen_mp4s"])
    tried = set()
    cached = scanned = 0

    # A slow uncached candidate must not hold back files already verified in
    # Dropbox. One storage client enforces its original 90s/48-request budget.
    if handoff:
        stop = False
        for item, identity, priority in eligible_approved_transfers(state, policy, uploaded, seen, tried):
            if (cached >= 3 or scanned >= 6 or transfer_deadline - time.monotonic() < 150
                    or platform_upload_block(state, get_quota_reset_key())):
                break
            if not exact_source_retry_url(item):
                continue
            scanned += 1
            card = state["telegram_review"]["items"][identity[0]]
            with tempfile.TemporaryDirectory(prefix="footballi-local-", dir=os.getenv("RUNNER_TEMP")) as directory:
                if not handoff.restore(identity[0], card, os.path.join(directory, "video.mp4")):
                    continue
                tried.add(identity[0])
                cached += 1
                print(f"[LARGE-MEDIA] Cached approved file {identity[0]} ready for publication ({cached}/3).")
                publish_large_file(state, item, identity, directory, policy, uploaded, seen,
                                   deadline=publication_deadline)
                # Reconciliation must finish before continuing after an
                # ambiguous upload or global API failure. No same-run retry.
                outcome = state["telegram_review"]["items"][identity[0]].get("status")
                if outcome in {"approved", "upload_uncertain"}:
                    stop = True
                    break
        if cached:
            handoff.prune(state["telegram_review"]["items"])
            print(f"[LARGE-MEDIA] Processed {cached} cached approved files.")
        if stop or cached >= 3 or platform_upload_block(state, get_quota_reset_key()):
            return

    if transfer_deadline - time.monotonic() < 150:
        return
    checked = origin_attempts = 0
    # An uncached approved file must not monopolize future executions. Share
    # the original deadline and a maximum of three total transfers/probes.
    for item, identity, priority in eligible_approved_transfers(state, policy, uploaded, seen, tried):
        if (cached + origin_attempts >= 3 or checked >= 3
                or transfer_deadline - time.monotonic() < 150
                or platform_upload_block(state, get_quota_reset_key())):
            break
        referer = item.get("source_url") or item["url"]
        checked += 1
        try:
            representation = large_media.probe(identity[1], referer)
        except large_media.Throttled as error:
            defer_throttled_media(item, error)
            save_state(state)
            return
        if not representation or not large_media.MIN_BYTES <= representation.size <= large_media.MAX_BYTES:
            if representation and representation.size > large_media.MAX_BYTES:
                print("[LARGE-MEDIA] Approved source exceeds the 1 GiB transfer cap.")
            continue
        origin_attempts += 1
        tried.add(identity[0])
        with tempfile.TemporaryDirectory(prefix="footballi-large-", dir=os.getenv("RUNNER_TEMP")) as directory:
            path = os.path.join(directory, "video.mp4")
            print(f"[LARGE-MEDIA] Video {item.get('video_id', 'unknown')}: starting download ({representation.size:,} bytes) ({cached + origin_attempts}/3).")
            result = transfer_media(item, identity[1], referer, path, representation,
                                          max_seconds=transfer_deadline - time.monotonic())
            if result != "complete":
                print(f"[LARGE-MEDIA] Transfer stopped ({result}); partial file discarded.")
                state.setdefault("last_run", {}).setdefault("media_retries", {})
                retain_media_retry(item, state, "large_download_failed", priority=priority)
                if result == "rate_limited" or media_throttled(item):
                    return
                continue
            print(f"[LARGE-MEDIA] Downloaded {representation.size:,} bytes; rechecking the usual publication gates.")
            publish_large_file(state, item, identity, directory, policy, uploaded, seen,
                               deadline=publication_deadline)
            outcome = state["telegram_review"]["items"][identity[0]].get("status")
            if outcome in {"approved", "upload_uncertain"} or platform_upload_block(state, get_quota_reset_key()):
                return
    if not origin_attempts:
        print("[LARGE-MEDIA] No approved large-file retry was ready to download.")
        process_long_review(state, transfer_deadline, handoff)
        if os.getenv("FOOTBALLI_LATE_REVIEW_POLL") == "true":
            ready = poll_late_review_decisions(state, telegram.TelegramReview.from_env(), transfer_deadline)
            if ready and not platform_upload_block(state, get_quota_reset_key()):
                publish_late_regular_approvals(state, ready, transfer_deadline)
                # Only use remaining cache budget; never re-download a newly
                # reviewed large file just to wait for an immediate approval.
                if handoff:
                    for item, identity, priority in eligible_approved_transfers(state, policy, uploaded, seen, tried):
                        if cached >= 3 or transfer_deadline - time.monotonic() < 150 or platform_upload_block(state, get_quota_reset_key()):
                            break
                        if identity[0] not in ready or not exact_source_retry_url(item):
                            continue
                        card = state["telegram_review"]["items"][identity[0]]
                        with tempfile.TemporaryDirectory(prefix="footballi-local-", dir=os.getenv("RUNNER_TEMP")) as directory:
                            if not handoff.restore(identity[0], card, os.path.join(directory, "video.mp4")):
                                continue
                            cached += 1
                            print(f"[LARGE-MEDIA] Same-run approval: {identity[0]} restored from review cache.")
                            publish_large_file(state, item, identity, directory, policy, uploaded, seen, deadline=publication_deadline)
                            if card.get("status") in {"approved", "upload_uncertain"}:
                                break
                    handoff.prune(state["telegram_review"]["items"])


def publish_late_regular_approvals(state, ready, deadline):
    """Only newly received ordinary approvals; large transfers stay isolated."""
    selected = {telegram.source_id(item) for item in state.get("pending_queue", [])
                if telegram.source_id(item) in ready and not approved_large_media_retry(item, state)}
    if not selected or deadline - time.monotonic() < 150:
        return
    youtube = get_youtube_client()
    if not youtube:
        return
    quota_key = get_quota_reset_key()
    channel = fetch_channel_existing_videos(youtube, state, max_items=180)
    reconcile_telegram_uploads(state, channel)
    if platform_upload_block(state, quota_key):
        return
    titles = {normalize_persian(t).lower() for t in state["uploaded_titles"] + state["seen_raw_titles"]}
    titles.update(normalize_persian(row["title"]).lower() for row in channel)
    policy = state.get("learning") or build_policy(state, datetime.now(timezone.utc))
    with tempfile.TemporaryDirectory(prefix="footballi-late-review-") as directory:
        process_queue(youtube, state, policy, quota_key, titles, set(state["uploaded_urls"]), set(state["seen_mp4s"]),
                      directory, min(deadline, time.monotonic() + 180), priority_only=True, source_filter=selected)
    save_state(state)


def publish_large_file(state, item, identity, directory, policy, uploaded, seen, *, deadline=None):
    deadline = min(float("inf") if deadline is None else deadline,
                   time.monotonic() + PUBLISHING_BUDGET_SECONDS)
    if deadline - time.monotonic() < MIN_TIME_TO_START_CANDIDATE:
        return
    quota_key = get_quota_reset_key()
    if platform_upload_block(state, quota_key):
        return
    youtube = get_youtube_client()
    if not youtube:
        return
    try:
        channel = fetch_channel_existing_videos(youtube, state, max_items=180)
        known_titles = {normalize_persian(t).lower()
                        for t in state["uploaded_titles"] + state["seen_raw_titles"]}
        known_titles.update(normalize_persian(row["title"]).lower() for row in channel)
        priority_now = is_priority_item(item, state, datetime.now(ZoneInfo("Asia/Tehran")))
        process_queue(youtube, state, policy, quota_key, known_titles, uploaded, seen, directory,
                      deadline, priority_only=originals.originals_only() or priority_now, prefetched=identity)
    finally:
        save_state(state)


def main():
    print("[START] Checking Footballi and Instagram for candidates, then publishing eligible videos.")
    deadline = time.monotonic() + PUBLISHING_BUDGET_SECONDS
    state = load_state()
    strict = originals.originals_only()
    if strict:
        reconsidered = originals.reconsider_recent_exclusions(state, time.time())
        if reconsidered:
            print(f"[ORIGINALS] Reopened {reconsidered} recent website decisions for editorial review.")
    archived_before = len(state["originals_exclusions"])
    reviewer = telegram.TelegramReview.from_env() if strict else None
    if reviewer:
        reviewer.poll(state, lambda: telegram.checkpoint(state, save_state),
                      retry_handler=lambda: preinsert_recovery.request(state, get_youtube_client))
        reviewer.flush_receipts(state, min(deadline, time.monotonic() + 32))
    if strict:
        originals.repartition_queue(state, approvals=telegram.approvals_for(state),
                                    rejected=telegram.rejected_sources(state))
        save_state(state)
    else:
        state["pending_queue"].extend(state.pop("originals_waiting", []))
    global _QUEUE_REJECTION_COUNTS
    policy = state.get("learning") or build_policy(state, datetime.now(timezone.utc))
    state["learning"] = policy
    _QUEUE_REJECTION_COUNTS = {}
    reset_key = get_tehran_reset_key()
    quota_key = get_quota_reset_key()

    if not isinstance(state.get("daily_uploads"), dict) or state["daily_uploads"].get("date") != reset_key:
        state["daily_uploads"] = {"date": reset_key, "count": 0}

    uploaded_urls = set(state.get("uploaded_urls", []))
    rejected_urls = set(state.get("rejected_urls", []))
    seen_mp4s = set(state.get("seen_mp4s", []))
    known_norm_titles = {
        normalize_persian(t).lower()
        for t in (state.get("uploaded_titles", []) + state.get("seen_raw_titles", []))
    }

    youtube = None
    youtube_auth_failed = False
    channel_videos = []
    probe_attempted = False
    if os.getenv("FOOTBALLI_QUOTA_RECHECK") == "true" or os.getenv("FOOTBALLI_FORCE_QUOTA_CHECK") == "true":
        youtube, probe_attempted = probe_youtube_quota(state, quota_key,
                                      force=os.getenv("FOOTBALLI_FORCE_QUOTA_CHECK") == "true")
    if not probe_attempted and state.get("quota_exhausted_date") != quota_key:
        try:
            youtube = get_youtube_client()
        except RefreshError:
            youtube_auth_failed = True
            print("[YOUTUBE-OAUTH] Token refresh failed. Renew YOUTUBE_TOKEN; continuing discovery and Telegram.")
    if youtube:
        channel_videos = fetch_channel_existing_videos(youtube, state, max_items=180)
        reconcile_telegram_uploads(state, channel_videos)
        for v in channel_videos:
            known_norm_titles.add(normalize_persian(v["title"]).lower())

    # Explicit profile scans should survive a slow website crawl or transfer.
    # Leave owner-requested direct links first when both were requested.
    direct = state.get("telegram_review", {}).get("link_requests", {})
    early_scan = (strict and scrapers.manual_profile_scan()
                  and not any(key.startswith("instagram:") for key in direct)
                  and deadline - time.monotonic() >= 150)
    new_ig_reels = []
    if early_scan:
        print("[APIFY] Checking manual profile request before website discovery and media transfers.")
        new_ig_reels = fetch_instagram_reels(state, originals_review=True)
        originals.repartition_queue(state, new_ig_reels, approvals=telegram.approvals_for(state),
                                    rejected=telegram.rejected_sources(state))
        save_state(state)
        if reviewer:
            reviewer.flush_instagram_review_links(state, deadline,
                                                  lambda: telegram.checkpoint(state, save_state),
                                                  blocked_only=True)

    tehran_now = datetime.now(ZoneInfo("Asia/Tehran"))
    live_fixtures = fetch_live_fixtures(now=tehran_now)
    live_status = scrapers.LAST_LIVE_SCORES_STATUS
    if live_status == "ok":
        state["live_fixtures"] = {
            "fixtures": live_fixtures,
            "fetched_at": tehran_now.isoformat(),
            "source_url": "https://footballi.net/live-scores",
            "parser_version": 1,
        }
    else:
        previous = state.get("live_fixtures", {})
        previous_at = timestamp(previous.get("fetched_at"))
        if previous_at and tehran_now - previous_at <= timedelta(hours=12):
            live_fixtures = previous.get("fixtures", [])
            live_status = "stale_fallback"
        else:
            live_fixtures = []
    new_web_videos = crawl_footballi_videos(state, max_new_candidates=20, originals_review=strict)
    state["last_run"] = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "new_web_candidates": len(new_web_videos),
        "new_instagram_candidates": len(new_ig_reels),
        "rejected_by_reason": {},
        "media_retries": {},
        "uploads": {"main": 0, "short": 0, "priority_summaries": 0,
                    "priority_editorial": 0, "priority_match_day": 0},
        "live_scores": {
            "status": live_status,
            "fixtures": len(live_fixtures),
            "match_day_candidates": 0,
            "priority_approved": 0,
        },
        "learning": {"revision": policy["revision"], "changes": policy["changes"]},
    }

    def merge_queue(items):
        if strict:
            originals.repartition_queue(state, items, approvals=telegram.approvals_for(state),
                                        rejected=telegram.rejected_sources(state))
            state["pending_queue"] = [normalize_queue_item(item) for item in state["pending_queue"]]
            for item in state["pending_queue"]:
                item["learning_factor"] = 1
            save_state(state)
            return
        state["pending_queue"] = deduplicate_and_balance_queue(
            state["pending_queue"] + items, uploaded_urls, set(state["rejected_urls"]),
            seen_mp4s, known_norm_titles, int(state["max_seen_video_id"]), policy,
            priority_state=state,
        )
        now_for_priority = datetime.now(ZoneInfo("Asia/Tehran"))
        for item in state["pending_queue"]:
            context = priority_item_context(item, state, now_for_priority)
            if context:
                item.update(context)
                if context.get("priority_class") == "match_day":
                    state["last_run"]["live_scores"]["match_day_candidates"] += 1
        state["last_run"]["live_scores"]["priority_approved"] = sum(
            1 for item in state["pending_queue"]
            if not item.get("programme_hold") and is_priority_item(item, state, now_for_priority)
        )
        for reason, count in _QUEUE_REJECTION_COUNTS.items():
            rejections = state["last_run"]["rejected_by_reason"]
            rejections[reason] = rejections.get(reason, 0) + count
        state["last_run"]["learning"]["queue_adjusted"] = sum(
            item["learning_factor"] != 1 for item in state["pending_queue"]
        )
        save_state(state)

    if new_web_videos or not strict:
        merge_queue(new_web_videos)
    else:
        for item in state["pending_queue"]:
            normalize_queue_item(item)
            item["learning_factor"] = 1
    with tempfile.TemporaryDirectory(prefix="footballi-media-") as media_directory:
        early_trusted = 0
        if strict and reviewer and youtube and not platform_upload_block(state, quota_key):
            early_trusted = propose_telegram_reviews(reviewer, state, media_directory, deadline, trusted_only=True)
            if early_trusted:
                merge_queue([])
            process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                          seen_mp4s, media_directory, deadline, priority_only=True, trusted_only=True)
        if reviewer:
            can_publish = bool(youtube) and not platform_upload_block(state, quota_key)
            # Direct Reels produce a private review card, not a YouTube write.
            # Keep explicit website/force publication requests on their old gate.
            if can_publish or any(key.startswith("instagram:") and row.get("instagram_review") is True
                                 for key, row in telegram.review_state(state).get("link_requests", {}).items()):
                requested = prepare_telegram_link_requests(reviewer, state, media_directory, deadline,
                                                           instagram_only=not can_publish)
                if requested:
                    merge_queue(requested)
        if youtube:
            process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                          seen_mp4s, media_directory, deadline, priority_only=True)

        if not early_scan and deadline - time.monotonic() >= 150:
            new_ig_reels = fetch_instagram_reels(state, originals_review=strict)
            state["last_run"]["new_instagram_candidates"] = len(new_ig_reels)
            if new_ig_reels:
                merge_queue(new_ig_reels)
                if strict and reviewer:
                    reviewer.flush_instagram_review_links(state, deadline,
                                                          lambda: telegram.checkpoint(state, save_state),
                                                          blocked_only=True)
                if strict and youtube:
                    process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                                  seen_mp4s, media_directory, deadline, priority_only=True)
        elif not early_scan:
            print("[BUDGET] Instagram check deferred after priority work.")

        if reviewer:
            scan_health = state.get("instagram_discovery", {})
            if (scan_health.get("notice_pending") and not telegram.preview_only()
                    and deadline - time.monotonic() >= 15):
                # One notification attempt per outage, to the existing private owner.
                scan_health["notice_pending"] = False
                reviewer.call("sendMessage", chat_id=reviewer.owner, text=(
                    "دریافت ریل‌های اینستاگرام کامل نشد. موارد معتبر وارد مسیر بررسی می‌شوند "
                    "و اسکن بعدی پس از فاصلهٔ تعیین‌شده انجام خواهد شد."
                ))
            reviewer.flush_notices(state, min(deadline, time.monotonic() + 35))
            reviewer.flush_receipts(state, min(deadline, time.monotonic() + 22))
            originals.repartition_queue(state, approvals=telegram.approvals_for(state),
                                        rejected=telegram.rejected_sources(state))
            trusted_staged = propose_telegram_reviews(reviewer, state, media_directory, deadline)
            reviewer.flush_instagram_review_links(state, deadline,
                                                  lambda: telegram.checkpoint(state, save_state))
            if early_trusted:
                state["last_run"]["telegram_proposals"]["trusted_staged"] += early_trusted
            if strict and trusted_staged:
                merge_queue([])
                if youtube and state["pending_queue"]:
                    process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                                  seen_mp4s, media_directory, deadline, priority_only=True)
                    reviewer.flush_notices(state, min(deadline, time.monotonic() + 27))
            if os.getenv("FOOTBALLI_LATE_REVIEW_POLL") == "true":
                ready = poll_late_review_decisions(state, reviewer, deadline)
                if ready and youtube and not platform_upload_block(state, quota_key):
                    process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                                  seen_mp4s, media_directory, deadline, priority_only=True, source_filter=ready)
            reviewer.refresh_keyboard(state)

        platform_block = platform_upload_block(state, quota_key)
        if not youtube or platform_block:
            print(f"[QUOTA-GUARD] {platform_block or 'YouTube unavailable'}; queue preserved.")
        else:
            process_queue(youtube, state, policy, quota_key, known_norm_titles, uploaded_urls,
                          seen_mp4s, media_directory, deadline, priority_only=False)
            if deadline - time.monotonic() >= 60 and not platform_upload_block(state, quota_key):
                routine = os.getenv("FOOTBALLI_ROUTINE_MAINTENANCE") == "true"
                if routine_maintenance_due(state, "static_archive", routine=routine):
                    if routine:
                        save_state(state)
                    curate_channel_playlists(youtube, state, channel_videos)
                    if routine:
                        state["routine_maintenance"]["static_archive"]["complete"] = True
                        save_state(state)
        if youtube and not telegram.preview_only() and not platform_upload_block(state, quota_key):
            try:
                instagram_cover.process(youtube, state, media_directory, deadline, save_state,
                                        lambda current: telegram.checkpoint(current, save_state))
            except Exception as exc:
                print(f"[IG-COVER] deferred ({type(exc).__name__}).")

    if strict:
        records = state.get("telegram_review", {}).get("items", {})
        for reel in new_ig_reels:
            key = telegram.source_id(reel)
            record = records.get(key, {})
            link_review = state.get("instagram_review_links", {}).get(key, {}).get("status")
            outcome = ("manual_link_sent" if link_review == "sent"
                       else "archived" if key in state.get("originals_exclusions", {})
                       else "card_sent" if record.get("status") == "waiting" and record.get("message_id")
                       else "card_pending" if record.get("status") == "waiting"
                       else "already_reviewed" if record
                       else "screened_out" if reel.get("telegram_screening")
                       else "media_retry" if reel.get("next_media_attempt")
                       else "awaiting_review")
            scrapers.log_profile_row(key, reel.get("source_published_at"), outcome)
    finished = datetime.now(ZoneInfo("Asia/Tehran"))
    if strict:
        originals.report_queue(state, newly_archived=len(state["originals_exclusions"]) - archived_before)
    daily = daily_publishing_counts(state, finished)
    state["last_run"].update(finished_at=finished.isoformat(),
                             queue_size=len(state["pending_queue"]), daily_uploads=daily)
    print(f"[STATUS] Routine main {daily['main']}/{ROUTINE_DAILY_LIMITS['main']}, "
          f"routine Shorts {daily['short']} (no daily cap), "
          f"priority summaries {daily['priority_summaries']} | "
          f"editorial {daily['priority_editorial']} | match-day {daily['priority_match_day']}, "
          f"queue {len(state['pending_queue'])}.")
    save_state(state)
    if youtube_auth_failed:
        raise SystemExit("YouTube authentication failed. Discovery and Telegram state were saved.")


if __name__ == "__main__":
    if "--audit-originals-queue" in sys.argv[1:]:
        audit_state = load_state()
        originals.repartition_queue(audit_state, approvals=telegram.approvals_for(audit_state),
                                    rejected=telegram.rejected_sources(audit_state))
        originals.report_queue(audit_state)
        now = datetime.now(timezone.utc)
        waiting = [item for item in audit_state.get("originals_waiting", [])
                   if item.get("originals_decision") == "editorial_approval_missing"]
        trusted = sum(bool(trusted_episode(item, now)) for item in waiting)
        print(f"[DRY-RUN] Trusted programme candidates: {trusted} | Telegram review candidates: "
              f"{len(waiting) - trusted} | Direct link requests: "
              f"{len(telegram.review_state(audit_state).get('link_requests', {}))}")
    elif "--process-large-media" in sys.argv[1:]:
        process_large_media()
    elif "--playlists-only" in sys.argv[1:]:
        run_playlists_only()
    elif sys.argv[1:2] == ["--repair-official-thumbnail"]:
        if len(sys.argv) != 3:
            raise SystemExit("Usage: footballi_uploader.py --repair-official-thumbnail VIDEO_ID")
        repair_official_thumbnail(sys.argv[2])
    else:
        main()
