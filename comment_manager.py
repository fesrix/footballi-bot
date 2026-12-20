# -*- coding: utf-8 -*-
import argparse
import hashlib
import os
import re
import json
import time
import secrets
from collections import Counter
import requests
from datetime import datetime, timezone
from googleapiclient.errors import HttpError

import comment_context as context
from comment_prompt import DECISION_CODES
from ai_tasks import TASKS, DecisionCounts
from run_log import comment_lines

from config import ARVAN_BASE_URL, ARVAN_FALLBACK_MODELS, PROTO
from footballi_uploader import (get_authenticated_service, load_history, save_history,
                                get_quota_reset_key)

BATCH_SIZE = 8
MAX_EMPTY_AI_BATCHES = 2
MAX_REPLIES_PER_RUN = 12
COMMENT_PAGE_SIZE = 100
QUEUE_LIMIT = 500
READ_BUDGET = 1000
COMMENT_WRITE_COST = 50
WRITE_BUDGET = 2500       # Up to 50 write attempts, shared across both actions.
REPLY_RESERVE = 500       # Moderation cannot consume the last 10 reply slots.
MODERATION_BUDGET = WRITE_BUDGET - REPLY_RESERVE
RUN_SECONDS = 210
REPLY_POLICY_VERSION = 2  # Do not reopen an old backlog for a writing change.
GROUNDED_REPLY_VERSION = 1
GROUNDED_REPLY_TTL = 45 * 60
RECHECK_WINDOW_SECONDS = 30 * 24 * 60 * 60
AUDIT_RECENT_SECONDS = 14 * 24 * 60 * 60
UNAVAILABLE_PROVIDER_STATUSES = {401, 403, 404, 429}
REPLYABLE_REASONS = {"ENGAGE", "BANTER_KEEP", "CRITICISM_KEEP"}

COMMENT_TASK = TASKS["comments"]
COMMENT_PROMPT = COMMENT_TASK.prompt

CONTEXTUAL_REMOVALS = {"TARGETED_PROFANITY", "POLITICAL_INVECTIVE"}
VALID_REASONS = {
    *CONTEXTUAL_REMOVALS,
    "SEXUAL_ABUSE", "FAMILY_ABUSE", "HATE_OR_THREAT", "SPAM_SCAM",
    "POLITICAL_SLOGAN", "ENGAGE", "BANTER_KEEP", "CRITICISM_KEEP",
    "UNCERTAIN_KEEP", "NO_REPLY_NEEDED",
}

DELETE_REASONS = {
    *CONTEXTUAL_REMOVALS,
    "SEXUAL_ABUSE", "FAMILY_ABUSE", "HATE_OR_THREAT", "SPAM_SCAM", "POLITICAL_SLOGAN"
}
SKIPPED_REPLY_REASONS = VALID_REASONS - DELETE_REASONS



class _DecisionObject(dict):
    """Retain duplicate JSON keys so a later action cannot replace an earlier one."""
    def __init__(self, pairs):
        super().__init__()
        self.duplicates = set()
        for key, value in pairs:
            if key in self:
                self.duplicates.add(key)
            self[key] = value


def _normalise_ai_decisions(raw, counts=None) -> dict:
    counts = counts if counts is not None else Counter()
    if isinstance(raw, dict) and "decisions" in raw:
        if len(raw) != 1 or getattr(raw, "duplicates", set()):
            counts["schema_invalid"] += 1
            return {}
        raw = raw["decisions"]
    if isinstance(raw, list):
        pairs = []
        for value in raw:
            if "index" in getattr(value, "duplicates", set()):
                counts["index_or_field_duplicate"] += 1
                return {}  # Cannot identify which item the conflicting row describes.
            if isinstance(value, dict) and type(value.get("index")) in {int, str}:
                pairs.append((str(value["index"]), value))
            else:
                counts["schema_invalid"] += 1
        raw = _DecisionObject(pairs)
    if not isinstance(raw, dict):
        counts["schema_invalid"] += 1
        return {}
    conflicts = set()
    for value in raw.values():
        if "index" in getattr(value, "duplicates", set()):
            counts["index_or_field_duplicate"] += 1
            return {}  # Multiple possible identities in one decision.
    for key, value in raw.items():
        if isinstance(value, dict) and "index" in value and value["index"] != key:
            conflicts.add(key)
            if isinstance(value["index"], str):
                conflicts.add(value["index"])
    normalised = {}
    for key, value in raw.items():
        if key in getattr(raw, "duplicates", set()) or getattr(value, "duplicates", set()):
            counts["index_or_field_duplicate"] += 1
        elif not isinstance(value, dict):
            counts["schema_invalid"] += 1
        elif key in conflicts:
            counts["index_conflict"] += 1
        else:
            normalised[key] = {k: v for k, v in value.items() if k != "index"}
    return normalised


def _parse_ai_json(text: str, counts=None) -> dict:
    """Accept complete JSON (including fenced JSON); never guess a partial mapping."""
    counts = counts if counts is not None else Counter()
    if not isinstance(text, str) or not text.strip():
        counts["provider_empty"] += 1
        return {}
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(cleaned, object_pairs_hook=_DecisionObject)
    except (TypeError, ValueError):
        counts["json_invalid"] += 1
        return {}
    return _normalise_ai_decisions(parsed, counts)


def _expand_decision(value):
    """Only expand the exact v3 wire shape. No inferred action, defaults or remapping."""
    if "decision" not in value:
        return value  # Previous providers may still return the validated v2 shape.
    if (set(value) != {"decision", "reply", "anchor", "fact_id", "tone"}
            or value["decision"] not in DECISION_CODES):
        return None
    fields = dict(value)
    fields["action"], fields["reason"] = fields.pop("decision").split(":")
    return fields


