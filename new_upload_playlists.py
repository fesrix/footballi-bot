"""Assign confirmed new bot uploads to the approved post-upload destinations."""

import json
import os
import re
import subprocess
import time

from config import FUTSAL_TITLE, FUTSAL_ID, COACH_PRESS_TITLE, COACH_PRESS_ID
from archive_playlist_state import GitArchiveState
from archive_playlist_worker import (
    DATA_ERRORS, MANIFEST, MANUAL_WORKFLOW, ReviewRequired, Worker, classifier,
    contains_source_instruction, owned_public, topic_evidence,
)


DESTINATIONS = {"abadan": "PLMrof-hwr2Uk", "memories": "PLKYOAk4Yilsc"}
DESTINATIONS["futsal"] = FUTSAL_ID
DESTINATIONS["coach_press"] = COACH_PRESS_ID
QUEUE_CAP = 24
BATCH_CAP = 2
ATTEMPT_CAP = 4
RETRY_SECONDS = 1800
ABADAN_ROLE = re.compile(r"(?:سرمربی|مربی|بازیکن|کاپیتان|مدیرعامل) (?:تیم |باشگاه )?صنعت نفت")
ABADAN_COVERAGE = re.compile(
    r"^(?:نشست خبری|کنفرانس خبری|مصاحبه(?: با)?|گفت و گو(?: با)?) "
    r"(?:(?:تیم|باشگاه) صنعت نفت|صنعت نفت آبادان)(?: |$)"
)


# Only promote a two-club headline when the second club occupies the
# complete opponent slot. Keep the archive worker's broader rules separate.
MATCH_COVERAGE = re.compile(
    r"(?:نشست خبری|کنفرانس خبری|مصاحبه(?: با)?|گفت و گو(?: با)?) "
    r"(?P<speaker>(?:[آ-ی]+ ){0,4})" + ABADAN_ROLE.pattern +
    r"(?: آبادان)? (?:پس از|بعد از|پیش از|قبل از) "
    r"(?:تساوی|پیروزی|برد|شکست|بازی|دیدار|مسابقه) (?:با|مقابل|برابر) (?P<opponent>.+)"
)


def attributed_opponent(title):
    match = MATCH_COVERAGE.fullmatch(classifier.norm(title))
    if not match:
        return False
    speaker = match["speaker"]
    if classifier.clubs_in_text(speaker) or any(classifier.contains(speaker, word) for word in (
            "و", "درباره", "علیه", "نه", "بدون", "با", "سرمربی", "مربی", "بازیکن", "کاپیتان", "مدیرعامل")):
        return False
    opponents = classifier.clubs_in_text(match["opponent"])
    return (len(opponents) == 1 and "صنعت نفت" not in opponents
            and any(match["opponent"] == classifier.norm(alias)
                    for alias in classifier.CLUBS[next(iter(opponents))]))


def conflicting_subject(text):
    role = ABADAN_ROLE.search(text)
    return (classifier.contains(text, "صنعت نفت و گاز")
            or bool(role and classifier.clubs_in_text(text[:role.start()]) - {"صنعت نفت"}))


