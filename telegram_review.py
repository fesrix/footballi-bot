"""Private Telegram approval cards for exact Footballi media files."""

import hashlib
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urljoin

import requests

import originals_policy as originals

KEYBOARD_REVIEW_ROWS = 12


INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
SHARE_PATH = re.compile(r"/share/(?:(?:reel|p)/)?[A-Za-z0-9_-]{1,128}/?")
SHARE_REDIRECTS = 3
SHARE_REQUESTS_PER_POLL = 2


def instagram_link_kind(link):
    if not isinstance(link, str) or len(link) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\]", link):
        return ""
    try:
        parsed = urlsplit(link)
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.netloc not in INSTAGRAM_HOSTS:
        return ""
    if originals.source_key(link).startswith("instagram:"):
        return "canonical"
    return "share" if SHARE_PATH.fullmatch(parsed.path) else ""


def resolve_instagram_share(link):
    """Resolve only public, same-host HTTPS Share redirects, with no cookie or credential reuse."""
    if instagram_link_kind(link) != "share":
        return ""
    current = urlsplit(link)._replace(query="", fragment="").geturl()
    visited = set()
    for _ in range(SHARE_REDIRECTS):
        if current in visited:
            break
        visited.add(current)
        try:
            # A new session for each hop prevents forwarding Set-Cookie values
            # and disabling trust_env avoids netrc or proxy credentials.
            with requests.Session() as session:
                session.trust_env = False
                with session.get(current, stream=True, allow_redirects=False, timeout=(2, 3)) as response:
                    if response.status_code not in {301, 302, 303, 307, 308}:
                        break
                    target = response.headers.get("Location")
            if not isinstance(target, str) or re.search(r"[\s\x00-\x1f\x7f\\]", target):
                break
            target = urljoin(current, target)
            kind = instagram_link_kind(target)
            if kind == "canonical":
                key = originals.source_key(target)
                return f"https://www.instagram.com/reel/{key.split(':', 1)[1]}/"
            if kind != "share":
                break
            current = urlsplit(target)._replace(query="", fragment="").geturl()
        except (requests.RequestException, ValueError):
            break
    return ""


def preview_only():
    return os.getenv("FOOTBALLI_TELEGRAM_PREVIEW_ONLY", "").lower() == "true"


def review_state(state):
    return state.setdefault("telegram_review", {"version": 1, "offset": 0, "items": {}})


def source_id(candidate):
    return originals.source_key(candidate.get("source_url") or candidate.get("url"))


def link_request_can_reopen(item):
    """Retry title-only (or legacy unclassified) skips only on a fresh owner request."""
    return (item["status"] in {"waiting", "file_changed", "rejected"}
            or (item["status"] == "duplicate" and item.get("duplicate_kind") in {None, "title"}))


MEDIA_REJECTION_PREFIX = "فایل شرایط انتشار را ندارد. علت: "
FORCEABLE_MEDIA_REASONS = {
    "horizontal_under_two_minutes",
    "horizontal_under_three_minutes",  # Preserve exact-file exceptions for stored legacy rejections.
    "resolution_under_720p",
    "missing_audio",
    "silent_audio",
}


def prior_manual_media_rejection(source, item):
    """Recognize only a previously approved file rejected by a media preference."""
    line = str(item.get("result") or "").split("\n", 1)[0]
    return (item.get("status") == "media_rejected"
            and line.startswith(MEDIA_REJECTION_PREFIX)
            and line.removeprefix(MEDIA_REJECTION_PREFIX) in FORCEABLE_MEDIA_REASONS
            and owner_approval(source, {**item, "status": "approved"}) is not None)


def force_can_request(source, item):
    return not item or (item.get("status") not in {"approved", "published", "upload_uncertain"}
                        and (link_request_can_reopen(item) or prior_manual_media_rejection(source, item)))