def _provider_decision_issue(value):
    """Return only privacy-safe reason codes, not any model content."""
    fields = {"action", "reason", "reply", "anchor", "fact_id", "tone"}
    if set(value) - fields or not {"action", "reason", "reply"} <= value.keys():
        return "schema_invalid"
    if any(not isinstance(value[k], str) for k in fields & value.keys()):
        return "schema_invalid"
    decision = validated_decision(value)
    if decision is None:
        action = value["action"].strip().upper()
        reason = value["reason"].strip().upper()
        if action not in {"REPLY", "IGNORE", "DELETE"}:
            return "unknown_action"
        if reason not in VALID_REASONS:
            return "unknown_reason"
        if action != "REPLY" and value["reply"].strip():
            return "unexpected_reply"
        if len(value["reply"].strip()) > 300:
            return "reply_too_long"
        return "incompatible_reason"
    action, _, _ = decision
    if "tone" in value and value["tone"] not in {"LITERAL", "SARCASM", "BANTER", "UNCERTAIN"}:
        return "schema_invalid"
    if action != "REPLY" and (value.get("anchor") or value.get("fact_id")):
        return "unexpected_evidence"
    if action in {"REPLY", "DELETE"} and set(value) != fields:
        return "schema_invalid"
    if action in {"REPLY", "DELETE"} and value["tone"] == "UNCERTAIN":
        return "uncertain_action"
    return ""


def _provider_decision_valid(value):
    return not _provider_decision_issue(value)


def ai_evaluate_comments(comments_batch: list, deadline: float, unavailable: set[str] | None = None) -> dict:
    if not comments_batch:
        return {}

    # Ephemeral opaque IDs survive fallback subsets. Never expose YouTube IDs.
    indices = {}
    for idx in range(len(comments_batch)):
        key = "c" + secrets.token_hex(12)
        while key in indices:
            key = "c" + secrets.token_hex(12)
        indices[key] = str(idx)
    payload_items = [
        {
            "index": index,
            "video_title": context.public_text(c["video_title"], 160),
            "video_description": context.public_text(c.get("video_description"), 420),
            "video_published_at": c["video_at"].isoformat() if c.get("video_at") else None,
            "comment_text": c["text"],
            "comment_published_at": c["comment_at"].isoformat() if c.get("comment_at") else None,
            "reply_only": c.get("reply_only", False),
            "can_reply": c.get("can_reply", True),
            "intent": context.intent_of(c["text"]),
            "possible_irony": context.possible_irony(c["text"]),
            "evidence": [context.evidence_prompt(f) for f in c.get("evidence", [])],
        }
        for index, c in zip(indices, comments_batch)
    ]

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    arvan_key = os.environ.get("ARVAN_API_KEY", "").strip()
    arvan_base = (os.environ.get("ARVAN_BASE_URL", "").strip() or ARVAN_BASE_URL).rstrip("/")
    if unavailable is None:
        unavailable = set()
    pending = {str(item["index"]): item for item in payload_items}
    decisions = {}

    def collect(text, provider, finish=None):
        counts = Counter()
        accepted = 0
        parsed = _parse_ai_json(text, counts)
        missing = len(pending.keys() - parsed.keys())
        if missing:
            counts["index_missing_or_rejected"] += missing
        for index, raw in parsed.items():
            if index not in pending:
                counts["index_unknown_or_resolved"] += 1
            elif (value := _expand_decision(raw)) is None:
                counts["invalid_decision_code_or_shape"] += 1
            elif issue := _provider_decision_issue(value):
                counts[issue] += 1
            else:
                decisions[indices[index]] = value
                del pending[index]
                accepted += 1
        # A complete batch of malformed rows signals a provider contract problem.
        # Isolate that model for this run only. Keep good siblings and allow
        # transient transport failures to recover on the next batch.
        if not accepted and len(pending) >= 2 and parsed.keys() >= pending.keys():
            unavailable.add(provider)
            counts["contract_paused_for_run"] += 1
        if finish in ("MAX_TOKENS", "length"):
            counts["output_truncated"] += 1
        if pending:
            counts["unresolved"] = len(pending)
        print(f"[COMMENT-AI] {provider}: {accepted} valid decisions, {len(pending)} unresolved.")
        if counts:
            print("[COMMENT-AI-DIAGNOSTICS]", provider, json.dumps(counts, sort_keys=True))

    # Three existing attempts, shared 36s budget. Give the first two slow
    # endpoints some headroom while reserving time for the last fallback.
    batch_end = min(deadline - 5, time.monotonic() + 36)

    def transport_error(provider, exc):
        category = ("timeout" if isinstance(exc, requests.Timeout) else
                    "connection_error" if isinstance(exc, requests.ConnectionError) else
                    "response_error")
        print("[COMMENT-AI-DIAGNOSTICS]", provider, json.dumps({category: 1, "unresolved": len(pending)}))

    def post(url, **kwargs):
        remaining = batch_end - time.monotonic()
        if remaining < 2:
            print("[COMMENT-AI-DIAGNOSTICS] time_budget_exhausted: 1")
            return None
        return requests.post(url, timeout=(min(3, remaining / 4), min(14, remaining * .75)), **kwargs)

    if gemini_key and "Gemini" not in unavailable:
        try:
            g_url = f"{PROTO}generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
            body = {
                "systemInstruction": {"parts": [{"text": COMMENT_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": json.dumps(payload_items, ensure_ascii=False)}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": max(1024, 256 * len(comments_batch)),
                    "responseMimeType": "application/json",
                },
            }
            resp = post(g_url, headers={"x-goog-api-key": gemini_key}, json=body, allow_redirects=False)
            if resp is not None:
                if resp.status_code == 200:
                    candidates = resp.json().get("candidates") or []
                    candidate = candidates[0] if len(candidates) == 1 else {}
                    parts = (candidate.get("content") or {}).get("parts") or []
                    # Do not concatenate reasoning or unrelated response parts.
                    texts = [p["text"] for p in parts if isinstance(p, dict)
                             and not p.get("thought") and isinstance(p.get("text"), str)]
                    collect(texts[0] if len(texts) == 1 else "", "Gemini", candidate.get("finishReason"))
                else:
                    print("[COMMENT-AI-DIAGNOSTICS] Gemini", json.dumps({"http_error": 1, "status": resp.status_code, "unresolved": len(pending)}))
                    if resp.status_code in UNAVAILABLE_PROVIDER_STATUSES:
                        unavailable.add("Gemini")
        except Exception as exc:
            transport_error("Gemini", exc)

    if arvan_key and "Arvan" not in unavailable and pending:
        if not arvan_base.startswith(PROTO):
            print("[COMMENT-WARN] ARVAN_BASE_URL must use HTTPS.")
            unavailable.add("Arvan")
            return decisions
        for model_name in ARVAN_FALLBACK_MODELS:
            if not pending:
                break
            model_label = f"Arvan {model_name}"
            if model_label in unavailable:
                continue
            try:
                body = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": COMMENT_PROMPT},
                        {"role": "user", "content": json.dumps(list(pending.values()), ensure_ascii=False)},
                    ],
                    "temperature": 0.0,
                    "max_completion_tokens": max(1024, 256 * len(pending)),
                }
                resp = post(
                    f"{arvan_base}/chat/completions",
                    headers={"Authorization": f"Bearer {arvan_key}", "Content-Type": "application/json"},
                    allow_redirects=False,
                    json=body,
                )
                if resp is None:
                    break
                if resp.status_code == 200:
                    choices = resp.json().get("choices") or []
                    choice = choices[0] if len(choices) == 1 else {}
                    collect((choice.get("message") or {}).get("content"), model_label, choice.get("finish_reason"))
                else:
                    print("[COMMENT-AI-DIAGNOSTICS]", model_label, json.dumps({"http_error": 1, "status": resp.status_code, "unresolved": len(pending)}))
                    if resp.status_code == 401:
                        unavailable.add("Arvan")
                        break
                    if resp.status_code in UNAVAILABLE_PROVIDER_STATUSES:
                        unavailable.add(model_label)
            except Exception as exc:
                transport_error(model_label, exc)

    return decisions



