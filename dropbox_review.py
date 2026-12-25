"""Optional Basic App Folder handoff. Disabled unless explicitly enabled on the trusted main worker."""
import base64
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import time

import requests

import large_media
import telegram_review as telegram

CAP = 1_000_000_000
RESERVE = 500_000_000
TTL = 86400
BLOCK = 4 * 1024**2
CHUNK = 8 * BLOCK
SCOPES = {"account_info.read", "files.metadata.read", "files.content.read", "files.content.write"}
NAME = re.compile(r"fb1-([a-f0-9]{64})-([0-9]{10})-([a-f0-9]{64})[.]bin")
REPO = "fesrix/footballi-bot"
APP = "0zhaf1avpqu1m4a"
BACKOFF = "dropbox_review_retry_at"


def decode_bundle(raw):
    bundle = json.loads(base64.b64decode(raw, validate=True))
    if (bundle["app"] != APP or set(bundle["scopes"]) != SCOPES
            or not all(isinstance(bundle[k], str) and bundle[k] for k in ("account", "refresh"))):
        raise ValueError
    key = base64.b64decode(bundle["key"], validate=True)
    if len(key) != 32:
        raise ValueError
    return bundle, key


def from_environment(state, save):
    """Only a retry timestamp belongs in runner state. Never pass credentials to children."""
    raw = os.environ.pop("FOOTBALLI_DROPBOX_BUNDLE", "")
    if not raw or not trusted() or os.getenv("FOOTBALLI_ORIGINALS_ONLY") != "true":
        return None
    try:
        if time.time() < float(state.get(BACKOFF, 0)):
            print("[HANDOFF] Respecting storage backoff; normal media path remains available.")
            return None
        bundle, key = decode_bundle(raw)

        def persist(seconds):
            state[BACKOFF] = int(time.time()) + seconds + 1
            save(state)

        return BasicReview(APP, bundle["refresh"], bundle["account"], key,
                           eligibility_confirmed=True, on_throttle=persist)
    except Exception:
        print("[HANDOFF] Invalid configuration; skipping optional storage.")
        return None


def delay(value):
    try:
        if re.fullmatch("[0-9]{1,12}", value):
            return max(60, int(value))
        return max(60, int(parsedate_to_datetime(value).timestamp() - time.time()) + 1)
    except (TypeError, ValueError, OverflowError, OSError):
        return 1800