def force_approved_url(state, candidate):
    """Read the exact MP4 bound to an authorized, source-specific exception."""
    source = source_id(candidate)
    review = state.get("telegram_review", {}).get("items", {}).get(source, {})
    if review.get("status") != "approved" or candidate.get("source") != "footballi_web":
        return ""
    approval = owner_approval(source, review)
    if not approval or approval.get("route") != "manual_link":
        return ""
    permission = approval.get("force")
    url = candidate.get("mp4_url")
    if (isinstance(permission, dict) and url and permission.get("url") == url
            and permission.get("sha256") == approval["sha256"]
            and state.get("seen_mp4s", []).count(url) <= int(permission.get("retry_rejected_file") is True)
            and url not in state.get("uploaded_mp4s", [])):
        return url
    return ""


def approval_evidence(item):
    mechanism = ("by submitting a direct Footballi URL as a publishing request"
                 if item.get("request_message_id") else "via the private approval card")
    return (f"An authorized Footballi reviewer confirmed {mechanism} that "
            "Footballi produced this exact source video and cleared its visual and audio rights "
            "for YouTube. " + item["evidence"])


def approval_button(source, digest, generation):
    return hashlib.sha256(f"{source}:{digest}:{generation}".encode()).hexdigest()[:32]


def owner_approval(source, item):
    """Validate a persisted explicit decision from the private Telegram review flow."""
    approval = item.get("approval")
    if not isinstance(approval, dict):
        return None
    route = approval.get("route")
    digest, generation = item.get("sha256"), item.get("generation")
    if (route not in {"telegram_review", "manual_link"}
            or item.get("status") not in {"approved", "upload_uncertain"}
            or item.get("preview") is not False
            or not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)
            or digest != approval.get("sha256") or type(generation) is not int or generation < 1
            or item.get("button_id") != approval_button(source, digest, generation)
            or not isinstance(item.get("evidence"), str)
            or approval.get("production_evidence") != approval_evidence(item)
            or approval.get("visual_rights_confirmed") is not True
            or approval.get("audio_rights_confirmed") is not True):
        return None
    request_message = item.get("request_message_id")
    message = request_message if route == "manual_link" else item.get("message_id")
    if (type(message) is not int or message < 1
            or (route == "manual_link" and not source.startswith("footballi:"))
            or (route == "telegram_review" and (request_message is not None
                                                or not source.startswith(("footballi:", "instagram:"))))):
        return None
    try:
        decided = datetime.fromisoformat(item["decided_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return approval if decided.tzinfo is not None else None


def approved_instagram_editorial_title(source, record):
    from source_packaging import specific_instagram_title

    value = record.get("instagram_editorial_title")
    approval = owner_approval(source, record)
    if (source.startswith("instagram:") and record.get("status") == "approved"
            and record.get("instagram_title_required") is True and approval
            and approval.get("route") == "telegram_review" and isinstance(value, dict)
            and value.get("sha256") == approval["sha256"]
            and value.get("button_id", record["button_id"]) == record["button_id"]
            and specific_instagram_title(value.get("title"))):
        return value["title"]
    return ""


def request_instagram_title(candidate, card):
    key = source_id(candidate)
    if (preview_only() or not key.startswith("instagram:") or card.get("status") != "approved"
            or not owner_approval(key, card)
            or not card.get("instagram_title_required") or approved_instagram_editorial_title(key, card)):
        return
    code = card["button_id"][:12].upper()
    link = "https://www.instagram.com/reel/" + key.split(":", 1)[1] + "/"
    text = ("از کپشن این ریل عنوان مطمئنی پیدا نشد. عنوان را با این فرمان بفرست:"
            f"\n{link}\n/title {code} عنوان پیشنهادی")
    if card.get("result") != text:
        set_notice(card, text)
        card["title_notice_pending"] = True


def approval_route(state, candidate):
    source = source_id(candidate)
    item = state.get("telegram_review", {}).get("items", {}).get(source, {})
    if item.get("status") == "approved" and not item.get("preview"):
        approval = item.get("approval")
        route = approval.get("route", "") if isinstance(approval, dict) else ""
        if route not in {"telegram_review", "manual_link"} or owner_approval(source, item):
            return route
    return ""


def approvals_for(state):
    approvals = originals.load_approvals()
    for key, item in review_state(state)["items"].items():
        if item["status"] == "rejected" and not item["preview"]:
            approvals.pop(key, None)
        elif item["status"] in {"approved", "upload_uncertain"} and not item["preview"]:
            approval = item.get("approval")
            if not isinstance(approval, dict):
                continue
            if approval.get("route") in {"telegram_review", "manual_link"}:
                if owner_approval(key, item):
                    # This marker lives only in memory. Website and JSON fields cannot supply it.
                    approvals[key] = {**approval, "_owner_review": originals.OWNER_REVIEW}
            else:
                approvals[key] = approval
    return approvals


def rejected_sources(state):
    return {key for key, item in review_state(state)["items"].items()
            if item["status"] == "rejected" and not item["preview"]}


def _push_checkpoint():
    """Retry a lost acknowledgement or a code-only main advance once."""
    push = ["git", "push", "origin", "HEAD:main"]
    try:
        subprocess.run(push, check=True, timeout=25)
        return
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print("[CHECKPOINT] Push unconfirmed. Checking main before one bounded retry.")
    time.sleep(2)
    subprocess.run(["git", "fetch", "--depth=32", "origin", "main"], check=True, timeout=20)
    def rev(name):
        return subprocess.check_output(["git", "rev-parse", name], timeout=5).strip()
    if rev("HEAD") == rev("FETCH_HEAD"):
        print("[CHECKPOINT] Remote already contains the exact checkpoint.")
        return
    if rev("HEAD^") != rev("FETCH_HEAD"):
        # Never replay a queue snapshot over another writer's decisions.
        subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD^", "FETCH_HEAD"],
                       check=True, timeout=5)
        if rev("HEAD^:uploaded_matches.json") != rev("FETCH_HEAD:uploaded_matches.json"):
            raise RuntimeError("Concurrent queue change. Refusing to replace remote review decisions.")
        subprocess.run(["git", "rebase", "--onto", "FETCH_HEAD", "HEAD^"], check=True, timeout=15)
    subprocess.run(push, check=True, timeout=25)


def checkpoint(state, save):
    """Push before acknowledging decisions or starting a non-idempotent upload."""
    save(state)
    if os.getenv("FOOTBALLI_TELEGRAM_CHECKPOINT") != "true":
        return
    subprocess.run(["git", "add", "--", "uploaded_matches.json"], check=True, timeout=10)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], timeout=10)
    if diff.returncode == 0:
        return
    if diff.returncode != 1:
        raise RuntimeError("Could not inspect the review checkpoint")
    subprocess.run(["git", "commit", "-m", "Checkpoint Footballi review [skip ci]"],
                   check=True, timeout=15)
    _push_checkpoint()