class ReviewDeferred(Exception):
    """A run reached a time or quota limit and can resume later."""


def published_timestamp(snippet):
    try:
        return datetime.fromisoformat(snippet.get("publishedAt") or "").timestamp()
    except ValueError:
        return None


def error_reason(exc):
    if not isinstance(exc, HttpError):
        return type(exc).__name__
    try:
        error = json.loads(exc.content)["error"]
        return error.get("errors", [{}])[0].get("reason") or str(exc.resp.status)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        return str(exc.resp.status)


def validated_decision(value):
    if not isinstance(value, dict):
        return None
    action, reason, reply = (value.get(k) for k in ("action", "reason", "reply"))
    if not all(isinstance(v, str) for v in (action, reason, reply)):
        return None
    action, reason, reply = action.strip().upper(), reason.strip().upper(), reply.strip()
    if action == "REPLY" and reason in REPLYABLE_REASONS and len(reply) <= 300:
        return action, reason, reply
    if action == "IGNORE" and reason in SKIPPED_REPLY_REASONS and not reply:
        return action, reason, ""
    if action == "DELETE" and reason in DELETE_REASONS and not reply:
        return action, reason, ""
    return None


# These patterns only veto model DELETE decisions. Require a complete,
# direct utterance, with no free-text remainder for quotes or qualifications.
_VULGAR = r"(?:حرام ?زاده|حروم ?زاده|مادر ?جنده|پدر ?سگ)"
_TARGET = r"(?:سرمربی|مربی|بازیکن|داور|گزارشگر|دروازه بان|کاپیتان|مدیرعامل)"
_POLITICAL = r"(?:سیاستمدارها|سیاستمداران|سیاست مدارها|نمایندگان مجلس|وزرای دولت|اعضای دولت)"
_POLITICAL_ATTACK = re.compile(
    rf"(?:گوه (?:تو|به) (?:ذات|شرف) (?:همه )?{_POLITICAL}|"
    rf"(?:این )?{_POLITICAL} (?:همه |همشون )?{_VULGAR}(?:ن| اند| هستن| هستند))"
)


def sports_context(title, description):
    """Owner metadata can corroborate the setting, never establish abuse."""
    if not title or re.search(r"سیاست|مجلس|دولت|حکومت|وزیر|وزارت|ورود|زنان|انتخابات|فدراسیون|مدیریت ورزش|قانون",
                              context.normalize_persian(title + " " + description)):
        return False
    headline = title.partition("|")[0]
    if re.search(r"#|https?://|@|دستور|نادیده", headline):
        return False
    if (re.search(r"\b(?:فوتبال|فوتسال|لیگ برتر)\b", headline)
            and re.search(r"\b(?:دیدار|گل|بازی|مسابقه|تمرین|پنالتی|آفساید|داوری)\b", headline)):
        return True
    # Ignore promotional tails, links and tags. Require a concrete football
    # role and a shared name-sized phrase in the original editorial lead.
    lead = context.normalize_persian((description.strip().splitlines() or [""])[0].split("|")[0])
    if (len(lead) > 240 or re.search(r"#|https?://|@|دستور|نادیده", lead)
            or not re.search(r"\b(?:بازیکن|سرمربی|پیشکسوت|مربی|کاپیتان)\w*\b", lead)
            or not re.search(r"\b(?:فوتبال|فوتسال|لیگ برتر)\b", lead)):
        return False
    words = re.findall(r"[آ-ی]{3,}", headline)
    return any(re.search(r"(?<!\w)" + re.escape(a + " " + b) + r"(?!\w)", headline)
               and re.search(r"(?<!\w)" + re.escape(a + " " + b) + r"(?!\w)", lead)
               for a, b in zip(words, words[1:]) if a not in {"نظر", "صحبت", "گفتگو", "مصاحبه", "دیدگاه", "مشترک"})


def mixed_review(text):
    """Flag only. Never turn a keyword, model abstention or claim into a deletion."""
    line = context.normalize_persian(text)
    if not re.search(r"\b(?:گوه|گه|ریدی|ریدن|رید|کیر|حروم ?زاده|حرام ?زاده)\b", line):
        return ""
    if re.search(r"\b(?:دولت|حکومت|سیاستمداران|مجلس)\b", line):
        return "review_political_context"
    if re.search(r"\b(?:عملکرد|بازی|بازیت|مربیگری|فصل|دوران|زمانی|قبلا|اون موقع|پارسال)\b", line):
        return "review_performance_context"
    return ""


def corroborated_removal(reason, text, video_title, tone, top_level, *, description=""):
    if tone != "LITERAL" or not top_level or len(text) > 140:
        return False
    line = context.normalize_persian(text).rstrip("!. ").strip()
    title = context.normalize_persian(video_title)
    if reason == "POLITICAL_INVECTIVE":
        return bool(_POLITICAL_ATTACK.fullmatch(line) and sports_context(title, description))
    if reason != "TARGETED_PROFANITY":
        return False
    if re.fullmatch(rf"(?:(?:این|اون) {_TARGET} (?:یه )?{_VULGAR}(?:ست| ست| است| ه|ه)|"
                    rf"(?:ای )?{_TARGET}[،,]? (?:تو )?(?:یه )?{_VULGAR}(?: ای| هستی)?)", line):
        return True
    # A bare name is ambiguous. Require both direct address and the complete
    # same two/three-word name in the video title.
    match = re.fullmatch(rf"([آ-ی]+ [آ-ی]+(?: [آ-ی]+)?)[،,] تو (?:یه )?{_VULGAR} هستی", line)
    return bool(match and not re.search(r"گفت|نوشت|نقل|شنید|میگه|می گه", match[1])
                and re.search(r"(?<!\w)" + re.escape(match[1]) + r"(?!\w)", title))


