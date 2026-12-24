"""Single synthetic round trip. No queue, user input files or publisher."""
import hashlib
import os
from pathlib import Path
import secrets
import signal
import tempfile
import time

import dropbox_review as db

SIZE = 209_000_000


def trusted():
    sha = os.getenv("GITHUB_SHA", "")
    return (os.getenv("GITHUB_REPOSITORY") == db.REPO
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.getenv("GITHUB_WORKFLOW_REF") == db.REPO + "/.github/workflows/dropbox-check.yml@refs/heads/main"
            and len(sha) == 40 and os.getenv("BENCHMARK_SHA") == sha
            and os.getenv("BENCHMARK_CONSENT") == "true"
            and os.getenv("FOOTBALLI_DROPBOX_LIVE", "").lower() != "true"
            and os.getenv("GITHUB_RUN_ATTEMPT") == "1")


def cleanup(client, label):
    rows, _ = client.inventory()
    matches = [row for row in rows if (client.identify(row) or (None,))[0] == label]
    if len(matches) != 1:
        return False
    row, = matches
    client.call("files/delete_v2", {"path": row["id"], "parent_rev": row["rev"]})
    rows, _ = client.inventory()
    return not any(r["id"] == row["id"] for r in rows)


def run(client):
    # Require the empty dedicated folder. Never touch pre-existing entries.
    rows, free = client.inventory()
    if rows or SIZE + 28 > db.CAP or free < db.RESERVE + SIZE + 28:
        return False
    seed = secrets.token_bytes(32)
    count = 0

    def origin_get(path):
        nonlocal count
        count += 1
        digest = hashlib.sha256()
        with path.open("xb") as out:
            while out.tell() < SIZE:
                block = hashlib.shake_256(seed + out.tell().to_bytes(8, "big")).digest(min(db.BLOCK, SIZE-out.tell()))
                digest.update(block)
                out.write(block)
        return digest.hexdigest()

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/"sample"
        digest = origin_get(path)
        label = client.mac("synthetic-only", digest)
        hit = cleaned = False
        try:
            start = time.monotonic()
            saved = client._store(label, digest, path)
            write = time.monotonic() - start
            print(f"Synthetic write seconds={write:.2f} verified={saved}", flush=True)
            if not saved:
                return False
            path.unlink()
            start = time.monotonic()
            try:
                hit = client._read(label, digest, path)
            except (db.requests.Timeout, TimeoutError):
                hit = False
            read = time.monotonic() - start
            print(f"Synthetic read seconds={read:.2f} verified={hit}", flush=True)
            if not hit:
                origin_get(path)
            with path.open("rb") as stream:
                exact = hashlib.file_digest(stream, "sha256").hexdigest() == digest
            print(f"SHA match={exact} simulated source GETs={count} within 60s per leg={max(write,read)<=60}")
        finally:
            # Respect throttling even when cleanup must be deferred.
            if not client.retry_after:
                cleaned = cleanup(client, label)
            print(f"Confirmed absent from active folder={cleaned}")
        return hit and exact and count == 1 and cleaned


def main():
    raw = os.environ.pop("FOOTBALLI_DROPBOX_BUNDLE", "")
    if not trusted() or not raw:
        return False
    bundle, key = db.decode_bundle(raw)
    client = db.BasicReview(db.APP, bundle["refresh"], bundle["account"], key, eligibility_confirmed=True)
    old = signal.signal(signal.SIGALRM, db.expire)
    try:
        signal.alarm(240)
        return run(client)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


if __name__ == "__main__":
    try:
        ok = main()
    except Exception:
        ok = False
    if not ok:
        raise SystemExit("Check incomplete. Inspect the dedicated folder before another attempt. Respect any backoff.")
