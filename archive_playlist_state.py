"""Store playlist write intents on an isolated Git ref with a strict lease."""
import json
import subprocess

REF = "refs/heads/archive-playlists-state"
FILE = "archive_playlist_progress.json"


def git(*args, data=None):
    # Capture output without logging remote transport errors or credentials.
    return subprocess.run(["git", *args], input=data, capture_output=True, text=True,
                          check=True, timeout=25).stdout.strip()


class GitArchiveState:
    def __init__(self):
        ref = git("ls-remote", "--refs", "origin", REF)
        self.head = ref.split()[0] if ref else ""
        self.data = {}
        if self.head:
            git("fetch", "--no-tags", "origin", REF)
            if git("rev-parse", "FETCH_HEAD") != self.head:
                raise RuntimeError("Archive checkpoint changed while reading.")
            self.data = json.loads(git("show", f"{self.head}:{FILE}"))

    def save(self, state):
        data = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        blob = git("hash-object", "-w", "--stdin", data=data)
        tree = git("mktree", data=f"100644 blob {blob}\t{FILE}\n")
        if self.head and git("rev-parse", f"{self.head}^{{tree}}") == tree:
            return
        parent = ["-p", self.head] if self.head else []
        commit = git("commit-tree", tree, *parent, "-m", "Checkpoint archive playlists [skip ci]")
        git("push", f"--force-with-lease={REF}:{self.head}", "origin", f"{commit}:{REF}")
        self.head = commit