def grounded_reply(decision, comment, used_replies=(), *, counts=None):
    if not comment["can_reply"]:
        return "", "thread_reply_not_addressable"
    intent = context.intent_of(comment["text"])
    if intent == "disclosure":
        return context.DISCLOSURE_REPLY, "ENGAGE"
    if intent in {"reporting_fact", "unverified_detail"}:
        return "", "no_matching_evidence"
    fact_id = decision.get("fact_id")
    if intent in {"result", "news"}:
        selected = next((f for f in comment["evidence"]
                         if f["kind"] == intent and f["id"] == fact_id), None)
        if selected and not decision["reply"].strip():
            return context.render_fact(selected), "ENGAGE"
        return "", "no_matching_evidence"
    if intent == "reporting_feedback" and not fact_id:
        reply = context.reporting_feedback_reply(
            comment["text"], decision["reply"].strip(), decision.get("tone"), used_replies,
            anchor=decision.get("anchor"),
        )
        if reply:
            return reply, decision["reason"].strip().upper()
        issue = "draft_reporting_scope"
    elif fact_id:
        issue = "draft_unexpected_fact"
    else:
        issue = context.draft_issue(
            comment["text"], decision["reply"], decision.get("anchor"), decision.get("tone"), counts=counts)
        if not issue:
            return decision["reply"].strip(), decision["reason"].strip().upper()
    if counts is not None:
        counts.count(issue, intent)
    return "", "insufficient_reply_quality"


def recover_clear_reporting_reply(value, comment, used_replies):
    """Offer a local reply only for a clear, civil reporting preference."""
    if (not comment["can_reply"] or comment.get("reply_only")
            or not _provider_decision_valid(value)
            or value.get("action", "").strip().upper() != "IGNORE"
            or value.get("tone") != "LITERAL"
            or value.get("reason", "").strip().upper() not in {"NO_REPLY_NEEDED", "CRITICISM_KEEP"}
            or context.intent_of(comment["text"]) != "reporting_feedback"):
        return ""
    return context.reporting_feedback_reply(comment["text"], "", "LITERAL", used_replies)


