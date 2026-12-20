"""Read-only review of a closed set of public Footballi episodes. No apply mode."""
import hashlib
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
    first = description.partition("\n")[0]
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
        "first_before": first, "first_after": changed.partition("\n")[0],
        "intro_change": "unchanged" if changed == description else "prepend" if "\n" in intro else "replace",
        "description_sha256": hashlib.sha256(description.encode()).hexdigest(),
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


def main():
    if (os.getenv("GITHUB_WORKFLOW_REF") !=
            "fesrix/footballi-bot/.github/workflows/episode-preview.yml@refs/heads/main"
            or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"):
        raise SystemExit("Manual preview on main only")
    try:
        from footballi_uploader import get_youtube_client
        result = preview(get_youtube_client())
        # Only public titles and first lines. Indented JSON prevents Markdown
        # interpretation and keeps untrusted data out of workflow commands.
        content = json.dumps(result, ensure_ascii=False, indent=2)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            output.write("## Read-only episode preview\n\n")
            output.write("".join("    " + line + "\n" for line in content.split("\n")))
    except Exception as exc:
        raise SystemExit("Incomplete episode preview: " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
