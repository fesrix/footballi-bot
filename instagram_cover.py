"""Exact public Instagram cover attachment for newly approved YouTube Shorts."""
import os
from contextlib import contextmanager
import time
from urllib.parse import parse_qsl, urlsplit

import requests
from PIL import Image
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import originals_policy as originals
import telegram_review as telegram

MAX_BYTES = 8 * 1024 * 1024  # Local bandwidth/disk cap below YouTube's API limit.
MAX_PIXELS = 20_000_000
MAX_CHECKS = 4
RETRY_SECONDS = 20 * 60  # Leave slack for the next half-hour workflow.
MAX_AGE = 4 * 3600
MAX_BATCH = 2
MAX_PENDING = 32


def safe_url(value):
    if not isinstance(value, str) or len(value) > 4000:
        return False
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        return (parts.scheme == "https" and parts.netloc == host
                and host.endswith((".cdninstagram.com", ".fbcdn.net"))
                and not parts.fragment and bool(parts.path)
                and not any(key.casefold() in {"access_token", "token", "api_key", "authorization", "password"}
                            for key, _ in parse_qsl(parts.query, keep_blank_values=True)))
    except ValueError:
        return False


def capture(row, reel_url):
    """Only the displayUrl supplied in this same official actor result is accepted."""
    source = originals.source_key(reel_url)
    code = row.get("shortCode")
    url = row.get("displayUrl")
    if (not source.startswith("instagram:")
            or str(row.get("ownerUsername", "")).casefold() != "footballiapp"
            or (row.get("url") and originals.source_key(row["url"]) != source)
            or (code is not None and source != f"instagram:{code}")
            or not safe_url(url)):
        return None
    return {"source_id": source, "url": url}


def verified(candidate):
    info = candidate.get("instagram_cover")
    key = telegram.source_id(candidate)
    if (not isinstance(info, dict) or set(info) != {"source_id", "url"}
            or candidate.get("source") != "instagram" or not key.startswith("instagram:")
            or str((candidate.get("source_metadata") or {}).get("ownerUsername", "")).casefold() != "footballiapp"
            or info["source_id"] != key or not safe_url(info["url"])
            or candidate.get("poster_url") != info["url"]):
        return None
    return info


def replace_from_refresh(candidate, fresh):
    """Replace provenance as a unit; a missing or mismatched refresh clears it."""
    same_source = telegram.source_id(candidate) == telegram.source_id(fresh)
    info = verified(fresh) if same_source else None
    candidate.pop("instagram_cover", None)
    if info:
        candidate["instagram_cover"] = dict(info)
        candidate["poster_url"] = info["url"]
    elif candidate.get("is_short"):
        # No appropriate image for this Short. Never carry a prior cover
        # forward after the source response has changed or omitted it.
        candidate["poster_url"] = ""
    return bool(info)


def schedule(state, video_id, candidate, card):
    cover = verified(candidate)
    meta = state.get("published_metadata", {}).get(video_id, {})
    if (not cover or meta.get("format") != "short" or meta.get("publication_route") != "telegram_review"
            or card.get("status") != "published" or card.get("video_id") != video_id
            or not telegram.owner_approval(cover["source_id"], {**card, "status": "approved"})):
        return False
    pending = state.setdefault("instagram_cover_pending", {})
    if not isinstance(pending, dict) or video_id in pending or len(pending) >= MAX_PENDING:
        return False
    # The public CDN URL is the same one already supplied as poster_url in the
    # queue. Retain it only while this post-upload task is pending, never log it.
    pending[video_id] = {"source_id": cover["source_id"], "url": cover["url"],
                         "sha256": card["sha256"], "created_at": time.time(),
                         "checks": 0, "next_check": 0}
    return True


def _download(url, path, deadline):
    if not safe_url(url):
        return None, "invalid_source"
    try:
        remaining = deadline - time.monotonic()
        if remaining < 12:
            return None, "download_deferred"
        with requests.get(url, stream=True, allow_redirects=False, timeout=(4, 5)) as response:
            if response.status_code != 200:
                return None, "download_rejected" if response.status_code < 500 and response.status_code != 429 else "download_retry"
            size = response.headers.get("Content-Length")
            if size and int(size) > MAX_BYTES:
                return None, "image_too_large"
            total = 0
            with open(path, "wb") as output:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if time.monotonic() > deadline - 6:
                        return None, "download_retry"
                    total += len(chunk)
                    if total > MAX_BYTES:
                        return None, "image_too_large"
                    output.write(chunk)
        if total < 4:
            return None, "invalid_image"
        with Image.open(path) as image:
            fmt = image.format
            if (fmt not in {"JPEG", "PNG"} or image.width * image.height > MAX_PIXELS
                    or getattr(image, "is_animated", False)):
                return None, "unsupported_image"
            image.verify()
        with Image.open(path) as image:
            image.load()  # Decode for integrity only; the original file stays unchanged.
        return ("image/jpeg" if fmt == "JPEG" else "image/png"), ""
    except requests.RequestException:
        return None, "download_retry"
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, "invalid_image"