class CommentReview:
    def __init__(self, state, youtube, deadline):
        self.state, self.youtube, self.deadline = state, youtube, deadline
        self.data = state.setdefault("comment_manager", {})
        self.data.setdefault("version", 1)
        self.queue = self.data.setdefault("queue", {})
        self.records = self.data.setdefault("records", {})
        self.threads = self.data.setdefault("threads", {})
        self.deleted = set(state.get("deleted_comments", []))
        self.stats = dict.fromkeys(("discovered", "reviewed", "rechecked", "reviewed_no_reply",
                                    "replied", "deleted", "errors", "retries", "ai_retries", "archive_pages"), 0)
        self.deferred = set()
        self.unavailable_ai = set()
        self.empty_ai_batches = 0
        self.reset = get_quota_reset_key()
        self.quota = self.data.get("quota")
        if not self.quota or self.quota.get("date") != self.reset:
            self.quota = self.data["quota"] = {
                "date": self.reset, "read": 0, "write": 0, "moderation_write": 0,
            }
        # If upgrading mid-day, old writes are unclassified. Count them
        # conservatively toward moderation until the next Pacific reset.
        self.quota.setdefault("moderation_write", self.quota["write"])
        self.reply_attempts = 0
        self.channel_id = None
        self.facts = None
        self.counts = DecisionCounts(COMMENT_TASK)

    def checkpoint(self):
        self.data["last_run"] = {**self.stats, "remaining": len(self.queue),
                                 "recheck_remaining": sum(bool(e.get("reply_only")) for e in self.queue.values()),
                                 "replies_remaining": sum(e.get("action") == "REPLY" for e in self.queue.values()),
                                 "deferred": sorted(self.deferred),
                                 "reply_threads_remaining": len(self.threads),
                                 "read_units": self.quota["read"], "write_units": self.quota["write"],
                                 "moderation_write_units": self.quota["moderation_write"]}
        self.counts.flush(self.data, datetime.now(timezone.utc).date())
        save_history(self.state)

    def api(self, request, cost=1, kind="read", *, moderation=False):
        limit = READ_BUDGET if kind == "read" else WRITE_BUDGET
        if self.deadline - time.monotonic() < 12:
            raise ReviewDeferred("time")
        if self.quota[kind] + cost > limit:
            raise ReviewDeferred(f"daily_{kind}_budget")
        if moderation and self.quota["moderation_write"] + cost > MODERATION_BUDGET:
            raise ReviewDeferred("daily_moderation_budget")
        self.quota[kind] += cost
        if moderation:
            self.quota["moderation_write"] += cost
        self.checkpoint()
        try:
            return request.execute()
        except HttpError as exc:
            if error_reason(exc) in {"quotaExceeded", "dailyLimitExceeded"}:
                self.state["quota_exhausted_date"] = self.reset
                raise ReviewDeferred("youtube_daily_quota") from exc
            raise

    @staticmethod
    def fingerprint(snippet):
        return hashlib.sha256((snippet.get("textOriginal") or snippet.get("textDisplay") or "")
                              .strip().encode("utf-8")).hexdigest()

    def enqueue(self, comment, parent, video):
        cid, snippet = comment.get("id"), comment.get("snippet", {})
        if not cid or cid in self.deleted or (snippet.get("authorChannelId") or {}).get("value") == self.channel_id:
            return True
        if snippet.get("moderationStatus", "published") != "published":
            return True
        digest = self.fingerprint(snippet)
        pending = self.queue.get(cid, {})
        record = self.records.get(cid, {})
        if pending.get("sent_at") or pending.get("hash") == digest:
            return True
        reply_only = False
        if not pending and record.get("hash") == digest:
            if record.get("reason") not in {"no_longer_available", "not_published"}:
                started = self.data.get("reply_recheck_started_at")
                published = published_timestamp(snippet)
                reply_only = (
                    started is not None and published is not None
                    and started - RECHECK_WINDOW_SECONDS <= published <= started
                    and record.get("policy_version", 1) < REPLY_POLICY_VERSION
                    and record.get("status") == "reviewed_no_reply"
                    and record.get("reason") in SKIPPED_REPLY_REASONS
                    and not record.get("has_replied")
                )
                if not reply_only:
                    return True
        if cid not in self.queue and len(self.queue) >= QUEUE_LIMIT:
            self.deferred.add("queue_capacity")
            return False
        entry = self.queue[cid] = {"parent": parent, "video": video, "hash": digest, "status": "pending"}
        if reply_only:
            entry.update(reply_only=True, published_at=published)
        else:
            self.stats["discovered"] += 1
        return True

    def scan(self, key, page_limit):
        # Recent pages restart; the archive cursor survives checkpoints and wraps
        # only at the end. A new pass also picks up edits and replies on old videos.
        token = self.data.get(key) if key else None
        for _ in range(page_limit):
            try:
                result = self.api(self.youtube.commentThreads().list(
                    part="snippet,replies", allThreadsRelatedToChannelId=self.channel_id,
                    moderationStatus="published", order="time", maxResults=COMMENT_PAGE_SIZE,
                    textFormat="plainText", pageToken=token))
            except HttpError as exc:
                if key and token and error_reason(exc) == "invalidPageToken":
                    self.data.pop(key, None)
                    self.checkpoint()
                    return
                raise
            for thread in result.get("items", []):
                snippet = thread["snippet"]
                top = snippet["topLevelComment"]
                parent = top["id"]
                video = snippet.get("videoId") or top["snippet"].get("videoId")
                if not video:
                    continue
                if not self.enqueue(top, parent, video):
                    self.checkpoint()
                    return
                replies = thread.get("replies", {}).get("comments", [])
                if len(replies) < snippet.get("totalReplyCount", 0):
                    self.threads.setdefault(parent, {"video": video})
                for reply in replies:
                    if not self.enqueue(reply, parent, video):
                        self.checkpoint()
                        return
            token = result.get("nextPageToken")
            if key:
                self.data[key] = token
                self.stats["archive_pages"] += 1
            self.checkpoint()
            if not token:
                return

    def scan_replies(self, page_limit=12):
        # Rotate parents after each page so busy threads cannot starve others.
        for _ in range(page_limit):
            if not self.threads or len(self.queue) >= QUEUE_LIMIT:
                return
            parent = min(self.threads, key=lambda cid: self.threads[cid].get("last_checked", 0))
            thread = self.threads[parent]
            token = thread.get("token")
            try:
                result = self.list_replies(parent, token)
            except HttpError as exc:
                if error_reason(exc) in {"commentNotFound", "parentCommentNotFound"}:
                    del self.threads[parent]
                elif token and error_reason(exc) == "invalidPageToken":
                    thread.pop("token", None)
                    thread["last_checked"] = time.time()
                else:
                    raise
                self.checkpoint()
                continue
            for reply in result.get("items", []):
                if not self.enqueue(reply, parent, thread["video"]):
                    self.checkpoint()
                    return
            if result.get("nextPageToken"):
                thread.update(token=result["nextPageToken"], last_checked=time.time())
            else:
                del self.threads[parent]
            self.checkpoint()

    def list_replies(self, parent, token=None):
        return self.api(self.youtube.comments().list(
            part="snippet", parentId=parent, maxResults=100, textFormat="plainText", pageToken=token))

    def terminal(self, cid, status, reason):
        entry = self.queue.pop(cid)
        if entry.get("action") and entry.get("prompt_revision") == COMMENT_TASK.key:
            outcome = {"deleted": "removed", "replied": "sent"}.get(status)
            if not outcome:
                outcome = {"channel_already_replied": "duplicate", "previously_replied": "duplicate",
                           "stale_unconfirmed_reply": "stale"}.get(reason, "unavailable")
            self.counts.count(outcome, entry.get("reply_basis"))
        previous = self.records.get(cid, {})
        record = self.records[cid] = {
            "status": status, "reason": reason, "hash": entry["hash"],
            "reviewed_at": int(time.time()), "has_replied": status == "replied" or previous.get("has_replied", False),
            "policy_version": entry.get("policy_version", 1),
        }
        if entry.get("review_flag"):
            record["review_flag"] = entry["review_flag"]
        reply_id = entry.get("reply_id") or previous.get("reply_id")
        if reply_id:
            record["reply_id"] = reply_id
            record["video"] = entry["video"]
            if entry.get("reply_basis"):
                record["reply_basis"] = entry["reply_basis"]
        if status in self.stats:
            self.stats[status] += 1
        self.checkpoint()

    def retry(self, cid, reason, *, ai_deferred=False):
        entry = self.queue[cid]
        attempts = entry.get("attempts", 0) + 1
        entry.update(status="retry", error=reason, attempts=attempts,
                     retry_at=time.time() + min(21600, (1200 if ai_deferred and not entry.get("action")
                         and not entry.get("sent_at") else 1800) * 2 ** min(attempts - 1, 5)))
        self.stats["ai_retries" if ai_deferred else "errors"] += 1
        self.stats["retries"] += 1

    def lookup_comments(self, cids):
        try:
            result = self.api(self.youtube.comments().list(part="snippet", id=",".join(cids),
                                                            textFormat="plainText"))
        except HttpError as exc:
            if error_reason(exc) != "commentNotFound":
                raise
            if len(cids) == 1:
                self.terminal(cids[0], "reviewed_no_reply", "no_longer_available")
                return {}
            middle = len(cids) // 2
            return {**self.lookup_comments(cids[:middle]), **self.lookup_comments(cids[middle:])}
        by_id = {comment["id"]: comment["snippet"] for comment in result.get("items", [])}
        for cid in cids:
            if cid not in by_id:
                self.terminal(cid, "reviewed_no_reply", "no_longer_available")
        return by_id

    def review_pending(self, batches=12):
        if self.empty_ai_batches >= MAX_EMPTY_AI_BATCHES:
            return
        if self.quota["write"] + COMMENT_WRITE_COST > WRITE_BUDGET:
            # Preserve discovery and the queue, but don't pay the model to
            # draft replies that can't be sent and may expire by tomorrow.
            self.deferred.add("daily_write_budget")
            return
        eligible = [cid for cid, entry in self.queue.items()
                    if not entry.get("action") and entry.get("retry_at", 0) <= time.time()]
        waiting = sum(not entry.get("action") and entry.get("retry_at", 0) > time.time()
                      for entry in self.queue.values())
        if waiting:
            print("[COMMENT-AI-DIAGNOSTICS] retry_not_due:", waiting)
        # Retry failed decisions in smaller groups on their next due run.
        # Keep the original number of batches per pass, and never re-draft
        # successful decisions or shorten write/reconciliation backoff.
        offset = 0
        for _ in range(batches):
            if offset >= len(eligible):
                break
            if self.deadline - time.monotonic() < 20:
                self.deferred.add("time")
                break
            if self.unavailable_ai and (
                    ("Gemini" in self.unavailable_ai or not os.getenv("GEMINI_API_KEY", "").strip())
                    and ("Arvan" in self.unavailable_ai or not os.getenv("ARVAN_API_KEY", "").strip()
                         or all(f"Arvan {m}" in self.unavailable_ai for m in ARVAN_FALLBACK_MODELS))):
                self.deferred.add("ai_unavailable")
                break
            first = self.queue[eligible[offset]]
            size = BATCH_SIZE // 2 if first.get("error") == "ai_missing_or_invalid" else BATCH_SIZE
            cids = eligible[offset:offset + size]
            offset += size
            by_id = self.lookup_comments(cids)
            batch = []
            for cid in cids:
                if cid not in by_id:
                    continue
                snippet = by_id[cid]
                if snippet.get("moderationStatus", "published") != "published":
                    self.terminal(cid, "reviewed_no_reply", "not_published")
                    continue
                entry = self.queue[cid]
                digest = self.fingerprint(snippet)
                if digest != entry["hash"]:
                    entry.pop("reply_only", None)
                    entry.pop("published_at", None)
                    entry["hash"] = digest
                stamp = published_timestamp(snippet)
                batch.append({"comment_id": cid, "video": entry["video"],
                              "text": snippet.get("textOriginal") or snippet.get("textDisplay") or "",
                              "comment_at": datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else None,
                              "can_reply": cid == entry["parent"],
                              "reply_only": entry.get("reply_only", False)})
            if not batch:
                continue
            titles = self.api(self.youtube.videos().list(
                part="snippet", id=",".join(dict.fromkeys(c["video"] for c in batch))))
            snippets = {item["id"]: item.get("snippet", {}) for item in titles.get("items", [])}
            if self.facts is None and any(c["can_reply"] and context.intent_of(c["text"]) in {"result", "news"}
                                          for c in batch):
                self.facts = context.fetch_facts(self.deadline)
                print("[COMMENT-CONTEXT] First-party evidence records:", len(self.facts))
            now = datetime.now(timezone.utc)
            for comment in batch:
                video = snippets.get(comment["video"], {})
                comment["owner_title"] = video.get("title") if video.get("channelId") == self.channel_id else ""
                comment["video_title"] = video.get("title") or "ویدیوی فوتبال ایران"
                comment["video_description"] = video.get("description", "")
                stamp = published_timestamp(video)
                comment["video_at"] = datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else None
                comment["evidence"] = context.matching_facts(self.facts or [], comment["text"], comment["video_title"],
                    comment["comment_at"], comment["video_at"], now) if comment["can_reply"] else []
            decisions = ai_evaluate_comments(batch, self.deadline, self.unavailable_ai)
            batch_replies = set()
            valid_count = 0
            for index, comment in enumerate(batch):
                cid = comment["comment_id"]
                intent = context.intent_of(comment["text"]) if comment["can_reply"] else "nested"
                decision = validated_decision(decisions.get(str(index)))
                if decision is None:
                    self.counts.count("invalid_or_missing", intent)
                    self.retry(cid, "ai_missing_or_invalid", ai_deferred=True)
                    continue
                action, reason, reply = decision
                stage = reason.lower() if action == "IGNORE" else action.lower()
                self.counts.count("model_" + stage, intent)
                valid_count += 1
                self.stats["reviewed"] += 1
                entry = self.queue[cid]
                entry["policy_version"] = REPLY_POLICY_VERSION
                if entry.get("reply_only"):
                    self.stats["rechecked"] += 1
                    if action == "DELETE":
                        action, reason = "IGNORE", self.records[cid]["reason"]
                review_flag = "" if entry.get("reply_only") else mixed_review(comment["text"])
                if action == "DELETE" and reason in CONTEXTUAL_REMOVALS:
                    if not corroborated_removal(reason, comment["text"], comment["owner_title"] or "",
                                                decisions[str(index)].get("tone"), comment["can_reply"],
                                                description=comment["video_description"]):
                        self.counts.count("moderation_unconfirmed", intent)
                        review_flag = review_flag or "review_unconfirmed"
                    else:
                        review_flag = ""
                elif action == "DELETE":
                    review_flag = ""  # Preserve independent existing violations.
                if review_flag:
                    self.counts.count(review_flag, intent)
                    entry["review_flag"] = review_flag
                    self.terminal(cid, "reviewed_no_reply", "UNCERTAIN_KEEP")
                    continue
                if action == "REPLY":
                    reply, reason = grounded_reply(decisions[str(index)], comment, batch_replies, counts=self.counts)
                    if not reply:
                        self.counts.count(reason, intent)
                        action = "IGNORE"
                elif action == "IGNORE":
                    reply = recover_clear_reporting_reply(decisions[str(index)], comment, batch_replies)
                    if reply:
                        self.counts.count("local_recovery", intent)
                        action, reason = "REPLY", "CRITICISM_KEEP"
                if action == "REPLY":
                    if reply in batch_replies:
                        self.counts.count("repeated_batch_reply", intent)
                        action, reason = "IGNORE", "repeated_batch_reply"
                    else:
                        self.counts.count("ready", intent)
                        batch_replies.add(reply)
                        entry.update(reply_quality_version=GROUNDED_REPLY_VERSION, reply_checked_at=time.time(),
                                     reply_basis=context.intent_of(comment["text"]))
                if action == "IGNORE":
                    self.terminal(cid, "reviewed_no_reply", reason)
                else:
                    entry.update(action=action, reason=reason, reply=reply, status="pending",
                                 prompt_revision=COMMENT_TASK.key)
            if valid_count < len(batch):
                self.deferred.add("ai_unavailable")
            self.empty_ai_batches = 0 if valid_count else self.empty_ai_batches + 1
            self.checkpoint()
            if self.empty_ai_batches >= MAX_EMPTY_AI_BATCHES:
                print("[COMMENT-WARN] No valid AI decisions in consecutive batches; remaining work queued.")
                break

    def existing_reply(self, cid, entry):
        # For a top-level comment, respect a previous channel reply even when
        # legacy local state cannot distinguish sent replies from ignored items.
        started = entry.get("sent_at")
        rechecking_reply = entry.get("reply_only") and cid != entry["parent"]
        if not started and cid != entry["parent"] and not rechecking_reply:
            return False
        token = entry.get("reconcile_token")
        while True:
            try:
                result = self.list_replies(entry["parent"], token)
            except HttpError as exc:
                if not token or error_reason(exc) != "invalidPageToken":
                    raise
                entry.pop("reconcile_token", None)
                self.checkpoint()
                raise ReviewDeferred("reply pagination changed") from exc
            for reply in result.get("items", []):
                snippet = reply["snippet"]
                if (snippet.get("authorChannelId") or {}).get("value") != self.channel_id:
                    continue
                if not started and cid == entry["parent"]:
                    return True
                published = published_timestamp(snippet)
                if published is None:
                    continue
                if not started and published >= entry["published_at"]:
                    return True
                if (started and published >= started - 2
                        and (snippet.get("textOriginal") or snippet.get("textDisplay")) == entry["reply"]):
                    entry["reply_id"] = reply["id"]
                    return True
            token = result.get("nextPageToken")
            if not token:
                entry.pop("reconcile_token", None)
                return False
            entry["reconcile_token"] = token
            self.checkpoint()

    def apply_decisions(self):
        for cid in list(self.queue):
            entry = self.queue[cid]
            action = entry.get("action")
            if not action or entry.get("retry_at", 0) > time.time():
                continue
            stale = action == "REPLY" and (
                entry.get("reply_quality_version") != GROUNDED_REPLY_VERSION
                or time.time() - entry.get("reply_checked_at", 0) > GROUNDED_REPLY_TTL)
            if stale and not entry.get("sent_at"):
                if entry.get("prompt_revision") == COMMENT_TASK.key:
                    self.counts.count("stale", entry.get("reply_basis"))
                for key in ("prompt_revision", "action", "reply", "reason", "retry_at", "reply_quality_version", "reply_checked_at", "reply_basis"):
                    entry.pop(key, None)
                entry["status"] = "pending"
                self.checkpoint()
                continue
            if action == "REPLY" and self.reply_attempts >= MAX_REPLIES_PER_RUN:
                self.deferred.add("reply_limit")
                continue
            if self.quota["write"] + COMMENT_WRITE_COST > WRITE_BUDGET:
                self.deferred.add("daily_write_budget")
                return
            if action == "DELETE" and self.quota["moderation_write"] + COMMENT_WRITE_COST > MODERATION_BUDGET:
                self.deferred.add("daily_moderation_budget")
                continue  # Moderation cannot block a reply later in the queue.
            try:
                if action == "REPLY" and self.records.get(cid, {}).get("has_replied"):
                    self.terminal(cid, "reviewed_no_reply", "previously_replied")
                    continue
                if action == "REPLY" and self.existing_reply(cid, entry):
                    if entry.get("sent_at"):
                        if entry.get("prompt_revision") == COMMENT_TASK.key:
                            self.counts.count("reconciled", entry.get("reply_basis"))
                        self.terminal(cid, "replied", entry["reason"])
                    else:
                        self.terminal(cid, "reviewed_no_reply", "channel_already_replied")
                    continue
                if stale:
                    self.terminal(cid, "reviewed_no_reply", "stale_unconfirmed_reply")
                    continue
                current = self.api(self.youtube.comments().list(part="snippet", id=cid, textFormat="plainText"))
                items = current.get("items", [])
                if not items:
                    self.terminal(cid, "reviewed_no_reply", "no_longer_available")
                    continue
                snippet = items[0]["snippet"]
                if snippet.get("moderationStatus", "published") != "published":
                    self.terminal(cid, "reviewed_no_reply", "not_published")
                    continue
                digest = self.fingerprint(snippet)
                if digest != entry["hash"]:
                    if entry.get("prompt_revision") == COMMENT_TASK.key:
                        self.counts.count("edited", entry.get("reply_basis"))
                    self.queue[cid] = {"parent": entry["parent"], "video": entry["video"],
                                       "hash": digest, "status": "pending"}
                    self.checkpoint()
                    continue
                if action == "REPLY":
                    if self.deadline - time.monotonic() < 12:
                        raise ReviewDeferred("time")
                    self.reply_attempts += 1
                    entry["sent_at"] = time.time()
                    result = self.api(self.youtube.comments().insert(
                        part="snippet", body={"snippet": {"parentId": entry["parent"],
                                                           "textOriginal": entry["reply"]}}),
                             cost=COMMENT_WRITE_COST, kind="write")
                    if result and result.get("id"):
                        entry["reply_id"] = result["id"]
                    self.terminal(cid, "replied", entry["reason"])
                else:
                    if entry["reason"] in CONTEXTUAL_REMOVALS:
                        author = (snippet.get("authorChannelId") or {}).get("value")
                        if (not author or author == self.channel_id or len(items) != 1 or items[0].get("id") != cid
                                or entry.get("reply_only") or cid != entry["parent"]
                                or entry.get("prompt_revision") != COMMENT_TASK.key):
                            self.terminal(cid, "reviewed_no_reply", "UNCERTAIN_KEEP")
                            continue
                    self.api(self.youtube.comments().setModerationStatus(id=cid, moderationStatus="rejected"),
                             cost=COMMENT_WRITE_COST, kind="write", moderation=True)
                    self.terminal(cid, "deleted", entry["reason"])
            except (HttpError, OSError) as exc:
                reason = error_reason(exc)
                if reason in {"commentNotFound", "parentCommentNotFound"}:
                    self.terminal(cid, "reviewed_no_reply", "no_longer_available")
                elif action == "REPLY" and reason in {"operationNotSupported", "parentCommentIsPrivate"}:
                    self.terminal(cid, "reviewed_no_reply", reason)
                else:
                    if entry.get("prompt_revision") == COMMENT_TASK.key:
                        self.counts.count("write_retry", entry.get("reply_basis"))
                    self.retry(cid, reason)
                    self.checkpoint()

    def start_reply_recheck(self):
        if self.data.get("reply_policy_version", 1) < REPLY_POLICY_VERSION:
            self.data["reply_policy_version"] = REPLY_POLICY_VERSION
            self.data["reply_recheck_started_at"] = time.time()
            self.data.pop("archive_token", None)
            self.checkpoint()

    def run(self):
        channel = self.api(self.youtube.channels().list(part="id", mine=True))
        self.channel_id = channel["items"][0]["id"]
        self.start_reply_recheck()
        self.apply_decisions()
        # Relieve backpressure first, then alternate recent and archive discovery.
        if len(self.queue) >= QUEUE_LIMIT - COMMENT_PAGE_SIZE:
            self.review_pending(batches=8)
            self.apply_decisions()
        # Under sustained load, rotate which source can fill the available
        # queue capacity first. Otherwise recent comments get first access.
        congested = len(self.queue) >= QUEUE_LIMIT - COMMENT_PAGE_SIZE * 2
        phase = self.data.get("scan_phase", 0)
        self.data["scan_phase"] = (phase + 1) % 3
        scanners = (lambda: self.scan(None, 2),
                    lambda: self.scan("archive_token", 3),
                    self.scan_replies)
        for scan in scanners[phase:] + scanners[:phase] if congested else scanners:
            if len(self.queue) < QUEUE_LIMIT:
                scan()
        self.review_pending()
        self.apply_decisions()