def trusted():
    return (os.getenv("GITHUB_REPOSITORY") == REPO and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_WORKFLOW_REF") == REPO + "/.github/workflows/uploader.yml@refs/heads/main"
            and os.getenv("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
            and os.getenv("FOOTBALLI_DROPBOX_LIVE") == "true" and not telegram.preview_only())


def expire(*args):
    raise TimeoutError


def optional(method):
    def guarded(self, *args):
        if self.disabled or not trusted() or signal.getitimer(signal.ITIMER_REAL)[0]:
            return False
        old = signal.signal(signal.SIGALRM, expire)
        start = time.monotonic()
        try:
            if self.seconds <= 0:
                return False
            signal.setitimer(signal.ITIMER_REAL, min(self.seconds, 12 if method.__name__ == "prune" else 60))
            return method(self, *args)
        except Exception:
            self.disabled = True
            print("[HANDOFF] Optional storage unavailable; using existing media path.")
            return False
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
            self.seconds -= time.monotonic() - start
    return guarded


class BasicReview:
    """One instance per serialized worker. Explicitly supplied configuration only."""
    def __init__(self, app_key, refresh, account, key, *, eligibility_confirmed=False, session=None, on_throttle=None):
        self.app_key, self.refresh, self.account, self.key = app_key, refresh, account, key
        self.disabled = not (eligibility_confirmed is True and account and app_key and refresh
                             and isinstance(key, bytes) and len(key) == 32)
        self.session = session or requests.Session()
        self.token = None
        self.remaining, self.seconds = 48, 90
        self.transfers = 0
        self.retry_after = 0
        self.on_throttle = on_throttle

    def call(self, action, arg=None, data=None, output=None):
        if not self.token and action != "token":
            auth = self.call("token")
            # Bootstrap checks the original grant. Refresh explicitly requests the same scopes.
            if ("scope" in auth and set(auth["scope"].split()) != SCOPES) or not auth["access_token"]:
                raise ValueError
            self.token = auth["access_token"]
        if self.remaining <= 0:
            raise TimeoutError
        self.remaining -= 1
        headers = {}
        if action == "token":
            url = "https://api.dropboxapi.com/oauth2/token"
            data = dict(grant_type="refresh_token", client_id=self.app_key, refresh_token=self.refresh,
                        scope=" ".join(sorted(SCOPES)))
        else:
            headers["Authorization"] = "Bearer " + self.token
            if data is not None or output is not None:
                url = "https://content.dropboxapi.com/2/files/" + action
                headers["Dropbox-API-Arg"] = json.dumps(arg)
                if data is not None:
                    headers["Content-Type"] = "application/octet-stream"
            else:
                url = "https://api.dropboxapi.com/2/" + action
                headers["Content-Type"] = "application/json"
                data = json.dumps(arg)
        with self.session.post(url, headers=headers, data=data, stream=True,
                               allow_redirects=False, timeout=(3, 8)) as response:
            if response.status_code == 429:
                self.retry_after = delay(response.headers.get("Retry-After", "1800"))
                if self.on_throttle:
                    self.on_throttle(self.retry_after)
                print("[HANDOFF] Rate limited; no further storage calls this run.")
                raise TimeoutError
            if response.status_code != 200:
                raise ValueError
            if output:
                dest, row = output
                info = json.loads(response.headers["Dropbox-API-Result"])
                if any(info[k] != row[k] for k in ("id", "rev", "size", "content_hash")):
                    raise ValueError
                for part in response.iter_content(256 * 1024):
                    if dest.tell() + len(part) > row["size"]:
                        raise ValueError
                    dest.write(part)
                if dest.tell() != row["size"]:
                    raise ValueError
                return
            return response.json() if response.content else None

    def mac(self, *parts):
        return hmac.digest(self.key, json.dumps(parts).encode(), "sha256").hex()

    def label(self, source, card):
        return self.mac("review", self.account, source, card["generation"], card["sha256"])

    def inventory(self):
        owner = self.call("users/get_current_account")
        if (owner["account_id"] != self.account or owner["account_type"][".tag"] != "basic"
                or owner.get("disabled", False) or owner.get("team")):
            raise ValueError
        usage = self.call("users/get_space_usage")
        allocation = usage["allocation"]
        if allocation[".tag"] != "individual" or usage["used"] < 0 or allocation["allocated"] <= 0:
            raise ValueError
        result = self.call("files/list_folder", {"path":"", "limit":100})
        rows = result["entries"]
        if result["has_more"] or any(r[".tag"] != "file" or r["size"] < 0 or r.get("sharing_info")
                                     or r["path_lower"] != "/" + r["name"].lower() for r in rows):
            raise ValueError
        return rows, allocation["allocated"] - usage["used"]

    @optional
    def health(self):
        rows, free = self.inventory()
        return free > RESERVE and sum(r["size"] for r in rows) < CAP

    def identify(self, row):
        match = NAME.fullmatch(row["name"])
        if match:
            label, created, auth = match.groups()
            expected = self.mac("file", label, created, row["size"], row["content_hash"])
            if hmac.compare_digest(auth, expected):
                return label, int(created)
        return None

    @staticmethod
    def content_hash(stream):
        stream.seek(0)
        digest = hashlib.sha256()
        while part := stream.read(BLOCK):
            digest.update(hashlib.sha256(part).digest())
        stream.seek(0)
        return digest.hexdigest()

    def cipher(self, label, created, size, nonce, encrypt):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        cipher = Cipher(algorithms.AES(bytes.fromhex(self.mac("video", label))), modes.GCM(nonce))
        ctx = cipher.encryptor() if encrypt else cipher.decryptor()
        ctx.authenticate_additional_data(json.dumps([label, created, size]).encode())
        return ctx

    @optional
    def stage(self, source, card, path):
        if (self.transfers >= 3 or not re.fullmatch("footballi:[0-9]+", source)
                or card.get("preview") is not False or card["status"] != "waiting" or not card.get("message_id")):
            return False
        return self._store(self.label(source, card), card["sha256"], path)

    def _store(self, label, expected_digest, path):
        size = os.stat(path).st_size
        total = size + 28
        if not large_media.MIN_BYTES <= size or total > CAP:
            return False
        rows, free = self.inventory()
        if (free - total < RESERVE or total + sum(r["size"] for r in rows) > CAP
                or any(r["name"].startswith("fb1-" + label) for r in rows)
                or shutil.disk_usage(Path(path).parent).free < total + large_media.DISK_RESERVE):
            return False
        self.transfers += 1
        nonce, created = os.urandom(12), int(time.time())
        enc = self.cipher(label, created, size, nonce, True)
        digest = hashlib.sha256()
        with tempfile.TemporaryFile(dir=Path(path).parent) as out, open(path, "rb") as src:
            out.write(nonce)
            while block := src.read(BLOCK):
                digest.update(block)
                out.write(enc.update(block))
            out.write(enc.finalize())
            out.write(enc.tag)
            if out.tell() != total or digest.hexdigest() != expected_digest:
                return False
            checksum = self.content_hash(out)
            auth = self.mac("file", label, str(created), total, checksum)
            name = f"fb1-{label}-{created}-{auth}.bin"
            session = self.call("upload_session/start", {"close":False}, data=b"")
            cursor = {"session_id":session["session_id"], "offset":0}
            while total - out.tell() > CHUNK:
                self.call("upload_session/append_v2", {"cursor":cursor}, data=out.read(CHUNK))
                cursor["offset"] = out.tell()
            commit = {"path":"/"+name, "mode":"add", "autorename":False, "strict_conflict":True, "mute":True}
            row = self.call("upload_session/finish", {"cursor":cursor, "commit":commit}, data=out.read())
            if self.identify(row) != (label, created):
                return False
            print("[HANDOFF] Encrypted review file stored.")
            return True

    @optional
    def restore(self, source, card, target):
        if (self.transfers >= 3 or not source.startswith("footballi:") or card.get("status") != "approved"
                or not telegram.owner_approval(source, card)):
            return False
        return self._read(self.label(source, card), card["sha256"], target)

    def _read(self, label, expected_digest, target):
        rows, _ = self.inventory()
        matches = [(row, info[1]) for row in rows if (info := self.identify(row)) and info[0] == label]
        if len(matches) != 1:
            return False
        row, created = matches[0]
        size = row["size"] - 28
        if (not 0 <= time.time()-created < TTL or not large_media.MIN_BYTES <= size or row["size"] > CAP
                or shutil.disk_usage(Path(target).parent).free < 2*row["size"] + large_media.DISK_RESERVE):
            return False
        self.transfers += 1
        with tempfile.TemporaryDirectory(dir=Path(target).parent) as tmp:
            pending = Path(tmp)/"pending"
            with tempfile.TemporaryFile(dir=tmp) as src, pending.open("xb") as out:
                self.call("download", {"path":"rev:"+row["rev"]}, output=(src,row))
                if self.content_hash(src) != row["content_hash"]:
                    return False
                dec = self.cipher(label, created, size, src.read(12), False)
                remaining, digest = size, hashlib.sha256()
                while remaining:
                    block = src.read(min(BLOCK,remaining))
                    if not block:
                        return False
                    remaining -= len(block)
                    plain = dec.update(block)
                    digest.update(plain)
                    out.write(plain)
                dec.finalize_with_tag(src.read(16))
            if (digest.hexdigest() != expected_digest or pending.stat().st_size != size
                    or not 0 <= time.time() - created < TTL):
                return False
            pending.replace(target)
        print("[HANDOFF] File verified locally.")
        return True

    @optional
    def prune(self, cards):
        rows, _ = self.inventory()
        done = {self.label(s,c) for s,c in cards.items() if s.startswith("footballi:")
                and c.get("status") in {"published","rejected"} and c.get("sha256") and c.get("generation")}
        victims = [r for r in rows if (info := self.identify(r))
                   and (info[0] in done or time.time()-info[1] >= TTL)]
        for row in victims[:3]:
            self.call("files/delete_v2", {"path":row["id"], "parent_rev":row["rev"]})
        return True
