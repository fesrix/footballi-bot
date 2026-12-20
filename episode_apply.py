"""One approved archive batch. No arguments, discovery, or generated copy."""
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from google.auth.transport.requests import AuthorizedSession
from requests.adapters import HTTPAdapter

from episode_archive_preview import CHANNEL_ID, EPISODES, PLAYLIST, owned

REQUEST = Path(".github/approved-episodes-50669569671.json")
DIGEST = "fe78c4191a65666e8d92a955c8bbba9acbd8ab709ce2c3b11223b82c9edd418f"
REPO = "fesrix/footballi-bot"
WRITABLE = {"title", "description", "categoryId", "tags", "defaultLanguage", "defaultAudioLanguage"}
OUTPUT = {"channelId", "publishedAt", "thumbnails", "channelTitle", "liveBroadcastContent", "localized"}


class Blocked(Exception):
    """Only fixed internal reason codes may be reported."""


def require(ok, reason):
    if not ok:
        raise Blocked(reason)


def manifest():
    raw = REQUEST.read_bytes()
    require(not REQUEST.is_symlink() and hashlib.sha256(raw).hexdigest() == DIGEST, "manifest")
    rows = json.loads(raw)
    require(CHANNEL_ID == "UCPGCQK4sFYpENqfP_ssCtoQ" and PLAYLIST == "PLR0tpppGNZKg"
            and tuple(r["id"] for r in rows) == EPISODES, "scope")
    return rows


def guard():
    def git(*args):
        return subprocess.check_output(["git", *args], text=True, timeout=5).strip()

    expected = {
        "GITHUB_REPOSITORY": REPO, "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": REPO + "/.github/workflows/episode-apply.yml@refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    require(all(os.getenv(k) == v for k, v in expected.items()), "trigger")
    require(git("rev-parse", "HEAD") == os.getenv("GITHUB_SHA")
            and git("rev-parse", "HEAD^1") == os.getenv("APPLY_BEFORE")
            and git("diff", "--no-renames", "--diff-filter=A", "--name-only",
                    "HEAD^1", "HEAD", "--", str(REQUEST)) == str(REQUEST), "marker")


def read(resource, **params):
    return resource.list(**params).execute(num_retries=0)


def membership(yt):
    page = read(yt.playlists(), part="snippet,status", id=PLAYLIST)
    require(not page.get("nextPageToken") and len(page["items"]) == 1
            and page["items"][0]["id"] == PLAYLIST and owned(page["items"][0]), "playlist")
    ids = set()
    token = None
    for _ in range(3):
        page = read(yt.playlistItems(), part="contentDetails", playlistId=PLAYLIST,
                    maxResults=50, pageToken=token)
        ids.update(i["contentDetails"]["videoId"] for i in page["items"])
        token = page.get("nextPageToken")
        if not token:
            require(ids.issuperset(EPISODES), "membership")
            return
    raise Blocked("pagination")


def snapshot(yt, ids):
    page = read(yt.videos(), part="snippet,status", id=",".join(ids), maxResults=50)
    items = page["items"]
    require(not page.get("nextPageToken") and len(items) == len(ids)
            and {i["id"] for i in items} == set(ids), "video_set")
    return {i["id"]: i for i in items}


def writable(item):
    require(owned(item), "ownership_or_visibility")
    s = item["snippet"]
    require(not (s.keys() - WRITABLE - OUTPUT), "unknown_field")
    return {k: s[k] for k in WRITABLE if k in s}


def plan(item, row):
    current = writable(item)
    desc = current["description"]
    first = (desc.splitlines() or [""])[0]
    pair = (current["title"], first)
    if pair == (row["title_after"], row["first_after"]):
        return None
    require(pair == (row["title_before"], row["first_before"]), "text_drift")
    # Omission of defaultAudioLanguage can reset the audio language to en-US.
    require(all(isinstance(current.get(k), str) and current[k].strip()
                for k in ("categoryId", "defaultAudioLanguage")), "preservation")
    if "defaultLanguage" in current:
        require(isinstance(current["defaultLanguage"], str) and current["defaultLanguage"].strip(),
                "language")
    tags = current.get("tags", [])
    require(isinstance(tags, list) and all(isinstance(t, str) and t for t in tags), "tags")
    target = dict(current, title=row["title_after"])
    if first != row["first_after"]:
        target["description"] = row["first_after"] + desc[len(first):]
    require(len(target["title"]) <= 100 and len(target["description"].encode()) <= 5000
            and not set("<>").intersection(target["title"] + target["description"]), "limits")
    return target


def send_once(yt, key, target):
    request = yt.videos().update(part="snippet", body={"id": key, "snippet": target})
    url = urlsplit(request.uri)
    require(url.scheme == "https" and url.netloc in ("youtube.googleapis.com", "www.googleapis.com")
            and url.path == "/youtube/v3/videos" and request.method == "PUT", "endpoint")
    # Use the SDK request and existing OAuth credentials but avoid httplib2's
    # implicit socket retries even when execute(num_retries=0) is specified.
    with AuthorizedSession(request.http.credentials, max_refresh_attempts=0) as session:
        session.trust_env = False
        session.mount("https://", HTTPAdapter(max_retries=0))
        response = session.put(request.uri, data=request.body.encode("utf-8"),
                               headers={"Content-Type": "application/json"},
                               allow_redirects=False, timeout=(5, 15))
        return response.status_code == 200 and response.json().get("id") == key


def apply(yt, rows, results):
    channel = read(yt.channels(), part="id", mine=True)
    require(not channel.get("nextPageToken") and [r["id"] for r in channel["items"]] == [CHANNEL_ID],
            "channel")
    membership(yt)
    initial = snapshot(yt, EPISODES)
    targets = {}
    for row in rows:
        key = row["id"]
        try:
            targets[key] = plan(initial[key], row)
        except Blocked as exc:
            results[key]["reason"] = str(exc)
            raise
        if targets[key] is None:
            results[key] = {"status": "no-op"}

    for key, target in targets.items():
        if target is None:
            continue
        membership(yt)
        latest = snapshot(yt, [key])[key]
        require(writable(latest) == writable(initial[key]), "concurrent_change")
        results[key] = {"status": "uncertain"}
        save(results, "in_progress")
        try:
            acknowledged = send_once(yt, key, target)
        except Exception:
            acknowledged = False
        actual = writable(snapshot(yt, [key])[key])
        require(actual == target, "unconfirmed")
        results[key] = {"status": "success"}
        require(acknowledged, "confirmed_after_error")


def save(results, reason):
    path = Path(os.environ["RUNNER_TEMP"]) / "episode-results.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"reason": reason, "episodes": results}, indent=2), encoding="utf-8")
    tmp.replace(path)


def main():
    logging.disable(logging.CRITICAL)
    results = {k: {"status": "blocked"} for k in EPISODES}
    reason = "complete"
    try:
        guard()
        rows = manifest()
        from footballi_uploader import get_youtube_client
        apply(get_youtube_client(), rows, results)
    except Blocked as exc:
        reason = str(exc)
    except Exception:
        reason = "read_or_client_error"
    save(results, reason)
    if reason != "complete":
        raise SystemExit("Episode batch stopped: " + reason)


if __name__ == "__main__":
    main()
