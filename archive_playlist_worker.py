"""Bounded, opt-in organizer for explicitly approved Footballi playlists."""
import argparse
import hashlib
import json
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

import dynamic_playlists as classifier
from source_packaging import contains_source_instruction


MANIFEST = Path(__file__).with_name("approved_archive_playlists.json")
PROGRESS = Path("archive_playlist_progress.json")
READ_CAP = 48
WRITE_CAP = 3
PAGE_SIZE = 20
CACHE_CAP = 500
DATA_ERRORS = (HttpError, HttpLib2Error, OSError, ValueError)


class ReviewRequired(Exception):
    pass


def owned_public(row):
    return (row.get("snippet", {}).get("channelId") == classifier.CHANNEL_ID
            and row.get("status", {}).get("privacyStatus") == "public")


def resolve_target(key, spec, inventory):
    title = classifier.norm(spec["title"])
    if "id" in spec:
        matches = [row for row in inventory if row["id"] == spec["id"]]
    else:
        matches = [row for row in inventory if classifier.norm(row["snippet"]["title"]) == title]
    if len(matches) == 1 and owned_public(matches[0]) and classifier.norm(matches[0]["snippet"]["title"]) == title:
        return matches[0]["id"], "existing"
    if matches or "id" in spec:
        return None, "review: missing, ambiguous or non-public target"
    near_signals = {"abadan": ("صنعت نفت", "نفت آبادان"),
                    "memories": ("خاطرات", "چهره های فوتبال")}
    if any(classifier.contains(classifier.norm(row["snippet"]["title"]), phrase)
           for row in inventory for phrase in near_signals.get(key, ())):
        return None, "review: similar playlist exists"
    return None, "approved_creation"


def topic_evidence(title):
    if not isinstance(title, str) or len(title) > 160 or not title.strip() or contains_source_instruction(title):
        return [], []
    text = classifier.norm(title)
    matches = lambda phrases: any(classifier.contains(text, phrase) for phrase in phrases)
    targets = []
    uncertain = []
    if matches(("هواداران", "تماشاگران", "روی سکوها", "هوادار")) and matches(
            ("ورزشگاه", "استادیوم", "سکوها", "دیدار", "بازی")):
        targets.append("stands")
    if matches(("خاطرات", "نوستالژی", "تصاویر آرشیوی", "مرور کارنامه")) and matches(
            ("فوتبال", "فوتبالی", "بازیکن", "پیشکسوت", "تیم ملی")):
        targets.append("memories")
    clubs = classifier.clubs_in_text(title)
    if ("صنعت نفت" in clubs and not matches(("سابق", "پیشین"))
            and matches(classifier.TOPIC_EVIDENCE["interview"] + classifier.TOPIC_EVIDENCE["press"])):
        (targets if clubs == {"صنعت نفت"} else uncertain).append("abadan")
    return targets, uncertain


