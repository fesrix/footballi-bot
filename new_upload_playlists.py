"""Assign confirmed new bot uploads to the two approved archive destinations."""

import json
import os
import re
import subprocess
import time

from archive_playlist_state import GitArchiveState
from archive_playlist_worker import (
    DATA_ERRORS, MANIFEST, MANUAL_WORKFLOW, ReviewRequired, Worker, classifier,
    contains_source_instruction, owned_public, topic_evidence,
)


DESTINATIONS = {"abadan": "PLMrof-hwr2Uk", "memories": "PLKYOAk4Yilsc"}
QUEUE_CAP = 24
BATCH_CAP = 2
ATTEMPT_CAP = 4
RETRY_SECONDS = 1800
ABADAN_ROLE = re.compile(r"(?:سرمربی|مربی|بازیکن|کاپیتان|مدیرعامل) (?:تیم |باشگاه )?صنعت نفت")
ABADAN_COVERAGE = re.compile(
    r"^(?:نشست خبری|کنفرانس خبری|مصاحبه(?: با)?|گفت و گو(?: با)?) (?:تیم |باشگاه )?صنعت نفت(?: |$)"
)


def trusted_workflow():
    return (os.getenv("GITHUB_WORKFLOW_REF") == MANUAL_WORKFLOW
            and os.getenv("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
            and os.getenv("GITHUB_REF") == "refs/heads/main")


def source_evidence(title, editorial):
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or contains_source_instruction(title):
        return ""
    normalized = classifier.norm(title)
    if any(classifier.contains(normalized, phrase) for phrase in ("نه خاطرات", "شایعه", "تکذیب")):
        return ""
    targets, uncertain = topic_evidence(title)
    if "memories" in targets:
        return title
    if not (ABADAN_ROLE.search(normalized) or ABADAN_COVERAGE.match(normalized)):
        return ""
    if "abadan" in targets or "abadan" in uncertain:
        return title
    # An independent editorial lead can verify the interview format when the title
    # already names a club role. It may not introduce another team's interview.
    if isinstance(editorial, str) and len(editorial) <= 160:
        direct, _ = topic_evidence(editorial)
        editorial_text = classifier.norm(editorial)
        if "abadan" in direct and (ABADAN_ROLE.search(editorial_text) or ABADAN_COVERAGE.match(editorial_text)):
            return editorial
    return ""


def record_confirmed_upload(state, video_id, title, editorial="", *, trusted_source):
    if not trusted_workflow() or not isinstance(video_id, str) or not classifier.ID.fullmatch(video_id):
        return
    if trusted_source and (evidence := source_evidence(title, editorial)):
        queue = state.setdefault("new_upload_playlists", {})
        if len(queue) < QUEUE_CAP:
            queue.setdefault(video_id, {"evidence": evidence, "attempts": 0, "retry_at": 0})


def assign(worker, video_id, item, targets):
    if not worker.videos([video_id]):
        return False
    evidence = item["evidence"]
    direct, uncertain = topic_evidence(evidence)
    keys = set(direct) & DESTINATIONS.keys()
    if "abadan" in uncertain and "abadan" in targets:
        keys.update(key for key, _ in worker.classifications(
            {video_id: {"snippet": {"title": evidence}}}, {"abadan": targets["abadan"]}))
        if not keys and worker.ai_enabled and video_id not in worker.state.get("classification", {}):
            return False
    elif "abadan" in uncertain:
        return False
    if not keys:
        # A validated refusal is final. An unavailable provider is retried above.
        print("[NEW-PLAYLISTS] No supported assignment; left for review.")
        return True
    for key in sorted(keys):
        playlist_id = targets.get(key)
        if not playlist_id:
            return False
        if worker.present(playlist_id, video_id):
            continue
        intent = {"kind": "insert", "playlist": playlist_id, "video": video_id}
        request = worker.youtube.playlistItems().insert(part="snippet", body={"snippet": {
            "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }})
        if not worker.write(intent, request):
            return False
    return True


def process(state, get_client, save, *, now=None):
    if not trusted_workflow() or os.getenv("FOOTBALLI_NEW_UPLOAD_PLAYLISTS_LIVE") != "true":
        return
    queue = state.get("new_upload_playlists", {})
    now = int(time.time()) if now is None else now
    ready = [(key, item) for key, item in queue.items() if item["retry_at"] <= now][:BATCH_CAP]
    if not ready:
        return

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    store = GitArchiveState()
    worker = Worker(get_client(), store.data, store.save, "new", manifest)
    channel = worker.read(worker.youtube.channels().list(part="id", mine=True))["items"]
    if len(channel) != 1 or channel[0]["id"] != classifier.CHANNEL_ID:
        print("[NEW-PLAYLISTS] Wrong authenticated channel; deferred.")
        return
    worker.settle()
    candidates = worker.read(worker.youtube.playlists().list(
        part="snippet,status", id=",".join(DESTINATIONS.values()), maxResults=2))["items"]
    targets = {key: playlist_id for key, playlist_id in DESTINATIONS.items()
               if sum(row["id"] == playlist_id and owned_public(row)
                      and classifier.norm(row["snippet"]["title"]) == classifier.norm(manifest[key]["title"])
                      for row in candidates) == 1}
    for video_id, item in ready:
        if item["attempts"] >= ATTEMPT_CAP:
            leave_for_review(queue, state, video_id, save)
            continue
        item["attempts"] += 1
        item["retry_at"] = now + RETRY_SECONDS
        save(state)
        if assign(worker, video_id, item, targets):
            queue.pop(video_id)
            save(state)
        elif item["attempts"] >= ATTEMPT_CAP:
            leave_for_review(queue, state, video_id, save)
    store.save(store.data)
    print(f"[NEW-PLAYLISTS] Checked {len(ready)} new upload(s), {worker.writes} write attempt(s).")


def leave_for_review(queue, state, video_id, save):
    history = state.setdefault("new_upload_playlist_review", [])
    history.append(video_id)
    del history[:-QUEUE_CAP]
    queue.pop(video_id)
    save(state)
    print("[NEW-PLAYLISTS] Attempt limit reached; left for review.")


def main():
    from footballi_uploader import get_youtube_client, load_state, save_state

    try:
        process(load_state(), get_youtube_client, save_state)
    except (ReviewRequired, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, *DATA_ERRORS) as exc:
        print(f"[NEW-PLAYLISTS] Deferred ({type(exc).__name__}).")


if __name__ == "__main__":
    main()