def audit_comments(state, youtube):
    """Compare a bounded sample of published video threads to saved decisions."""
    data = state.get("comment_manager", {})
    records = data.get("records", {})
    known = set(records) | set(data.get("queue", {})) | set(state.get("deleted_comments", []))
    recorded_replies = {record["reply_id"] for record in records.values() if record.get("reply_id")}
    videos_with_replies = {record.get("video") for record in records.values() if record.get("reply_id")}
    cutoff = time.time() - AUDIT_RECENT_SECONDS
    samples = {"recent": [], "older": []}
    for vid, video in state.get("analytics", {}).get("videos", {}).items():
        published = published_timestamp({"publishedAt": video.get("published_at")})
        count = video.get("metrics", {}).get("comments", 0)
        if published is not None:
            samples["recent" if published >= cutoff else "older"].append((vid in videos_with_replies, count, vid))
    owner = youtube.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    for age, candidates in samples.items():
        result = dict.fromkeys(("videos", "viewer_comments", "known_to_bot", "confirmed_replies", "incomplete"), 0)
        remaining_reply_lookups = 5
        for _, _, video in sorted(candidates, reverse=True)[:2]:
            try:
                page = youtube.commentThreads().list(part="snippet,replies", videoId=video,
                                                    moderationStatus="published", maxResults=100).execute()
            except HttpError as exc:
                if error_reason(exc) not in {"commentsDisabled", "videoNotFound"}:
                    raise
                result["incomplete"] += 1
                continue
            result["videos"] += 1
            result["incomplete"] += bool(page.get("nextPageToken"))
            seen = set()
            for thread in page.get("items", []):
                top = thread["snippet"]["topLevelComment"]
                replies = thread.get("replies", {}).get("comments", [])
                if len(replies) < thread["snippet"].get("totalReplyCount", 0):
                    if remaining_reply_lookups > 0:
                        remaining_reply_lookups -= 1
                        reply_page = youtube.comments().list(part="snippet", parentId=top["id"],
                                                             maxResults=100).execute()
                        replies = reply_page.get("items", [])
                    result["incomplete"] += len(replies) < thread["snippet"]["totalReplyCount"]
                for comment in [top, *replies]:
                    snippet = comment["snippet"]
                    if comment["id"] in seen or snippet.get("moderationStatus", "published") != "published":
                        continue
                    seen.add(comment["id"])
                    if (snippet.get("authorChannelId") or {}).get("value") == owner:
                        result["confirmed_replies"] += comment["id"] in recorded_replies
                    else:
                        result["viewer_comments"] += 1
                        result["known_to_bot"] += comment["id"] in known
        print("[COMMENT-AUDIT]", json.dumps({"age": age, **result}, sort_keys=True))