class Worker:
    def __init__(self, youtube, state, persist, mode, manifest):
        self.youtube, self.state, self.persist, self.mode = youtube, state, persist, mode
        self.manifest = manifest
        self.reads = self.writes = 0
        self.summary = {"mode": mode, "targets": {}, "missing": [], "review": [], "added": 0}
        self.ai_enabled = bool(os.getenv("GEMINI_API_KEY") or os.getenv("ARVAN_API_KEY"))

    def read(self, request):
        if self.reads >= READ_CAP:
            raise ReviewRequired("read budget exhausted")
        self.reads += 1
        return request.execute(num_retries=0)

    def inventory(self):
        playlists, token = [], None
        for _ in range(10):
            page = self.read(self.youtube.playlists().list(
                mine=True, part="snippet,status", maxResults=50, pageToken=token))
            playlists.extend(page["items"])
            token = page.get("nextPageToken")
            if not token:
                return playlists
        raise ReviewRequired("playlist inventory incomplete")

    def videos(self, ids):
        if not ids:
            return {}
        if len(ids) > 50 or not all(isinstance(i, str) and classifier.ID.fullmatch(i) for i in ids):
            raise ReviewRequired("invalid video identifiers")
        rows = self.read(self.youtube.videos().list(part="snippet,status", id=",".join(ids)))["items"]
        return {row["id"]: row for row in rows if row["id"] in ids and owned_public(row)}

    def present(self, playlist, video):
        return bool(self.read(self.youtube.playlistItems().list(
            part="id", playlistId=playlist, videoId=video, maxResults=1))["items"])

    def confirmed(self, intent):
        if intent["kind"] == "insert":
            return self.present(intent["playlist"], intent["video"])
        key = intent["target"]
        if key not in self.manifest:
            raise ReviewRequired("unknown pending target")
        _, result = resolve_target(key, self.manifest[key], self.inventory())
        return result == "existing"

    def settle(self):
        if intent := self.state.get("pending_write"):
            if not self.confirmed(intent):
                raise ReviewRequired("unconfirmed write; check playlist before resetting the checkpoint")
            if self.mode != "report":
                self.state.pop("pending_write")
                self.persist(self.state)

    def write(self, intent, request):
        if self.mode == "report" or self.writes >= WRITE_CAP:
            return False
        self.state["pending_write"] = intent
        self.persist(self.state)
        self.writes += 1
        try:
            result = request.execute(num_retries=0)
        except DATA_ERRORS:
            result = None
        if not isinstance(result, dict) or not result.get("id"):
            try:
                confirmed = self.confirmed(intent)
            except DATA_ERRORS:
                confirmed = False
            if not confirmed:
                raise ReviewRequired("write result uncertain; awaiting verified readback") from None
        self.state.pop("pending_write")
        self.persist(self.state)
        return True

    def target_rows(self, inventory):
        targets = {}
        for key, spec in self.manifest.items():
            playlist, status = resolve_target(key, spec, inventory)
            self.summary["targets"][key] = status
            if playlist:
                targets[key] = playlist
        return targets

    def apply(self, targets, wanted):
        complete = True
        for key, video in wanted:
            if key not in targets:
                self.summary["review"].append([key, video, "target unavailable"])
                continue
            playlist = targets[key]
            if [key, video] in self.summary["missing"] or self.present(playlist, video):
                continue
            self.summary["missing"].append([key, video])
            if self.mode == "report":
                continue
            if not self.write({"kind": "insert", "playlist": playlist, "video": video},
                              self.youtube.playlistItems().insert(part="snippet", body={"snippet": {
                                  "playlistId": playlist,
                                  "resourceId": {"kind": "youtube#video", "videoId": video}}})):
                complete = False
                break
            self.summary["added"] += 1
        return complete

    def seed(self, targets):
        owned = self.videos(sorted({video for spec in self.manifest.values() for video in spec["videos"]}))
        if self.mode == "manifest":
            for key, spec in self.manifest.items():
                if self.summary["targets"][key] != "approved_creation" or not set(spec["videos"]) <= owned.keys():
                    continue
                if self.writes >= WRITE_CAP:
                    break
                self.write({"kind": "create", "target": key}, self.youtube.playlists().insert(
                    part="snippet,status", body={"snippet": {"title": spec["title"]},
                                                 "status": {"privacyStatus": "public"}}))
                targets.update(self.target_rows(self.inventory()))
        wanted = []
        for key, spec in self.manifest.items():
            for video in spec["videos"]:
                if video in owned:
                    wanted.append((key, video))
                else:
                    self.summary["review"].append([key, video, "not verified public and owned"])
        self.apply(targets, wanted)

    def classifications(self, owned, targets):
        wanted, batch = [], []
        suggestions = defaultdict(list)
        cache = self.state.setdefault("classification", {})
        for video, row in owned.items():
            title = row["snippet"].get("title")
            evidence, uncertain = topic_evidence(title)
            if evidence:
                wanted.extend((key, video) for key in evidence)
            elif uncertain and "abadan" in targets:
                fingerprint = hashlib.sha256(f"1:{title}".encode()).hexdigest()
                previous = cache.get(video)
                if previous and previous["fingerprint"] == fingerprint:
                    if previous["abadan"]:
                        wanted.append(("abadan", video))
                    else:
                        self.summary["review"].append([video, "ambiguous topic"])
                elif self.ai_enabled and len(batch) < 4:
                    batch.append((fingerprint, {"id": video, "title": title, "fixture_teams": "",
                                                "allowed_clubs": ["صنعت نفت"]}))
                else:
                    self.summary["review"].append([video, "ambiguous topic"])
            else:
                self.summary["review"].append([video, "no approved topic evidence"])
                if isinstance(title, str) and len(title) <= 160 and not contains_source_instruction(title):
                    topical = [topic for topic, signals in classifier.TOPIC_EVIDENCE.items()
                               if any(classifier.contains(classifier.norm(title), signal) for signal in signals)]
                    if len(topical) == 1:
                        suggestions[topical[0]].append(video)
        self.summary["proposed"] = [{"title": classifier.TOPICS[topic][1], "examples": ids[:5]}
                                    for topic, ids in suggestions.items() if len(ids) >= 3]
        if batch:
            decisions = classifier.request_classification([item for _, item in batch], max_calls=1, token_limit=600)
            for fingerprint, item in batch:
                video = item["id"]
                decision = classifier.validate_classification(item, (decisions or {}).get(video))
                allowed = bool(decision and decision["clubs"] == ["صنعت نفت"]
                               and decision["topic"] in {"press", "interview"})
                # Cache completed responses, even a refusal, for this title.
                # A provider outage can be retried on a later archive pass.
                if decisions is not None:
                    cache[video] = {"fingerprint": fingerprint, "abadan": allowed}
                if allowed:
                    wanted.append(("abadan", video))
                    continue
                self.summary["review"].append([video, "unconfirmed AI classification"])
            while len(cache) > CACHE_CAP:
                del cache[next(iter(cache))]
        return wanted

    def archive(self, uploads, targets):
        name = "report_cursor" if self.mode == "report" else "apply_cursor"
        token = self.state.get(name)
        try:
            page = self.read(self.youtube.playlistItems().list(
                playlistId=uploads, part="contentDetails", maxResults=PAGE_SIZE, pageToken=token))
        except HttpError as exc:
            if token and exc.resp.status == 400 and classifier.youtube_error_reason(exc) == "invalidPageToken":
                self.state.pop(name, None)
                self.persist(self.state)
                return
            raise
        ids = list(dict.fromkeys(row.get("contentDetails", {}).get("videoId") for row in page["items"]))
        owned = self.videos([i for i in ids if isinstance(i, str) and classifier.ID.fullmatch(i)])
        if self.apply(targets, self.classifications(owned, targets)):
            self.state[name] = page.get("nextPageToken")
        self.persist(self.state)

    def run(self):
        try:
            rows = self.read(self.youtube.channels().list(part="id,contentDetails", mine=True))["items"]
            if len(rows) != 1 or rows[0]["id"] != classifier.CHANNEL_ID:
                raise ReviewRequired("wrong authenticated channel")
            self.settle()
            targets = self.target_rows(self.inventory())
            if self.mode in {"report", "manifest"}:
                self.seed(targets)
            if self.mode != "manifest":
                self.archive(rows[0]["contentDetails"]["relatedPlaylists"]["uploads"], targets)
            self.summary["status"] = "checked"
        except ReviewRequired as exc:
            self.summary["status"] = str(exc)
        except (KeyError, TypeError, *DATA_ERRORS) as exc:
            self.summary["status"] = f"deferred ({type(exc).__name__})"
        self.summary.update(reads=self.reads, writes=self.writes)
        return self.summary


