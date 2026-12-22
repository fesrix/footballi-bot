"""One reviewed pre-insert incident. Never infer permission from an empty search."""

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone

import originals_policy as originals
import telegram_review as telegram


SOURCE = "footballi:1084071"
CHANNEL = "UCPGCQK4sFYpENqfP_ssCtoQ"
# Independent review: run 51089540191 job 157755705175 on 23a18f2 failed at
# footballi_uploader.py:2411 (checkpoint), before line 2412 (insert).
# Bind that attestation to the saved attempt at e3eba3a05d1422ba6712a4cc6654f477ae223b01.
# No registration via Telegram, environment, or user-supplied hashes.
PROOF = "95b3f288b9796b9b92d532c5b18871fee7e95cf817e06f94f428b8fa22e6f740"
BEFORE = datetime(2026, 12, 22, 14, 50, tzinfo=timezone.utc)


def fingerprint(record, item):
    # These four fields change during normal notice delivery and queue scans.
    payload = [{k: v for k, v in record.items() if k not in ("notice", "result")},
               {k: v for k, v in item.items() if k not in ("attempt_count", "originals_decision")}]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def deferred(record):
    run = (record or {}).get("preinsert_retry_run")
    return bool(run and run == os.getenv("GITHUB_RUN_ID"))


def eligible(state):
    records = state["telegram_review"]["items"]
    record = records[SOURCE]
    approval = telegram.owner_approval(SOURCE, record)
    rows = [p for p in state["pending_queue"] if telegram.source_id(p) == SOURCE]
    if (len(rows) != 1 or not approval or approval["route"] != "telegram_review"
            or record["status"] != "upload_uncertain" or "preinsert_retry_run" in record
            or record.get("upload_reconciliation") != "website_source_tag_v1"
            or SOURCE in state.get("originals_exclusions", {})
            or any(telegram.source_id(p) == SOURCE for p in state.get("originals_waiting", []))
            or any(k != SOURCE and r.get("sha256") == record["sha256"] for k, r in records.items())):
        return None
    item = rows[0]
    if (item.get("exact_mp4") is not True or item.get("source") != "footballi_web"
            or fingerprint(record, item) != PROOF
            or any(item["mp4_url"] in state.get(k, []) for k in ("seen_mp4s", "uploaded_mp4s"))
            or any(originals.source_key(url) == SOURCE for k in ("uploaded_urls", "rejected_urls")
                   for url in state.get(k, []))
            or any(SOURCE in json.dumps(row) or "/video/1084071" in json.dumps(row)
                   for row in state.get("published_metadata", {}).values())):
        return None
    return record, item


def title_key(text):
    return re.sub(r'[\W_]', '', text.replace("ي", "ی").replace("ك", "ک")).casefold()


def absent(client, record, item):
    """Scan the owner's uploads, including non-public rows, through the incident."""
    deadline = time.monotonic() + 45
    channels = client.channels().list(part="contentDetails", mine=True).execute(num_retries=0)
    channel, = channels["items"]
    if channel["id"] != CHANNEL or channels.get("nextPageToken"):
        return False
    uploads = channel["contentDetails"]["relatedPlaylists"]["uploads"]
    token = None
    seen = set()
    previous = datetime.now(timezone.utc)
    marker = "FootballiUpload" + record["button_id"]
    for _ in range(4):
        if not uploads or time.monotonic() >= deadline:
            return False
        page = client.playlistItems().list(part="snippet,contentDetails", playlistId=uploads,
                                           maxResults=50, pageToken=token).execute(num_retries=0)
        ids = set()
        for row in page["items"]:
            video = row["contentDetails"]["videoId"]
            stamp = datetime.fromisoformat(row["snippet"]["publishedAt"].replace("Z", "+00:00"))
            if (row["snippet"]["position"] != len(seen) or stamp > previous or video in seen
                    or not re.fullmatch(r"[\w-]{11}", video, re.ASCII)):
                return False
            ids.add(video)
            seen.add(video)
            previous = stamp
        if not ids or time.monotonic() >= deadline:
            return False
        batch = client.videos().list(part="snippet,status", id=",".join(sorted(ids))).execute(num_retries=0)
        for video in batch["items"]:
            ids.remove(video["id"])
            snippet = video["snippet"]
            if (snippet["channelId"] != CHANNEL or video["status"]["privacyStatus"] not in
                    {"private", "unlisted", "public"} or not isinstance(snippet["description"], str)
                    or not isinstance(snippet["tags"], list) or not snippet["tags"]
                    or not all(isinstance(tag, str) for tag in snippet["tags"])
                    or marker in snippet["tags"] or record["button_id"] in snippet["description"]
                    or "/video/1084071" in snippet["description"]
                    or not title_key(snippet["title"]) or title_key(item["title"]) in title_key(snippet["title"])):
                return False
        if ids or batch.get("nextPageToken") or time.monotonic() >= deadline:
            return False
        if previous < BEFORE:
            return True
        token = page.get("nextPageToken")
        if not token:
            break
    return False


def request(state, client_factory):
    run = os.getenv("GITHUB_RUN_ID", "")
    blocked = "بازیابی انجام نشد. وضعیت تأیید یا سابقهٔ انتشار قطعی نیست."
    if (os.getenv("GITHUB_WORKFLOW_REF") != "fesrix/footballi-bot/.github/workflows/uploader.yml@refs/heads/main"
            or os.getenv("GITHUB_REF") != "refs/heads/main" or not re.fullmatch("[1-9][0-9]*", run)
            or os.getenv("FOOTBALLI_TELEGRAM_CHECKPOINT") != "true" or telegram.preview_only()
            or not originals.originals_only()):
        return blocked
    try:
        pair = eligible(state)
        if not pair or not absent(client_factory(), *pair):
            return blocked
    except Exception:
        print("[RECOVERY] Incomplete evidence or owner upload scan. No retry authorized.")
        return blocked
    record, item = pair
    record.update(status="approved", preinsert_retry_run=run)
    record.pop("upload_reconciliation")
    record.pop("notice", None)
    record["result"] = "برای بررسی مجدد از اجرای بعدی در صف قرار گرفت."
    item.pop("pending_publication_measurement", None)
    item["download_failures"] = 1  # Restore the pre-attempt large-transfer route.
    return record["result"]