def trusted_workflow():
    return (os.getenv("GITHUB_WORKFLOW_REF") == MANUAL_WORKFLOW
            and os.getenv("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
            and os.getenv("GITHUB_REF") == "refs/heads/main")


def iran_futsal(title):
    """Require competition evidence or both clubs in a match, never just a person."""
    if not isinstance(title, str) or len(title) > 160 or contains_source_instruction(title):
        return False
    text = classifier.norm(title)
    if any(classifier.contains(text, word) for word in (
            "محلی", "محلات", "روستایی", "شهرستان", "شبستر", "شبستری", "جام رمضان",
            "دانش آموزی", "تکذیب", "شایعه", "فوتبال ساحلی", "تیم ملی فوتبال")):
        return False
    # A tail of tags or category labels cannot establish the competition.
    head, sep, rest = title.partition("|")
    if sep:
        if classifier.norm(head) in {"پشت خط", "پشت خط فوتبالی", "ویدیوکست فوتبالی", "ویدیوکست"}:
            head = rest.partition("|")[0]
        text = classifier.norm(head)
    if classifier.contains(text, "فوتسال ایران"):
        return True
    if re.search(r"\b(?:لیگ برتر فوتسال|تیم ملی فوتسال)(?:$| (?:در|با|پس|پیش|بعد|قبل|مقابل|برابر|درباره|بانوان ایران|زنان ایران)\b)", text):
        return True
    text = text.replace("گهرزمین", "گهر زمین").replace("گیتیپسند", "گیتی پسند")
    return (all(classifier.contains(text, team) for team in ("گهر زمین", "گیتی پسند"))
            and any(classifier.contains(text, event) for event in (
                "بازی", "دیدار", "مسابقه", "پیروزی", "تساوی", "شکست", "فوتسال")))


def source_evidence(title, editorial):
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or contains_source_instruction(title):
        return ""
    normalized = classifier.norm(title)
    if any(classifier.contains(normalized, phrase) for phrase in ("نه خاطرات", "شایعه", "تکذیب")):
        return ""
    if iran_futsal(title):
        return title
    targets, uncertain = topic_evidence(title)
    if "memories" in targets:
        return title
    if conflicting_subject(normalized):
        return ""
    if not (ABADAN_ROLE.search(normalized) or ABADAN_COVERAGE.match(normalized)):
        return ""
    if "abadan" in targets or "abadan" in uncertain:
        return title
    # An independent editorial lead can verify the interview format when the title
    # already names a club role. It may not introduce another team's interview.
    if isinstance(editorial, str) and len(editorial) <= 160:
        direct, _ = topic_evidence(editorial)
        editorial_text = classifier.norm(editorial)
        if ("abadan" in direct and not conflicting_subject(editorial_text)
                and (ABADAN_ROLE.search(editorial_text) or ABADAN_COVERAGE.match(editorial_text))):
            return editorial
    return ""


def coach_press(title, editorial):
    """One original lead must establish event, role and match."""
    if not isinstance(title, str) or not title.strip():
        return ""
    texts = (title, editorial if isinstance(editorial, str) else "")
    combined = classifier.norm(" ".join(texts))
    if any(contains_source_instruction(t) or iran_futsal(t) for t in texts):
        return ""
    if any(classifier.contains(combined, word) for word in (
            "فوتسال", "والیبال", "بسکتبال", "پشت خط", "ویدیوکست", "ویدیو کست", "ویدئوکست",
            "میکسدزون", "میکسد زون", "مصاحبه", "گفتگو", "گفت و گو", "لغو", "غیبت",
            "درباره نشست", "واکنش به نشست", "در مورد نشست", "تحلیل نشست", "برگزار نشد")):
        return ""
    for text in texts:
        lead = text.partition("|")[0].strip().splitlines()
        if not lead or len(lead[0]) > 160:
            continue
        line = classifier.norm(lead[0])
        if len(re.findall(r"\b(?:سرمربی|مربی)\b", line)) != 1 or classifier.contains(line, "درباره"):
            continue
        if re.match(r"^(?:نشست|کنفرانس) خبری (?:[آ-ی]+ ){0,5}(?:سرمربی|مربی) "
                    r"(?:[آ-ی]+ ){0,7}(?:پس از|بعد از|قبل از|پیش از) "
                    r"(?:(?:بازی|دیدار|مسابقه)\b|(?:برد|پیروزی|مساوی|تساوی|شکست) (?:با|برابر|مقابل) .+)", line):
            return lead[0]
    return ""


def record_confirmed_upload(state, video_id, title, editorial="", *, trusted_source, programme=False):
    if not trusted_workflow() or not isinstance(video_id, str) or not classifier.ID.fullmatch(video_id):
        return
    if not trusted_source:
        return
    press = "" if programme else coach_press(title, editorial)
    evidence = source_evidence(title, editorial)
    if evidence or press:
        queue = state.setdefault("new_upload_playlists", {})
        if len(queue) < QUEUE_CAP:
            item = {"evidence": evidence, "attempts": 0, "retry_at": 0}
            if press:
                item["coach_press"] = press
            queue.setdefault(video_id, item)
        elif video_id not in queue:
            print("[NEW-PLAYLISTS] queue_capacity_reached")


def assign(worker, video_id, item, targets):
    if not worker.videos([video_id]):
        print("[NEW-PLAYLISTS] video_missing_private_or_unowned")
        return False
    evidence = item["evidence"]
    complete = assign_original(worker, video_id, evidence, targets) if evidence else True
    if coach_press(item.get("coach_press"), ""):
        return insert_matches(worker, video_id, {"coach_press"}, targets) and complete
    return complete


def assign_original(worker, video_id, evidence, targets):
    direct, uncertain = topic_evidence(evidence)
    keys = set(direct) & DESTINATIONS.keys()
    if iran_futsal(evidence):
        keys = {"futsal"}
        uncertain = []
    if ("abadan" in direct or "abadan" in uncertain) and not source_evidence(evidence, ""):
        print("[NEW-PLAYLISTS] conflicting_or_unsupported_subject")
        return True
    if "abadan" in uncertain and "memories" not in keys:
        if "abadan" not in targets:
            print("[NEW-PLAYLISTS] destination_unverified")
            return False
        if attributed_opponent(evidence):
            print("[NEW-PLAYLISTS] attributed_club_role_and_opponent")
            keys.add("abadan")
        else:
            decisions = worker.classifications(
                {video_id: {"snippet": {"title": evidence}}}, {"abadan": targets["abadan"]})
            if ("abadan", video_id) in decisions:
                keys.add("abadan")
            elif not worker.ai_enabled:
                print("[NEW-PLAYLISTS] ambiguous_ai_disabled")
                return False
            elif video_id not in worker.state.get("classification", {}):
                print("[NEW-PLAYLISTS] ambiguous_ai_unavailable")
                return False
            else:
                print("[NEW-PLAYLISTS] ambiguous_not_confirmed")
                return True
    if not keys:
        print("[NEW-PLAYLISTS] no_supported_assignment")
        return True
    return insert_matches(worker, video_id, keys, targets)


def insert_matches(worker, video_id, keys, targets):
    for key in sorted(keys):
        playlist_id = targets.get(key)
        if not playlist_id:
            print("[NEW-PLAYLISTS] destination_unverified")
            return False
        if worker.present(playlist_id, video_id):
            print("[NEW-PLAYLISTS] already_present")
            continue
        intent = {"kind": "insert", "playlist": playlist_id, "video": video_id}
        request = worker.youtube.playlistItems().insert(part="snippet", body={"snippet": {
            "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }})
        if not worker.write(intent, request):
            print("[NEW-PLAYLISTS] write_rejected_or_budget_exhausted")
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
    manifest["futsal"] = {"title": FUTSAL_TITLE, "id": DESTINATIONS["futsal"]}
    manifest["coach_press"] = {"title": COACH_PRESS_TITLE, "id": COACH_PRESS_ID}
    store = GitArchiveState()
    worker = Worker(get_client(), store.data, store.save, "new", manifest)
    channel = worker.read(worker.youtube.channels().list(part="id", mine=True))["items"]
    if len(channel) != 1 or channel[0]["id"] != classifier.CHANNEL_ID:
        print("[NEW-PLAYLISTS] Wrong authenticated channel; deferred.")
        return
    worker.settle()
    candidates = worker.read(worker.youtube.playlists().list(
        part="snippet,status", id=",".join(DESTINATIONS.values()), maxResults=len(DESTINATIONS)))["items"]
    targets = {}
    for key, playlist_id in DESTINATIONS.items():
        rows = [row for row in candidates if row.get("id") == playlist_id]
        if len(rows) != 1:
            reason = "missing_or_duplicate_id"
        elif not owned_public(rows[0]):
            reason = "private_or_unowned"
        elif key in {"futsal", "coach_press"} and rows[0]["snippet"].get("title") != manifest[key]["title"]:
            reason = "title_mismatch"
        elif classifier.norm(rows[0]["snippet"].get("title")) != classifier.norm(manifest[key]["title"]):
            reason = "title_mismatch"
        else:
            targets[key] = playlist_id
            continue
        print(f"[NEW-PLAYLISTS] destination={key} reason={reason}")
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
    from footballi_uploader import get_youtube_client, load_state, save_state, routine_maintenance_due

    try:
        state = load_state()
        if not routine_maintenance_due(state, "new_upload_playlists", routine=False):
            return
        process(state, get_youtube_client, save_state)
    except (ReviewRequired, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, *DATA_ERRORS) as exc:
        print(f"[NEW-PLAYLISTS] Deferred ({type(exc).__name__}).")


if __name__ == "__main__":
    main()