class TelegramReview:
    def __init__(self, token, owner):
        self.token = token
        self.owner = owner

    @classmethod
    def from_env(cls):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        owner = os.getenv("TELEGRAM_REVIEWER_ID", "").strip()
        if re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) and re.fullmatch(r"[1-9]\d{0,19}", owner):
            return cls(token, int(owner))
        if token or owner:
            print("[TELEGRAM] Review configuration incomplete or invalid.")
        return None

    def call(self, method, **payload):
        try:
            response = requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                     json=payload, timeout=(4, 8))
            result = response.json()
            if response.ok and result.get("ok") is True:
                return result.get("result")
            if method == "editMessageText" and "message is not modified" in result.get("description", ""):
                return True
            print(f"[TELEGRAM] {method} failed (HTTP {response.status_code}).")
        except (requests.RequestException, ValueError, AttributeError):
            print(f"[TELEGRAM] {method} unavailable.")
        return None

    def poll(self, state, persist, *, retry_handler=None):
        review = review_state(state)
        offset = review["offset"] if time.time() - review.get("updated_at", 0) < 6 * 86400 else 0
        updates = self.call("getUpdates", offset=offset, timeout=2, limit=10,
                            allowed_updates=["message", "callback_query"])
        if not isinstance(updates, list) or not updates:
            return
        waiting_before = {key for key, item in review["items"].items()
                          if item["status"] == "waiting"}
        callbacks = []
        share_requests = 0
        for update in sorted(updates, key=lambda value: value["update_id"]):
            callback = update.get("callback_query")
            if callback:
                callbacks.append((callback["id"], self.decide(review, callback, state)))
            message = update.get("message")
            if message and self.is_owner(message.get("from") or {}, message):
                content = (message.get("text") or "").strip()
                match = re.fullmatch(r"(تأیید|رد) ([A-Fa-f0-9]{12})", content)
                if match:
                    action, code = match.groups()
                    items = [item for item in review["items"].values()
                             if item["button_id"].startswith(code.lower())]
                    result = (self.record_decision(items[0], "a" if action == "تأیید" else "r")
                              if len(items) == 1 and items[0].get("message_id")
                              else "این پیشنهاد پیدا نشد یا منقضی شده است.")
                    review.setdefault("receipts", {})[str(message["message_id"])] = result
                elif content == "/retry 1084071 absent":
                    result = "درخواست بازیابی نامعتبر یا منقضی است."
                    if (retry_handler and not message.get("from", {}).get("is_bot")
                            and not any(k in message for k in ("via_bot", "forward_origin", "forward_date", "sender_chat"))
                            and type(message.get("date")) is int and 0 <= time.time() - message["date"] <= 3600):
                        result = retry_handler()
                        retry_handler = None
                    review.setdefault("receipts", {})[str(message["message_id"])] = result
                elif content == "/title" or content.startswith("/title "):
                    result = self.register_instagram_title(review, content)
                    review.setdefault("receipts", {})[str(message["message_id"])] = result
                elif content == "/force" or content.startswith("/force "):
                    link = content.removeprefix("/force").strip()
                    result = self.register_link(state, link, message["message_id"], force=True)
                    review.setdefault("receipts", {})[str(message["message_id"])] = result
                elif content.startswith(("/upload", "https://", "http://")):
                    link = content.removeprefix("/upload").strip()
                    if instagram_link_kind(link) == "share":
                        if share_requests >= SHARE_REQUESTS_PER_POLL:
                            result = "برای بررسی لینک‌های بیشتر، هر بار یک لینک مستقیم ریل بفرست."
                        else:
                            share_requests += 1
                            result = self.register_link(state, link, message["message_id"])
                    else:
                        result = self.register_link(state, link, message["message_id"])
                    review.setdefault("receipts", {})[str(message["message_id"])] = result
        decided_count = sum(review["items"].get(key, {}).get("status") in {"approved", "rejected"}
                            for key in waiting_before)
        if decided_count:
            # This obligation is checkpointed with the decisions and offset.
            # It must not depend on whether the earlier keyboard send worked.
            review["keyboard_decisions_pending"] = True
        review["offset"] = max(update["update_id"] for update in updates) + 1
        review["updated_at"] = time.time()
        persist()
        answer_until = time.monotonic() + 8
        for callback_id, result in callbacks:
            if time.monotonic() >= answer_until:
                break
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=result)

    def is_owner(self, sender, message):
        chat = message.get("chat") or {}
        return sender.get("id") == self.owner and chat.get("id") == self.owner and chat.get("type") == "private"

    def register_instagram_title(self, review, command):
        from source_packaging import specific_instagram_title

        match = re.fullmatch(r"/title ([A-Fa-f0-9]{12}) ([^\r\n]+)", command)
        if not match or preview_only():
            return "برای عنوان تحریریه از فرمان /title کد عنوان استفاده کن."
        code, title = match.groups()
        title = title.strip()
        if not specific_instagram_title(title):
            return "عنوان کامل فارسی و حداکثر ۱۰۰ کاراکتر بفرست؛ عنوان کلی قابل قبول نیست."
        matches = [(key, card) for key, card in review["items"].items()
                   if card.get("button_id", "").startswith(code.lower())]
        if len(matches) != 1:
            return "این پیشنهاد پیدا نشد یا منقضی شده است."
        key, card = matches[0]
        approval = owner_approval(key, card)
        if (not key.startswith("instagram:") or card.get("status") != "approved"
                or card.get("instagram_title_required") is not True or not approval
                or approval.get("route") != "telegram_review"):
            return "فقط ریل تأییدشده‌ای که منتظر عنوان تحریریه است قابل ثبت است."
        card.pop("instagram_title_offer", None)
        card.pop("title_reminder_pending", None)
        card["instagram_editorial_title"] = {"title": title, "sha256": approval["sha256"],
                                             "button_id": card["button_id"]}
        set_notice(card, "عنوان تحریریه ثبت شد؛ بررسی نهایی همان فایل و حقوق انتشار ادامه دارد.")
        return "عنوان تحریریه برای همان فایل تأییدشده ثبت شد."

    def register_link(self, state, link, message_id, *, force=False):
        if not link or re.search(r"\s", link):
            return "در هر پیام فقط یک لینک مستقیم با https بفرست."
        kind = instagram_link_kind(link)
        if force and kind:
            return "فرمان /force برای اینستاگرام مجاز نیست؛ لینک ریل را بدون این فرمان بفرست تا کارت بررسی صادر شود."
        if kind == "share":
            if preview_only():
                return "در حالت آزمایشی دریافت لینک غیرفعال است."
            link = resolve_instagram_share(link)
            if not link:
                return "لینک Share باز نشد؛ خود ریل را باز کن و لینک مستقیم instagram.com/reel/... را بفرست."
        key = originals.source_key(link)
        if key.startswith("instagram:") and not force and instagram_link_kind(link) == "canonical":
            if preview_only():
                return "در حالت آزمایشی دریافت لینک غیرفعال است."
            review = review_state(state)
            blocked = {originals.source_key(url) for url in (
                state.get("uploaded_urls", []) + state.get("rejected_urls", []))}
            if key in blocked or key in review["items"]:
                return "این ویدیو قبلاً ثبت یا بررسی شده است؛ تصمیم قبلی تغییر نمی‌کند."
            if state.get("originals_exclusions", {}).get(key) == "excluded_programme":
                return "این برنامه قابل انتشار نیست."
            requests = review.setdefault("link_requests", {})
            if key in requests:
                return "این لینک از قبل در صف بررسی است."
            requests[key] = {"url": f"https://www.instagram.com/reel/{key.split(':', 1)[1]}/",
                             "message_id": message_id, "instagram_review": True,
                             "received_at": time.time()}
            return "درخواست بررسی ریل ثبت شد؛ بعد از بررسی فایل باید کارت حقوق تصویر و صدا را تأیید کنی."
        if not key.startswith("footballi:"):
            return "یک لینک مستقیم ویدیوی وب‌سایت فوتبالی یا لینک reel/p/share اینستاگرام با https بفرست."
        if preview_only():
            return "انتشار در حالت آزمایشی غیرفعال است. پس از فعال شدن، لینک را دوباره بفرست."
        review = review_state(state)
        if any(originals.source_key(url) == key for url in state.get("uploaded_urls", [])):
            return "این ویدیو قبلاً منتشر شده است."
        previous = review["items"].get(key)
        if force:
            if not force_can_request(key, previous):
                return "این ویدیو قبلاً بررسی شده و این فرمان دلیل دیگری را دور نمی‌زند."
        elif previous and not previous["preview"] and not link_request_can_reopen(previous):
            if prior_manual_media_rejection(key, previous):
                return str(previous["result"]).split("\n", 1)[0] + "\nبرای استثنای همین فایل، بفرست:\n/force " + link
            return previous.get("result") or "این ویدیو قبلاً بررسی شده است."
        url = urlsplit(link)._replace(query="", fragment="").geturl()
        requests = review.setdefault("link_requests", {})
        pending = requests.get(key)
        if (pending and pending["url"] == url and not pending.get("last_reason")
                and (pending.get("force") or not force)):
            return "این لینک از قبل در صف بررسی است."
        requests[key] = {"url": url, "message_id": message_id}
        if pending:
            review.get("receipts", {}).pop(str(pending["message_id"]), None)
        if force:
            requests[key]["force"] = True
            if previous and prior_manual_media_rejection(key, previous):
                requests[key]["force_sha256"] = previous["sha256"]
            return "درخواست انتشار مستقیم ثبت شد. سلامت و تطابق فایل، حق انتشار و تکراری نبودن بررسی می‌شود."
        if pending:
            return "لینک صف به‌روزرسانی شد. پس از بررسی فایل، نتیجه را همین‌جا می‌فرستم."
        return "درخواست انتشار ثبت شد. پس از بررسی نهایی فایل و حقوق محتوا نتیجه را همین‌جا می‌فرستم."

    def decide(self, review, callback, state=None):
        message = callback.get("message") or {}
        if not self.is_owner(callback.get("from") or {}, message):
            return "این حساب اجازهٔ بررسی ندارد."
        data = callback.get("data") or ""
        if re.fullmatch(r"t:[a-f0-9]{32}", data):
            # Old title buttons never bind an editorial override after migration.
            return "این دکمه منقضی شده است. اگر ریل هنوز منتظر عنوان است، از فرمان /title همان کارت استفاده کن."
        match = re.fullmatch(r"([ar]):([a-f0-9]{32})", callback.get("data") or "")
        if not match:
            return "دکمه معتبر نیست."
        action, button_id = match.groups()
        item = next((item for item in review["items"].values() if item["button_id"] == button_id), None)
        if not item:
            return "این پیشنهاد منقضی شده است."
        if item.get("message_id") not in (None, message.get("message_id")):
            return "این پیام معتبر نیست."
        item["message_id"] = message["message_id"]
        return self.record_decision(item, action)

    def record_decision(self, item, action):
        if item["preview"] != preview_only():
            return "این پیشنهاد منقضی شده است."
        if item["status"] != "waiting":
            return "تصمیم این پیشنهاد قبلاً ثبت شده است. " + item.get("result", "")
        item["status"] = "approved" if action == "a" else "rejected"
        item["decided_at"] = datetime.now(timezone.utc).isoformat()
        if action == "a":
            item["approval"] = {
                "sha256": item["sha256"],
                "production_evidence": approval_evidence(item),
                "visual_rights_confirmed": True,
                "audio_rights_confirmed": True,
                "route": "manual_link" if item.get("request_message_id") else "telegram_review",
            }
        label = "رد شد." if action == "r" else (
            "تأیید آزمایشی ثبت شد. انتشار غیرفعال است." if item["preview"]
            else "تأیید ثبت شد. در انتظار بررسی نهایی فایل است."
        )
        set_notice(item, label)
        return label

    def send_card(self, item):
        code = item["button_id"][:12].upper()
        text = (f"{item['card']}\n\nکد پیشنهاد: {code}\n"
                "دکمهٔ این کد را از صفحه‌کلید بزن، یا فرمان را از همین کارت کپی کن و در چت بفرست. "
                "رسید ثبت تصمیم در اجرای بعدی می‌رسد. پیشنهاد تا زمان تصمیم باز می‌ماند.")
        reply = self.call("sendMessage", chat_id=self.owner, text=text,
                          reply_markup={"inline_keyboard": [[
                              {"text": "کپی فرمان تأیید", "copy_text": {"text": f"تأیید {code}"}},
                              {"text": "کپی فرمان رد", "copy_text": {"text": f"رد {code}"}},
                          ]]})
        if isinstance(reply, dict) and isinstance(reply.get("message_id"), int):
            item["message_id"] = reply["message_id"]
            return True
        return False

    def refresh_keyboard(self, state):
        review = review_state(state)
        waiting = sorted((item for item in review["items"].values()
                          if item["preview"] == preview_only() and item["status"] == "waiting"
                          and item.get("message_id")), key=lambda item: item["message_id"], reverse=True)
        codes = [item["button_id"][:12].upper() for item in waiting[:KEYBOARD_REVIEW_ROWS]]
        count = len(waiting)
        pending_summary = count == 0 and review.get("keyboard_decisions_pending") is True
        if (not pending_summary and codes == review.get("keyboard_codes", [])
                and count == review.get("keyboard_waiting", 0)):
            return
        markup = {"keyboard": [[f"تأیید {code}", f"رد {code}"] for code in codes],
                  "resize_keyboard": True} if codes else {"remove_keyboard": True}
        text = (f"{count} پیشنهاد منتظر تصمیم است. دکمهٔ مربوط به کد پیشنهاد را انتخاب کن. "
                "برای کارت‌های قدیمی هم می‌توانی فرمان همان کارت را کپی و ارسال کنی. "
                "✔️ رسید ثبت تصمیم در اجرای نیم‌ساعتهٔ بعد می‌رسد."
                if codes else "تصمیم‌های این صفحه‌کلید پردازش شدند.")
        if self.call("sendMessage", chat_id=self.owner, text=text, reply_markup=markup) is not None:
            review["keyboard_codes"] = codes
            review["keyboard_waiting"] = count
            if not codes:
                review.pop("keyboard_decisions_pending", None)
                print("[TELEGRAM] Decision summary sent.")
        elif pending_summary:
            print("[TELEGRAM] Decision summary pending retry.")

    def flush_receipts(self, state, deadline):
        receipts = review_state(state).get("receipts", {})
        before = len(receipts)
        for message_id, result in list(receipts.items()):
            if time.monotonic() + 13 >= deadline:
                break
            reply = self.call("sendMessage", chat_id=self.owner, text=f"✔️ {result}",
                              reply_parameters={"message_id": int(message_id),
                                                "allow_sending_without_reply": True})
            if reply is not None:
                receipts.pop(message_id)
        if before:
            print(f"[TELEGRAM] Receipts sent: {before - len(receipts)} | pending: {len(receipts)}")

    def send_preview_probe(self, state, persist):
        """Exercise both directions when no real media passed the preview screening."""
        items = review_state(state)["items"]
        if not preview_only() or any(item["preview"] and item["status"] == "waiting"
                                     and item.get("message_id") for item in items.values()):
            return
        probe = items.get("telegram:feedback")
        if probe is None:
            probe = {
                "status": "waiting", "preview": True, "generation": 1,
                "sha256": "", "evidence": "",
                "button_id": hashlib.sha256(os.urandom(32)).hexdigest()[:32],
                "card": "آزمون اتصال ربات فوتبالی\nبرای بررسی ثبت تصمیم، یکی از دکمه‌ها را بزن. این پیام ویدیویی برای انتشار ندارد.",
            }
            items["telegram:feedback"] = probe
            persist()
        if probe["status"] == "waiting" and not probe.get("message_id") and self.send_card(probe):
            print("[TELEGRAM] Preview connection card sent.")

    def flush_instagram_review_links(self, state, deadline, persist, *, blocked_only=False):
        """Notify the private reviewer without creating upload approvals or fetching media."""
        if preview_only():
            return 0
        links = state.get("instagram_review_links", {})
        records = review_state(state)["items"]
        exclusions = state.get("originals_exclusions", {})
        ready = []
        changed = False
        for key, row in links.items():
            if not isinstance(row, dict) or row.get("status") != "pending":
                continue
            if not re.fullmatch(r"instagram:[A-Za-z0-9_-]+", key):
                continue
            record = records.get(key, {})
            if record.get("message_id") or record.get("status") in {"approved", "published", "rejected", "upload_uncertain"}:
                row["status"] = "covered_by_card"
                changed = True
                continue
            if blocked_only and key not in exclusions:
                continue
            ready.append(key)
        if changed:
            persist()
        # One bounded digest; normal file cards keep their existing controls.
        ready = ready[:10]
        if not ready or time.monotonic() + 20 >= deadline:
            return 0
        lines = ["پیشنهاد ریل‌های اینستاگرام برای بررسی دستی",
                 "این پیام فقط لینک بررسی است؛ هیچ فایل یا مجوز انتشاری ایجاد نمی‌کند. "
                 "برای بازنشر، حقوق تصویر و صدا باید احراز شود."]
        for key in ready:
            reason = ("⚠️ فیلتر محتوا یا برنامه؛ انتشار مجاز نیست"
                      if key in exclusions else "در انتظار بررسی فایل و شرایط انتشار")
            lines.append(f"{reason}\nhttps://www.instagram.com/reel/{key.split(':', 1)[1]}/")
            links[key]["status"] = "attempted"
        # Persist before send: an uncertain response cannot produce a duplicate
        # digest on the next run. Do not claim delivery without a message ID.
        persist()
        reply = self.call("sendMessage", chat_id=self.owner, text="\n\n".join(lines),
                          link_preview_options={"is_disabled": True})
        if isinstance(reply, dict) and type(reply.get("message_id")) is int and reply["message_id"] > 0:
            for key in ready:
                links[key].update(status="sent", message_id=reply["message_id"])
            persist()
            return len(ready)
        print("[INSTAGRAM] Private link digest delivery unconfirmed; not retried automatically.")
        return 0

    def flush_notices(self, state, deadline):
        for key, item in review_state(state)["items"].items():
            if time.monotonic() + 15 >= deadline:
                break
            if not item.get("notice"):
                continue
            if item.get("request_message_id"):
                result = self.call("sendMessage", chat_id=self.owner, text=item["notice"],
                                   reply_parameters={"message_id": item["request_message_id"],
                                                     "allow_sending_without_reply": True})
                if result is not None:
                    item.pop("notice")
            elif item.get("message_id"):
                keyboard = []
                if item.get("instagram_title_offer"):
                    # Never send queued legacy buttons, even before the queue is revisited.
                    item.pop("notice", None)
                    item.pop("title_notice_pending", None)
                    item.pop("instagram_title_offer", None)
                    continue
                if item.get("title_notice_pending"):
                    if preview_only() or item["status"] != "approved" or not owner_approval(key, item):
                        continue
                    # One visible, self-contained reply. On uncertain delivery
                    # retry only the idempotent edit of the original review card.
                    item.pop("title_notice_pending")
                    reply = self.call("sendMessage", chat_id=self.owner, text=item["notice"],
                                      reply_parameters={"message_id": item["message_id"],
                                                        "allow_sending_without_reply": True},
                                      reply_markup={"inline_keyboard": keyboard})
                    if isinstance(reply, dict) and type(reply.get("message_id")) is int and reply["message_id"] > 0:
                        item["title_message_id"] = reply["message_id"]
                        item.pop("notice")
                        continue
                    if time.monotonic() + 15 >= deadline:
                        continue
                result = self.call("editMessageText", chat_id=self.owner, message_id=item["message_id"],
                                   text=item["card"] + "\n\n" + item["notice"],
                                   reply_markup={"inline_keyboard": keyboard})
                if result is not None:
                    item.pop("notice")
            elif item.get("approval", {}).get("route") == "trusted_show":
                if self.call("sendMessage", chat_id=self.owner, text=item["notice"]) is not None:
                    item.pop("notice")