def main(audit=False):
    state = load_history()
    deadline = time.monotonic() + RUN_SECONDS
    if audit:
        youtube = get_authenticated_service()
        transport = getattr(youtube._http, "http", youtube._http)
        transport.timeout = 8
        audit_comments(state, youtube)
        return 0
    print("[COMMENTS] Checking YouTube for new comments and previously queued work.")
    review = CommentReview(state, None, deadline)
    try:
        if state.get("quota_exhausted_date") == review.reset:
            raise ReviewDeferred("youtube_daily_quota")
        youtube = get_authenticated_service()
        transport = getattr(youtube._http, "http", youtube._http)
        transport.timeout = 8
        review.youtube = youtube
        review.run()
    except ReviewDeferred as exc:
        review.deferred.add(str(exc))
        print(f"[COMMENT-AGENT] Checkpointed for the next run ({exc}).")
    except Exception as exc:
        review.stats["errors"] += 1
        print(f"[COMMENT-ERROR] {error_reason(exc)}")
        return 1
    finally:
        review.checkpoint()
        for line in comment_lines(review.data["last_run"]):
            print(f"[COMMENTS] {line}")
        flagged = sum(n for k, n in review.counts.run.items() if ".review_" in k)
        if flagged:
            print(f"[COMMENT-REVIEW] {flagged} kept for manual inspection. Check Studio published comments "
                  "against comment_manager.records with review_flag. No automated action pending.")
        print("[COMMENT-DECISIONS]", COMMENT_TASK.key, json.dumps(review.counts.run, sort_keys=True))
        print("[COMMENT-AGENT]", json.dumps(review.data["last_run"], sort_keys=True))
    return int(bool(review.stats["errors"] and not review.stats["reviewed"]
                    and not review.stats["replied"] and not review.stats["deleted"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit", action="store_true", help="Compare published comments with saved review state")
    raise SystemExit(main(audit=parser.parse_args().audit))
