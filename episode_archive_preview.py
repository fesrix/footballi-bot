"""Read-only review of a closed set of public Footballi episodes. No apply mode."""
import subprocess
import json
import os
import re
from collections import Counter
from pathlib import Path

from dynamic_playlists import CHANNEL_ID
from source_packaging import POSHTE_KHAT_TITLE, _POSHTE_KHAT_PROSE_RE, episode_intro

PLAYLIST = "PLR0tpppGNZKg"
EXCLUDED = "xJuO7eh5M14"
EPISODES = (
    "7qS7LNRT6uw", "YvGYbu1rKUI", "_rWlanayFNE", "72rLksBUPd0",
    "khMr6udS9uA", "eSG7qVEMvPA", "esdlTAsMb9I", "zGtFsiqwcLM",
    "SBlVEUMTVj8", "_kfhPpKTxp0", "etI6cKEgFsg",
)
BRAND = _POSHTE_KHAT_PROSE_RE.pattern + r"(?:[ \t\u200c]+فوتبالی)?"
PREFIX = re.compile(r"^\s*" + BRAND + r"\s*[/／|؛:：–—]\s*")
SUFFIX = re.compile(r"(?:\s+در\s+|\s*[|/؛–—]\s*)" + BRAND + r"\s*$")
PLAIN = "پشت خط فوتبالی"


def propose(title, description):
    first = (description.splitlines() or [""])[0]
    topic, leading = PREFIX.subn("", title, count=1)
    topic, trailing = SUFFIX.subn("", topic, count=1)
    proposed = POSHTE_KHAT_TITLE + " | " + topic
    intro = episode_intro(first)
    if PLAIN not in intro:
        intro = "این ویدیو از برنامهٔ پشت خط فوتبالی است.\n" + first
    changed = intro + description[len(first):]
    flags = []
    if not (leading or trailing):
        flags.append("confirm_episode_no_title_brand")
    if not topic.strip() or _POSHTE_KHAT_PROSE_RE.search(topic) or topic.startswith(("/", "|", "؛")):
        flags.append("ambiguous_title")
    if len(proposed) > 100 or len(changed) > 5000 or any(c in proposed + changed for c in "<>"):
        flags.append("platform_limit")
    if intro != first and _POSHTE_KHAT_PROSE_RE.search(first) and "\n" in intro:
        flags.append("check_intro_repetition")
    return {
        "status": "review" if flags else "unchanged" if (title, description) == (proposed, changed) else "proposal",
        "flags": flags, "title_before": title, "title_after": proposed,
        "first_before": first, "first_after": intro.partition("\n")[0],
        "intro_change": "unchanged" if changed == description else "prepend" if "\n" in intro else "replace",
    }


def owned(row):
    return (row["snippet"]["channelId"] == CHANNEL_ID and row["status"]["privacyStatus"] == "public")


def preview(youtube):
    def read(resource, **params):
        return resource.list(**params).execute(num_retries=0)

    channels = read(youtube.channels(), part="id", mine=True)
    if channels.get("nextPageToken") or [r["id"] for r in channels["items"]] != [CHANNEL_ID]:
        raise ValueError("channel mismatch")
    lists = read(youtube.playlists(), part="snippet,status", id=PLAYLIST)["items"]
    if len(lists) != 1 or lists[0]["id"] != PLAYLIST or not owned(lists[0]):
        raise ValueError("playlist mismatch")

    counts = Counter()
    token = None
    for _ in range(3):
        page = read(youtube.playlistItems(), part="contentDetails", playlistId=PLAYLIST,
                    maxResults=50, pageToken=token)
        counts.update(item["contentDetails"]["videoId"] for item in page["items"])
        token = page.get("nextPageToken")
        if not token:
            break
    else:
        raise ValueError("incomplete membership")

    ids = [key for key in EPISODES if key != EXCLUDED and counts[key]]
    videos = read(youtube.videos(), part="snippet,status", id=",".join(ids),
                  maxResults=50)["items"] if ids else []
    entries = []
    for key in EPISODES:
        if key == EXCLUDED:
            continue
        matches = [row for row in videos if row["id"] == key]
        entry = {"id": key, "memberships": counts[key]}
        if not counts[key]:
            entry["status"] = "missing_membership"
        elif len(matches) != 1 or not owned(matches[0]):
            entry["status"] = "unverified_or_nonpublic"
        else:
            snippet = matches[0]["snippet"]
            entry.update(propose(snippet["title"], snippet["description"]))
        entries.append(entry)
    return {"channel": CHANNEL_ID, "playlist": PLAYLIST, "rows": sum(counts.values()),
            "unique": len(counts), "entries": entries}


REQUEST = ".github/episode-preview-50669569671.txt"
PUBLIC_FIELDS = ("id", "status", "title_before", "title_after", "first_before", "first_after")


def trusted_run():
    if (os.getenv("GITHUB_REPOSITORY") != "fesrix/footballi-bot"
            or os.getenv("GITHUB_WORKFLOW_REF") !=
            "fesrix/footballi-bot/.github/workflows/episode-preview.yml@refs/heads/main"
            or os.getenv("GITHUB_REF") != "refs/heads/main"):
        return False
    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    if os.getenv("GITHUB_EVENT_NAME") != "push" or os.getenv("GITHUB_RUN_ATTEMPT") != "1":
        return False

    # A path filter alone also matches edits and removals. Verify the exact
    # first-parent transition before creating the authenticated client.
    def git(*args):
        return subprocess.check_output(["git", *args], text=True, timeout=5).strip()

    path = Path(REQUEST)
    return (git("rev-parse", "HEAD") == os.getenv("GITHUB_SHA")
            and git("rev-parse", "HEAD^1") == os.getenv("PREVIEW_BEFORE")
            and git("diff", "--no-renames", "--diff-filter=A", "--name-only",
                    "HEAD^1", "HEAD", "--", REQUEST) == REQUEST
            and not path.is_symlink()
            and path.read_bytes() == b"public-episode-preview-v1:50669569671\n")


def public_report(result):
    entries = [{field: row[field] for field in PUBLIC_FIELDS} for row in result["entries"]
               if row["id"] in EPISODES and row["id"] != EXCLUDED
               and row["status"] in ("proposal", "unchanged", "review")]
    return {"channel": result["channel"], "playlist": result["playlist"], "entries": entries}


def main():
    try:
        if not trusted_run():
            raise SystemExit("Expected trusted manual preview or initial request on main")
        from footballi_uploader import get_youtube_client
        result = preview(get_youtube_client())
        # Only public titles and first lines. Indented JSON prevents Markdown
        # interpretation and keeps untrusted data out of workflow commands.
        content = json.dumps(public_report(result), ensure_ascii=False, indent=2)
        with (Path(os.environ["RUNNER_TEMP"]) / "episode-preview.json").open("x", encoding="utf-8") as artifact:
            artifact.write(content + "\n")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            output.write("## Read-only episode preview\n\n")
            output.write("".join("    " + line + "\n" for line in content.split("\n")))
    except Exception as exc:
        raise SystemExit("Incomplete episode preview: " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