def checkpoint(path, state, remote):
    previous = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    if data != previous:
        temp = path.with_suffix(".tmp")
        temp.write_text(data, encoding="utf-8")
        temp.replace(path)
    if remote:
        subprocess.run(["git", "add", "--", str(path)], check=True, timeout=10)
        result = subprocess.run(["git", "diff", "--cached", "--quiet", "--", str(path)], timeout=10)
        if result.returncode == 1:
            subprocess.run(["git", "commit", "-m", "Checkpoint archive playlist worker [skip ci]", "--", str(path)],
                           check=True, timeout=15)
            subprocess.run(["git", "push", "origin", "HEAD:main"], check=True, timeout=25)
        elif result.returncode:
            raise RuntimeError("Could not inspect archive checkpoint")


def main(argv=None):
    from footballi_uploader import get_youtube_client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("report", "manifest", "maintain"), default="report")
    parser.add_argument("--remote-checkpoint", action="store_true")
    args = parser.parse_args(argv)
    if args.mode != "report" and os.getenv("FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES") != "true":
        parser.error("Playlist writes require FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES=true.")
    state = json.loads(PROGRESS.read_text(encoding="utf-8")) if PROGRESS.exists() else {}
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    summary = Worker(get_youtube_client(), state,
                     lambda value: checkpoint(PROGRESS, value, args.remote_checkpoint),
                     args.mode, manifest).run()
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