def _authorized(state, video_id, item):
    source = item.get("source_id")
    if not isinstance(source, str) or not source.startswith("instagram:") or not safe_url(item.get("url")):
        return False
    meta = state.get("published_metadata", {}).get(video_id, {})
    card = state.get("telegram_review", {}).get("items", {}).get(source, {})
    return (meta.get("format") == "short" and meta.get("source") == "instagram"
            and meta.get("publication_route") == "telegram_review"
            and originals.source_key(meta.get("source_url")) == source
            and card.get("status") == "published" and card.get("video_id") == video_id
            and card.get("sha256") == item.get("sha256")
            and bool(telegram.owner_approval(source, {**card, "status":"approved"})))


@contextmanager
def _bounded_transport(youtube):
    """Use a short timeout solely for optional cover API calls."""
    http = getattr(youtube, "_http", None)
    transport = getattr(http, "http", http)
    previous = getattr(transport, "timeout", None)
    changed = transport is not None and hasattr(transport, "timeout")
    if changed:
        transport.timeout = 8
    try:
        yield
    finally:
        if changed:
            transport.timeout = previous


def process(youtube, state, directory, deadline, save, checkpoint):
    """No sleep, no new media fetch, no write until the owned Short is processed."""
    pending = state.get("instagram_cover_pending", {})
    if not isinstance(pending, dict) or not pending:
        return
    now = time.time()
    due = []
    def finish(ident, outcome):
        pending.pop(ident, None)
        metadata = state.get("published_metadata", {}).get(ident)
        if metadata:
            metadata["thumbnail"] = {"source": "instagram_original" if outcome == "accepted" else "youtube_default",
                                     "outcome": outcome}
        print(f"[IG-COVER] {outcome}.")
        save(state)

    for ident, item in list(pending.items()):
        if not isinstance(item, dict):
            finish(ident, "identity_unverified")
        elif item.get("sending"):
            finish(ident, "write_unconfirmed")
        elif not _authorized(state, ident, item):
            finish(ident, "identity_unverified")
        elif now - item.get("created_at", 0) > MAX_AGE or item.get("checks", 0) >= MAX_CHECKS:
            finish(ident, "check_budget_exhausted")
        elif item.get("next_check", 0) <= now:
            due.append(ident)
    if not due or deadline - time.monotonic() < 45:
        return
    due = due[:MAX_BATCH]
    for ident in due:
        pending[ident]["checks"] += 1
        pending[ident]["next_check"] = now + RETRY_SECONDS
    save(state)
    try:
        with _bounded_transport(youtube):
            response = youtube.videos().list(part="processingDetails,status", id=",".join(due)).execute(num_retries=0)
    except Exception:
        print("[IG-COVER] processing_check_failed.")
        return
    rows = response.get("items", []) if isinstance(response, dict) else []
    for ident in due:
        if deadline - time.monotonic() < 35:
            break
        matches = [row for row in rows if row.get("id") == ident]
        if len(matches) != 1:
            continue
        row = matches[0]
        processing = row.get("processingDetails", {}).get("processingStatus")
        if processing in {"failed", "terminated"}:
            finish(ident, "processing_failed")
            continue
        if processing != "succeeded":
            continue
        if row.get("status", {}).get("privacyStatus") != "public":
            finish(ident, "not_public")
            continue
        item = pending[ident]
        path = os.path.join(directory, "instagram-original-cover.bin")
        try:
            mimetype, reason = _download(item["url"], path, min(deadline - 12, time.monotonic() + 18))
            if reason:
                if reason not in {"download_retry", "download_deferred"}:
                    finish(ident, reason)
                continue
            if deadline - time.monotonic() < 12:
                continue
            # Persist intent before the non-idempotent external call. If the
            # response is lost, never issue another thumbnail write.
            item["sending"] = True
            try:
                checkpoint(state)
            except Exception:
                item.pop("sending", None)
                print("[IG-COVER] checkpoint_failed.")
                return
            try:
                with _bounded_transport(youtube):
                    youtube.thumbnails().set(videoId=ident, media_body=MediaFileUpload(
                        path, mimetype=mimetype, resumable=False)).execute(num_retries=0)
            except HttpError as exc:
                status = getattr(exc.resp, "status", None)
                finish(ident, "api_rejected" if status in {400,401,403,404,413,429} else "write_unconfirmed")
            except Exception:
                finish(ident, "write_unconfirmed")
            else:
                finish(ident, "accepted")
            return  # At most one thumbnail write per run.
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
