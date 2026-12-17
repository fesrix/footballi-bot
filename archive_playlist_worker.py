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
from archive_playlist_state import GitArchiveState


MANIFEST = Path(__file__).with_name("approved_archive_playlists.json")
PROGRESS = Path("archive_playlist_progress.json")
LEGACY_STATE = Path("uploaded_matches.json")
READ_CAP = 48
WRITE_CAP = 3
PAGE_SIZE = 20
CACHE_CAP = 500
MANUAL_WORKFLOW = "fesrix/footballi-bot/.github/workflows/uploader.yml@refs/heads/main"
# Pin the approved contents. A changed manifest needs its own reviewed authorization.
MANUAL_MANIFEST_SHA256 = "405d39151e5c22f0ee5756d69dc9e41d39ea40f47141dae0d957554814fd154e"
# Two creations and twelve memberships. Each write costs 50 YouTube quota units.
MANUAL_MANIFEST_WRITES = 14
MANUAL_READ_CAP = 80
QUOTA_REJECTIONS = {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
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
    if any(classifier.archive_similar_title(key, row["snippet"]["title"]) for row in inventory):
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
    def __init__(self, youtube, state, persist, mode, manifest, *, legacy_ids=()):
        self.youtube, self.state, self.mode = youtube, state, mode
        self.persist = persist if mode != "report" else lambda _: None
        self.manifest = manifest
        self.legacy_ids = set(legacy_ids)
        self.legacy_titles = {classifier.norm(title) for spec in classifier.PLAYLIST_DEFINITIONS.values()
                              for title in (spec["title"], *spec.get("legacy_titles", ()))}
        self.rejected_playlists = set()
        self.reads = self.writes = 0
        self.read_cap = MANUAL_READ_CAP if mode == "manual" else READ_CAP
        self.write_cap = MANUAL_MANIFEST_WRITES if mode == "manual" else WRITE_CAP
        self.summary = {"mode": mode, "targets": {}, "missing": [], "review": [], "added": 0,
                        "created": [], "already_present": 0, "playlist_ids": {}}
        self.ai_enabled = mode != "report" and bool(os.getenv("GEMINI_API_KEY") or os.getenv("ARVAN_API_KEY"))

    def read(self, request):
        if self.reads >= self.read_cap:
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
        if self.mode == "report" or self.writes >= self.write_cap:
            return None
        self.state["pending_write"] = intent
        self.persist(self.state)
        self.writes += 1
        try:
            result = request.execute(num_retries=0)
        except HttpError as exc:
            status = exc.resp.status
            reason = classifier.youtube_error_reason(exc)
            if status in {403, 429} and reason in QUOTA_REJECTIONS:
                self.state.pop("pending_write")
                self.persist(self.state)
                raise ReviewRequired("YouTube quota or rate limit reached; run again after it resets") from None
            definitive = intent["kind"] == "insert" and (status, reason) in {
                (404, "videoNotFound"), (404, "playlistNotFound"),
                (400, "playlistOperationUnsupported"), (400, "videoAlreadyInAnotherSeriesPlaylist"),
            }
            if definitive:
                self.state.pop("pending_write")
                self.persist(self.state)
                self.summary["review"].append([intent["playlist"], intent["video"], reason])
                if reason in {"playlistNotFound", "playlistOperationUnsupported"}:
                    self.rejected_playlists.add(intent["playlist"])
                return False
            result = None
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
            if playlist:
                self.summary["playlist_ids"][key] = playlist
            if playlist in self.legacy_ids or classifier.norm(spec["title"]) in self.legacy_titles:
                playlist, status = None, "review: owned by the existing upload playlist route"
            self.summary["targets"][key] = status
            if playlist:
                targets[key] = playlist
        return targets

    def apply(self, targets, wanted):
        complete = True
        for key, video in wanted:
            if key not in targets:
                reason = self.summary["targets"].get(key)
                self.summary["review"].append([key, video, reason or "target unavailable"])
                continue
            playlist = targets[key]
            if playlist in self.rejected_playlists or [key, video] in self.summary["missing"]:
                continue
            try:
                if self.present(playlist, video):
                    self.summary["already_present"] += 1
                    continue
            except HttpError as exc:
                reason = classifier.youtube_error_reason(exc)
                if exc.resp.status != 404 or reason not in {"playlistNotFound", "videoNotFound"}:
                    raise
                self.summary["review"].append([key, video, reason])
                if reason == "playlistNotFound":
                    self.rejected_playlists.add(playlist)
                continue
            self.summary["missing"].append([key, video])
            if self.mode == "report":
                continue
            result = self.write({"kind": "insert", "playlist": playlist, "video": video},
                                self.youtube.playlistItems().insert(part="snippet", body={"snippet": {
                                    "playlistId": playlist,
                                    "resourceId": {"kind": "youtube#video", "videoId": video}}}))
            if result is None:
                self.summary["review"].append([key, video, "write budget exhausted; run again"])
                complete = False
                break
            self.summary["added"] += int(result)
        return complete

    def seed(self, targets):
        owned = self.videos(sorted({video for spec in self.manifest.values() for video in spec["videos"]}))
        if self.mode in {"manifest", "manual"}:
            for key, spec in self.manifest.items():
                if self.summary["targets"][key] != "approved_creation" or not set(spec["videos"]) <= owned.keys():
                    continue
                if self.writes >= self.write_cap:
                    break
                created = self.write({"kind": "create", "target": key}, self.youtube.playlists().insert(
                    part="snippet,status", body={"snippet": {"title": spec["title"]},
                                                 "status": {"privacyStatus": "public"}}))
                targets.update(self.target_rows(self.inventory()))
                if created:
                    self.summary["created"].append(key)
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
            if self.mode in {"report", "manifest", "manual"}:
                self.seed(targets)
            if self.mode == "manual":
                # Finish approved manifest work first. Later clicks can organize one archive page.
                if not self.writes and targets:
                    self.write_cap = WRITE_CAP
                    self.archive(rows[0]["contentDetails"]["relatedPlaylists"]["uploads"], targets)
            elif self.mode != "manifest":
                self.archive(rows[0]["contentDetails"]["relatedPlaylists"]["uploads"], targets)
            self.summary["status"] = "checked"
        except ReviewRequired as exc:
            self.summary["status"] = str(exc)
        except (KeyError, TypeError, *DATA_ERRORS) as exc:
            self.summary["status"] = f"deferred ({type(exc).__name__})"
        self.summary.update(reads=self.reads, writes=self.writes)
        return self.summary


def manual_summary(summary, manifest):
    lines = ["## Archive playlist updates", "",
             f"Status: {summary['status']}",
             f"Created: {len(summary['created'])} · Added: {summary['added']} · Already present: "
             f"{summary['already_present']} · Skipped or proposed for review: {len(summary['review'])}",
             f"YouTube requests: {summary['reads']} reads, {summary['writes']} write attempts", ""]
    for key, status in summary["targets"].items():
        name = manifest[key]["title"]
        playlist = summary["playlist_ids"].get(key, "")
        if re.fullmatch(r"[A-Za-z0-9_-]+", playlist):
            name = f"[{name}](https://www.youtube.com/playlist?list={playlist})"
        lines.append(f"- {name} — {'created' if key in summary['created'] else status}")
    if summary["review"]:
        lines.extend(["", "### Skipped or needs review", *(
            "- " + " · ".join(row) for row in summary["review"])])
    for proposal in summary.get("proposed", []):
        lines.append(f"- Suggested playlist: {proposal['title']} ({len(proposal['examples'])} examples)")
    return "\n".join(lines) + "\n"


def main(argv=None):
    from footballi_uploader import get_youtube_client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("report", "manifest", "maintain", "manual"), default="report")
    parser.add_argument("--remote-checkpoint", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "manual":
        if (os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
                or os.getenv("GITHUB_REF") != "refs/heads/main"
                or os.getenv("GITHUB_WORKFLOW_REF") != MANUAL_WORKFLOW):
            parser.error("Manual writes require the archive checkbox in the main Footballi workflow.")
        if hashlib.sha256(MANIFEST.read_bytes()).hexdigest() != MANUAL_MANIFEST_SHA256:
            parser.error("Approved manifest changed; use the reviewed manifest before applying updates.")
    elif args.mode != "report" and os.getenv("FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES") != "true":
        parser.error("Playlist writes require FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES=true.")
    if args.mode != "report" and not args.remote_checkpoint:
        parser.error("Playlist writes require the isolated remote checkpoint.")
    try:
        store = GitArchiveState() if args.remote_checkpoint else None
        state = store.data if store else (json.loads(PROGRESS.read_text(encoding="utf-8")) if PROGRESS.exists() else {})
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        legacy = json.loads(LEGACY_STATE.read_text(encoding="utf-8")) if LEGACY_STATE.exists() else {}
        summary = Worker(get_youtube_client(), state,
                         store.save if store else lambda _: None,
                         args.mode, manifest, legacy_ids=legacy.get("playlists", {}).values()).run()
        print(json.dumps(summary, ensure_ascii=False))
        if args.mode == "manual" and (summary_path := os.getenv("GITHUB_STEP_SUMMARY")):
            with open(summary_path, "a", encoding="utf-8") as output:
                output.write(manual_summary(summary, manifest))
    except (RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Archive workflow stopped ({type(exc).__name__}).") from None


if __name__ == "__main__":
    main()