def set_notice(item, message):
    if item.get("result") != message:
        item.pop("title_reminder_pending", None)
        item.pop("title_notice_pending", None)
        item.pop("title_message_id", None)
        item.pop("instagram_title_offer", None)
        item["result"] = item["notice"] = message


def prepare_card(item, title, media, digest, evidence, *, previous=None):
    source = item.get("source_url") or item["url"]
    key = source_id(item)
    width, height, duration, short = media
    preview = preview_only()
    generation = previous["generation"] + 1 if previous else 1
    button = approval_button(key, digest, generation)
    card = (
        ("پیشنهاد آزمایشی — انتشار غیرفعال" if preview else "پیشنهاد انتشار") + "\n"
        f"{title}\n{source}\n"
        f"منبع: {'وب‌سایت فوتبالی' if key.startswith('footballi:') else 'Instagram رسمی فوتبالی'}\n"
        f"تاریخ منبع: {item.get('source_published_at') or item.get('published_at') or 'نامشخص'}\n"
        f"{'شورت' if short else 'ویدیوی اصلی'} | {duration:.0f} ثانیه | {width}×{height}\n"
        f"دلیل پیشنهاد: {evidence}\n"
        "با تأیید، تولید فوتبالی و حق انتشار تصویر و صدای همین ویدیو در یوتیوب را گواهی می‌کنی."
    )
    return {"status": "waiting", "preview": preview, "button_id": button, "generation": generation,
            "sha256": digest, "evidence": evidence, "card": card}


def mark_published(item, video_id, *, is_short=None):
    item["status"] = "published"
    item["video_id"] = video_id
    notice = f"منتشر شد: https://www.youtube.com/watch?v={video_id}"
    # The standard YouTube Data API cannot verify or set VOD monetization.
    # Add only an owner action to the existing success receipt for a known
    # long video; never claim that ads are enabled or disabled.
    if is_short is False and isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
        notice += ("\n\nبررسی درآمدزایی (Monetization / Ads) در YouTube Studio؛ "
                   "در صورت واجد شرایط بودن، تبلیغات را فعال کن:\n"
                   f"https://studio.youtube.com/video/{video_id}/monetization")
    set_notice(item, notice)
