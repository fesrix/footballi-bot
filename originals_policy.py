"""Emergency publishing review for editorially cleared Footballi originals."""

import hashlib
import json
import os
import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests

from ai_tasks import TASKS
from config import ARVAN_BASE_URL, ARVAN_FALLBACK_MODELS
from programme_hold import blocked_programme, _text_values

APPROVALS = Path(__file__).with_name("approved_originals.json")
ARCHIVED_REASONS = {"excluded_content", "excluded_programme"}
OWNER_REVIEW = object()
EDITORIAL_REVIEW_MIGRATION = 4
FOOTBALLI_DEFAULT_KEYWORDS = "فوتبالی,ویدئو فوتبال,خلاصه بازی,حواشی فوتبال"
EDITORIAL_TOPICS = (
    ("fan", r"هوادار(?:ان|ی)?|تماشاگر(?:ان)?|روی سکوها|جو ورزشگاه|روی سکو"),
    ("matchday", r"حواشی|حاشیه های (?:قبل|بعد|بازی|مسابقه)|پیش بازی|(?:قبل|بعد|پیش|پس) از (?:بازی|مسابقه|دیدار)"),
    ("interview", r"مصاحبه|گفت\s*و?\s*گو|صحبت های|کنفرانس خبری|نشست خبری"),
)
EXPLICIT_BROADCAST = re.compile(
    r"تصاویر پخش مسابقه|پخش کامل مسابقه|(?:حاوی|همراه با) تصاویر (?:بازی|مسابقه)|"
    r"[|+＋]\s*(?:خلاصه (?:بازی|دیدار|مسابقه)|گل (?:اول|دوم|سوم|چهارم|پنجم)|تصاویر (?:بازی|مسابقه))|"
    r"match footage|match broadcast|match highlights|goal clip"
)
CLIP_TITLE = re.compile(
    r"خلاصه (?:بازی|دیدار|مسابقه)|بازی کامل|هایلایت بازی|صحنه گل|گل (?:اول|دوم|سوم|چهارم|پنجم)|"
    r"گل (?:های )?بازی|(?:^|[|:])\s*(?:گل|مهار|سیو|هایلایت)\b"
)


PRESS_DESCRIPTION = re.compile(r"^(?:ویدیو[:：]\s*)?(?:نشست خبری|کنفرانس خبری)(?!\w)")
FLOWER_SURNAME = re.compile(r"(?<!\w)گل[\s-]*محمدی(?!\w)")
ATTRIBUTED_TITLE = re.compile(r"^[^:：|+＋.!؟\d]{2,45}[:：]\s*(?=\S)")
GOAL_RECOLLECTION = re.compile(
    r"(?<!\w)گل\s+(?:ن?می\s+|ن?)(?:خورد|زد)(?:یم|ید|ند|م|ی)?(?!\w)"
)



def source_press_conference(candidate):
    """Recognize only a clear press conference in the official detail body."""
    from scrapers import normalize_persian

    key = source_key(candidate.get("source_url") or candidate.get("url"))
    description = candidate.get("source_editorial_description")
    return bool(key.startswith("footballi:") and candidate.get("exact_mp4") is True
                and isinstance(description, str)
                and PRESS_DESCRIPTION.search(normalize_persian(description)))


def press_quote_footage_title(title):
    """Keep clip markers while removing a named speaker's goal recollection."""
    title = FLOWER_SURNAME.sub("گلمحمدی", title)
    attribution = ATTRIBUTED_TITLE.match(title)
    if attribution:
        return title[:attribution.end()] + GOAL_RECOLLECTION.sub(" ", title[attribution.end():])
    return title


def editorial_review_topic(candidate, *, title_only=False):
    from scrapers import normalize_persian

    title = normalize_persian(candidate.get("title") or candidate.get("source_title") or "").casefold()
    clip = CLIP_TITLE.search(title)
    matches = []
    for topic, pattern in EDITORIAL_TOPICS:
        signal = re.search(rf"(?<!\w)(?:{pattern})(?!\w)", title)
        if signal and (clip is None or signal.start() < clip.start()):
            matches.append((signal.start(), topic))
    if matches:
        return min(matches)[1]
    if not title_only and source_press_conference(candidate):
        if not CLIP_TITLE.search(press_quote_footage_title(title)):
            return "interview"
    return ""


def originals_only():
    return os.getenv("FOOTBALLI_ORIGINALS_ONLY", "").strip().casefold() != "false"


def source_key(value):
    try:
        url = urlsplit(value or "")
    except ValueError:
        return ""
    if url.scheme != "https":
        return ""
    if url.netloc in {"footballi.net", "www.footballi.net"}:
        match = re.fullmatch(r"/video/(\d+)(?:/[^/]*)?/?", url.path)
        return f"footballi:{match[1]}" if match else ""
    if url.netloc in {"instagram.com", "www.instagram.com"}:
        match = re.fullmatch(r"/(?:p|reel)/([\w-]+)/?", url.path, re.ASCII)
        return f"instagram:{match[1]}" if match else ""
    return ""


def load_approvals():
    try:
        entries = json.loads(APPROVALS.read_text(encoding="utf-8"))
        if not isinstance(entries, dict):
            raise ValueError("expected object")
    except (OSError, ValueError):
        print("[ORIGINALS] Approval file unavailable or invalid")
        return {}
    approvals = {}
    for url, record in entries.items():
        key = source_key(url)
        if (key and isinstance(record, dict)
                and isinstance(record.get("production_evidence"), str)
                and record["production_evidence"].strip()
                and record.get("visual_rights_confirmed") is True
                and record.get("audio_rights_confirmed") is True
                and re.fullmatch(r"[a-fA-F0-9]{64}", str(record.get("sha256", "")))):
            if key in approvals:
                print("[ORIGINALS] Ambiguous duplicate source in approval file")
                return {}
            approvals[key] = {name: value for name, value in record.items() if name != "route"}
    return approvals


def review_source_tags(candidate):
    """Drop the shared site keywords while retaining video-specific tags."""
    from scrapers import normalize_persian

    tags = candidate.get("source_tags")
    key = source_key(candidate.get("source_url") or candidate.get("url"))
    if not key.startswith("footballi:"):
        return tags
    default = normalize_persian(FOOTBALLI_DEFAULT_KEYWORDS).replace(" ", "")

    def is_default(value):
        return (isinstance(value, str)
                and normalize_persian(value).replace("،", ",").replace(" ", "") == default)

    if isinstance(tags, list):
        return [tag for tag in tags if not is_default(tag)]
    return "" if is_default(tags) else tags


def prohibited(candidate, *extra, diagnostic=None):
    def excluded(code):
        if diagnostic is not None:
            diagnostic["factor"] = code
        return "excluded_content"

    from scrapers import is_match_broadcast_footage, normalize_persian

    fields = {k: v for k, v in candidate.items() if k not in {
        "category", "priority_reason", "programme_hold", "originals_decision"
    }}
    if "source_tags" in fields:
        fields["source_tags"] = review_source_tags(candidate)
    editorial = editorial_review_topic(candidate)
    if candidate.get("category") in {"FOOTBALL_BARTAR", "SHABHAYE_FOOTBALLI"} or (
            candidate.get("category") == "SUMMARY" and not editorial):
        return excluded("category")
    if blocked_programme(fields, *extra, force=True):
        return "excluded_programme"
    if editorial:
        if source_press_conference(candidate) and not editorial_review_topic(candidate, title_only=True):
            # The body can establish the format, not excuse a clip title or
            # real footage indicators. Avoid treating Golmohammadi as a goal.
            title = normalize_persian(candidate.get("title") or candidate.get("source_title") or "").casefold()
            description = normalize_persian(candidate["source_editorial_description"]).casefold()
            if (is_match_broadcast_footage(press_quote_footage_title(title))
                    or CLIP_TITLE.search(description)
                    or any(is_match_broadcast_footage(normalize_persian(value).casefold())
                           for value in _text_values(review_source_tags(candidate)))):
                return excluded("press_footage")
        if any(EXPLICIT_BROADCAST.search(re.sub(r"[-_/]", " ", normalize_persian(unquote(value)).casefold()))
               for value in _text_values((fields, extra))):
            return excluded("explicit_broadcast")
        for metadata in extra:
            if isinstance(metadata, dict):
                title = normalize_persian(metadata.get("title") or "").casefold()
                if CLIP_TITLE.search(title) and not editorial_review_topic(metadata):
                    return excluded("extra_title")
        return ""
    for value in _text_values((fields, extra)):
        normalized = normalize_persian(unquote(value)).casefold()
        separated = re.sub(r"[-_/]", " ", normalized)
        if (is_match_broadcast_footage(separated) or "صحنه گل" in separated
                or EXPLICIT_BROADCAST.search(separated)):
            return excluded("strict_footage")
    return ""


def official_reel(candidate):
    metadata = candidate.get("source_metadata") or {}
    return (candidate.get("source") == "instagram"
            and source_key(candidate.get("source_url") or candidate.get("url")).startswith("instagram:")
            and isinstance(metadata, dict)
            and str(metadata.get("ownerUsername", "")).casefold() == "footballiapp")


def _refereeing_report_lead(candidate):
    """Recognize a match narrative followed by explicit officiating analysis.

    This is evidence for *private review*, not evidence of media rights. The
    independently enforced broadcast and programme exclusions stay in force.
    """
    from scrapers import normalize_persian
    from source_packaging import contains_source_instruction, instagram_caption_headline

    raw = candidate.get("instagram_raw_caption")
    if (not isinstance(raw, str) or not 0 < len(raw) <= 5000
            or contains_source_instruction(raw)):
        return ""
    lead = normalize_persian(instagram_caption_headline(raw)).casefold()
    if (not re.match(r"^(?:در جریان|در حین|در طول) (?:بازی|دیدار|مسابقه)\b", lead)
            or CLIP_TITLE.search(lead) or EXPLICIT_BROADCAST.search(lead)
            or not re.search(r"\b(?:داور|قضاوت|داوری)\b", lead)
            or not re.search(r"مردود|خطا|پنالتی|اخراج|آفساید|کارت (?:زرد|قرمز)|تصمیم", lead)):
        return ""
    for line in raw.splitlines()[1:]:
        text = normalize_persian(line).casefold().lstrip("📝💬✍️🎙🎤📌 ")
        if (re.match(r"^(?:(?:اکثر|برخی|شماری از|تعدادی از) )?کارشناس(?:ان)? داوری\b", text)
                and re.search(r"\b(?:معتقدند|معتقد است|نظر|گفت|گفتند|اعلام کرد|اعلام کردند|بررسی کردند|بررسی کرد|تحلیل کردند|تحلیل کرد)\b", text)
                and re.search(r"\b(?:تصمیم|داور|خطا|قضاوت|پنالتی|آفساید|اخراج|مردود|صحیح|اشتباه)\b", text)):
            return lead
    return ""


# Match descriptions of the footage itself independently of surrounding
# editorial language. A discussion, poll or hashtag cannot clear another clip.
_REEL_FOOTAGE = re.compile(
    r"^(?:نوستالژی|آرشیو) (?:دربی|شهرآورد|بازی|دیدار|مسابقه)\b|"
    r"خلاصه (?:بازی|دیدار|مسابقه)|بازی کامل|پخش (?:زنده|مستقیم) (?:بازی|دیدار|مسابقه)|"
    r"(?:تصاویر|فیلم|ویدیو|بازپخش|تکرار|صحنه|صحنه های|لحظات حساس) (?:ای از |از )?(?:گل|بازی|مسابقه|دیدار|پنالتی|درگیری)\b|"
    r"(?:گل های|گلهای|تمام گل ها) (?:بازی|دیدار|مسابقه|برتر)\b|"
    r"هایلایت (?:بازی|مسابقه|دیدار)|ضربات پنالتی بازی|زاویه پشت دروازه|"
    r"\b(?:match highlights|full match|goal replay|match clips?)\b"
)
_REEL_CLIP = re.compile(
    r"(?:^|[|+؛:])\s*(?:گل|سوپرگل|مهار|سیو|هایلایت|highlights?|goals?)\b|"
    r"\bگل (?!را\b)(?:[آ-ی]+ ){1,5}(?:به|مقابل|برابر) \S+"
)


_DISCLOSED_CLIP = re.compile(
    r"(?:همراه با|به همراه|حاوی|شامل|میکس|[|+＋])\s*(?:پخش |بازپخش )?"
    r"(?:گل|مهار|سیو|هایلایت|خلاصه بازی|تصاویر مسابقه|تصاویر بازی|صحنه های بازی)\b"
)
_CLIP_HEADING = re.compile(
    r"^(?:پخش (?:زنده|مستقیم) (?:بازی|مسابقه|دیدار)|"
    r"تصاویر (?:مسابقه|بازی) (?:و مصاحبه|و گفت و گو|از زاویه)|بازپخش (?:گل|بازی)|خلاصه (?:بازی|مسابقه|دیدار)|"
    r"هایلایت بازی|گل (?:اول|دوم|سوم|چهارم|پنجم)|گل (?!(?:خوردیم|زدیم|زدم|خوردند|زدند|را|که)\b)(?:[آ-ی]+ ){1,5}(?:به|مقابل|برابر) \S+)\b"
)
_REPORTED_SPEECH = re.compile(
    r"\b(?:چرا|آیا|چطور|چگونه|مصاحبه با|تحلیل|کارشناسی|نشست خبری|نظر|واکنش|"
    r"صحبت های|درباره|گفت|می گوید|توضیح داد|اعلام کرد|معتقد است|نقد کرد|"
    r"گفتیم|زدیم|زدم|خوردیم|می زدیم|می زدم|می خوردیم|می خواستیم|معتقدیم|شدیم|کردیم|بودم|بودیم)\b"
)


def _reel_footage_signal(candidate, extra, *, reconsidering):
    from scrapers import normalize_persian

    metadata = candidate.get("source_metadata") or {}
    fields = (candidate.get("title"), candidate.get("source_title"), metadata.get("title"),
              metadata.get("alt"), candidate.get("description"), candidate.get("instagram_raw_caption"),
              candidate.get("source_editorial_description"), extra)
    for value in _text_values(fields):
        for line in re.sub(r"#[^\s#]+", "", value).splitlines():
            text = re.sub(r"[-_/]", " ", normalize_persian(unquote(line)).casefold())
            text = re.sub(r"^[^\w]+", "", text)
            if _DISCLOSED_CLIP.search(text):
                return True
            # A poll or an interview in a different clause cannot clear a clip.
            for part in re.findall(r"[^؛.!؟?|+＋]+[؟?]?", text):
                clause = re.sub(r"^[^\w]+", "", part).strip()
                if not clause:
                    continue
                if _CLIP_HEADING.match(clause):
                    if re.search(r"\b(?:و مصاحبه|و گفت و گو|از زاویه پشت دروازه)\b", clause):
                        return True
                    # A heading needs to stand alone, not be the subject of
                    # a question or an attributed statement.
                    if not (clause.endswith(("؟", "?")) or re.search(
                            r"\b(?:بود|نبود|است|نیست|شد|نشد|دیدم|ندیدم|گفت|کرد|کردند|زدیم|خوردیم)\s*»?$",
                            clause)):
                        return True
                # Broad vocabulary is only a safeguard against relaxing a
                # previous rejection. Never promote it into a new exclusion.
                if not reconsidering:
                    continue
                if _REEL_FOOTAGE.search(clause) or re.search(r"^(?:تصاویر|ویدیو|فیلم|بازپخش) (?:سیو|مهار|هایلایت)\b", clause):
                    return True
                if re.fullmatch(r"[آ-ی ]{2,50}:\s*گل .+ (?:بود|نبود|است|نیست|شد|نشد)", clause):
                    continue
                if _REEL_CLIP.search(clause) and not _REPORTED_SPEECH.search(clause):
                    return True
    return False


def review_prohibited(candidate, *extra, diagnostic=None, allow_ambiguous=True):
    """Only relax weak text matches for new private reviews of official Reels."""
    trace = {}
    reason = _review_rule(candidate, *extra, diagnostic=trace)
    if diagnostic is not None:
        diagnostic.update(trace)
    if reason == "excluded_programme" or not official_reel(candidate):
        return reason
    raw = candidate.get("instagram_raw_caption")
    if _reel_footage_signal(candidate, extra, reconsidering=bool(reason)):
        if diagnostic is not None and not reason:
            diagnostic["factor"] = "explicit_clip"
        return "excluded_content"
    if (not allow_ambiguous or not isinstance(raw, str) or not raw.strip()
            or reason != "excluded_content"
            or trace.get("factor") not in {"primary_title", "source_title", "metadata_title",
                                           "source_alt", "caption_line", "extra_title"}):
        return reason
    from source_packaging import contains_source_instruction
    from scrapers import normalize_persian

    # Keep live play-by-play under the existing specialist referee check.
    if (candidate.get("category") in {"FOOTBALL_BARTAR", "SHABHAYE_FOOTBALLI"}
            or len(raw) > 5000 or contains_source_instruction(raw)
            or not re.search(r"[آ-ی]", re.sub(r"#[^\s#]+", "", raw))
            or re.match(r"^(?:در جریان|در حین|در طول) (?:بازی|دیدار|مسابقه)\b",
                        normalize_persian(candidate.get("title") or ""))):
        return reason
    if diagnostic is not None:
        diagnostic["private_review"] = True
    return ""


def _review_rule(candidate, *extra, diagnostic=None):
    """Private review only: generic tags are not proof of retransmitted footage."""
    from scrapers import normalize_persian, is_match_broadcast_footage

    reason = prohibited(candidate, *extra)
    if reason != "excluded_content" or not official_reel(candidate):
        return reason
    # Preserve all explicit programme, footage and mixed-footage signals.
    if owner_programme_hold(candidate, *extra):
        return "excluded_programme"
    def excluded(code):
        if diagnostic is not None:
            diagnostic["factor"] = code
        return reason

    def clean(value):
        return re.sub(r"[-_/]", " ", normalize_persian(unquote(value)).casefold())
    if any(EXPLICIT_BROADCAST.search(clean(value)) for value in _text_values((candidate, extra))):
        return excluded("explicit_broadcast")
    metadata = candidate.get("source_metadata") or {}
    # Source title/alt and prose, as opposed to incidental tags or music labels.
    primary = [("primary_title", candidate.get("title")), ("source_title", candidate.get("source_title")),
               ("metadata_title", metadata.get("title")), ("source_alt", metadata.get("alt"))]
    for entry in extra:
        if isinstance(entry, dict):
            primary.append(("extra_title", entry.get("title")))
        elif isinstance(entry, str):
            primary.append(("extra_text", entry))
    editorial_signal = re.compile(r"مصاحبه|گفت\s*و?\s*گو|صحبت[\s‌]*(?:های|ها)|واکنش|درباره|نشست خبری|کنفرانس خبری|تحلیل|کارشناسی|نظر")
    referee_lead = _refereeing_report_lead(candidate)
    for channel, value in ((code, text) for code, field in primary
                           for text in _text_values(field)):
        text = clean(value)
        editorial = editorial_signal.search(text)
        clip = CLIP_TITLE.search(text)
        if (clip and (not editorial or clip.start() < editorial.start())
                or is_match_broadcast_footage(text) and not editorial
                and not (referee_lead and text == referee_lead)):
            return excluded(channel)
    captions = [candidate.get("description"), candidate.get("instagram_raw_caption"),
                candidate.get("source_editorial_description")]
    # An interview lead can contextualize a quotation on a later line,
    # but never excuse a standalone highlights/clip heading or disclosure.
    context = bool(referee_lead) or any(editorial_signal.search(clean(value)) for value in _text_values(captions))
    for value in _text_values(captions):
        prose = re.sub(r"#[^\s#]+", "", value)
        for line in prose.splitlines():
            text = clean(line).strip(" .:📌🎥")
            heading = CLIP_TITLE.match(text)
            # A bare "goal" can begin a speaker's first-person recollection,
            # e.g. "گل‌های حساس می‌زدیم". A specific clip heading still blocks.
            quoted_recollection = (context and heading and heading.group(0).strip() == "گل"
                                    and re.search(r"\bمی\s+\w+(?:یم|م)\b", text))
            if text and ((heading and not quoted_recollection) or (
                    is_match_broadcast_footage(text) and not context and not editorial_signal.search(text))):
                return excluded("caption_line")
    if candidate.get("category") in {"FOOTBALL_BARTAR", "SHABHAYE_FOOTBALLI"}:
        return excluded("category")
    return ""


def owner_review(record):
    return record.get("_owner_review") is OWNER_REVIEW


def owner_programme_hold(candidate, *extra):
    """Keep the separate programme hold for ordinary owner-reviewed uploads."""
    hold = candidate.get("programme_hold")
    fields = {key: value for key, value in candidate.items()
              if key not in {"category", "priority_reason", "programme_hold", "originals_decision"}}
    return bool((hold and hold != "excluded_content")
                or candidate.get("category") in {"FOOTBALL_BARTAR", "SHABHAYE_FOOTBALLI"}
                or blocked_programme(fields, *extra, force=True))


def exclusion_fields(candidate, metadata, path, reason):
    """Identify the policy inputs involved without logging their contents."""
    if prohibited(candidate) == reason:
        return "source"
    fields = [field for field, value in metadata.items()
              if prohibited(candidate, {field: value}) == reason]
    if prohibited(candidate, Path(path).name) == reason:
        fields.append("filename")
    return ",".join(fields) or "unknown"


def admission(candidate, approvals, *, diagnostic=None):
    key = source_key(candidate.get("source_url") or candidate.get("url"))
    record = approvals.get(key) if key else None
    if record and record.get("route") == "manual_link" and key.startswith("footballi:"):
        return record, ""
    if record and owner_review(record):
        return record, "excluded_programme" if owner_programme_hold(candidate) else ""
    reason = (prohibited(candidate, diagnostic=diagnostic) if record
              else review_prohibited(candidate, diagnostic=diagnostic))
    if reason:
        return None, reason
    return (record, "") if record else (None, "editorial_approval_missing")


def audit_with_ai(candidate, final, evidence, *, screening=False):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    fallback_key = os.getenv("ARVAN_API_KEY", "").strip()
    payload = {k: candidate[k] for k in ("title", "description", "source_editorial_description", "source_tags", "source_metadata") if k in candidate}
    if "source_tags" in payload:
        payload["source_tags"] = review_source_tags(candidate)
    payload.update(final=final, production_evidence=evidence)
    instructions = TASKS["originality_screen" if screening else "originality_final"].prompt
    data = json.dumps(payload, ensure_ascii=False)
    providers = []
    if key:
        providers.append((
            "Gemini",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
            {"x-goog-api-key": key},
            {"systemInstruction": {"parts": [{"text": instructions}]},
             "contents": [{"role": "user", "parts": [{"text": data}]}],
             "generationConfig": {"responseMimeType": "application/json", "temperature": 0}},
            lambda body: body["candidates"][0]["content"]["parts"][0]["text"],
        ))
    if fallback_key:
        for model in ARVAN_FALLBACK_MODELS:
            providers.append((
                f"Arvan {model}", f"{ARVAN_BASE_URL}/chat/completions",
                {"Authorization": f"Bearer {fallback_key}"},
                {"model": model, "temperature": 0, "max_completion_tokens": 1024,
                 "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": data}]},
                lambda body: body["choices"][0]["message"]["content"],
            ))
    for name, url, headers, body, extract_text in providers:
        try:
            response = requests.post(url, headers=headers, json=body, allow_redirects=False, timeout=(5, 15))
            response.raise_for_status()
            answer = extract_text(response.json()).strip()
            answer = re.sub(r"\A```(?:json)?\s*(.*?)\s*```\Z", r"\1", answer, flags=re.DOTALL)
            result = json.loads(answer)
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else "unknown"
            print(f"[ORIGINALS-AI] {name} HTTP {code}")
            continue
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            print(f"[ORIGINALS-AI] {name} unavailable ({type(exc).__name__})")
            continue
        if (isinstance(result, dict) and set(result) == {"footballi_original", "third_party_or_excluded"}
                and result["footballi_original"] is True and result["third_party_or_excluded"] is False):
            print(f"[ORIGINALS-AI] {name} passed {'screening' if screening else 'final review'}.")
            return "approved"
        if screening and isinstance(result, dict) and result.get("third_party_or_excluded") is True:
            return "ai_third_party"
        return "ai_unconfirmed"
    return "ai_unavailable"


def file_sha256(path):
    with open(path, "rb") as media:
        return hashlib.file_digest(media, "sha256").hexdigest()


def verify_upload(candidate, path, final, approvals=None):
    record, reason = admission(candidate, load_approvals() if approvals is None else approvals)
    if not reason and record.get("route") != "manual_link":
        if owner_review(record):
            if owner_programme_hold(candidate, final, Path(path).name):
                reason = "excluded_programme"
        else:
            reason = prohibited(candidate, final, Path(path).name)
    if reason:
        return reason
    try:
        actual_hash = file_sha256(path)
    except OSError:
        return "file_unreadable"
    if actual_hash != record["sha256"].lower():
        return "file_hash_mismatch"
    if record.get("route") in {"manual_link", "telegram_review", "trusted_show"}:
        return "approved"
    return audit_with_ai(candidate, final, record["production_evidence"])


def remember_instagram_review_link(state, item):
    """Keep only the verified canonical identity for a private, link-only proposal."""
    if not official_reel(item):
        return
    key = source_key(item.get("source_url") or item.get("url"))
    records = state.get("telegram_review", {}).get("items", {})
    if key in records or key in state.get("originals_exclusions", {}):
        return
    if any(source_key(url) == key for url in
           state.get("uploaded_urls", []) + state.get("rejected_urls", [])):
        return
    state.setdefault("instagram_review_links", {}).setdefault(key, {"status": "pending"})


def repartition_queue(state, candidates=(), *, approvals=None, rejected=()):
    pending, held = [], []
    approvals = load_approvals() if approvals is None else approvals
    seen = set()
    exclusions = state.setdefault("originals_exclusions", {})
    reviews = state.get("telegram_review", {}).get("items", {})
    candidates = list(candidates)
    previous = {source_key(item.get("source_url") or item.get("url"))
                for item in state["pending_queue"] + state.get("originals_waiting", [])}
    for candidate in candidates:
        key = source_key(candidate.get("source_url") or candidate.get("url"))
        if key not in previous and key not in rejected and official_reel(candidate):
            remember_instagram_review_link(state, candidate)
            # All newly discovered Instagram Reels require a human decision.
            candidate["instagram_manual_decision_required"] = True
    for item in [*candidates, *state["pending_queue"], *state.get("originals_waiting", [])]:
        url = item.get("source_url") or item.get("url") or ""
        key = source_key(url)
        identity = key or url
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        review = reviews.get(key, {})
        manual = key.startswith("footballi:") and (
            approvals.get(key, {}).get("route") == "manual_link"
            or (review.get("request_message_id") and not review.get("preview")
                and review.get("status") in {"file_changed", "waiting"})
        )
        owner = owner_review(approvals.get(key, {}))
        if key in exclusions and not manual:
            if not owner or exclusions[key] != "excluded_content":
                continue
            exclusions.pop(key)
        if owner and item.get("programme_hold") == "excluded_content":
            item.pop("programme_hold")
        diagnostic = {}
        _, reason = admission(item, approvals, diagnostic=diagnostic)
        if key and reason in ARCHIVED_REASONS and not manual:
            exclusions[key] = reason
            evidence = "programme" if reason == "excluded_programme" else "source"
            if reason == "excluded_content" and official_reel(item):
                # Strict records bypass private review. Never infer a field by retesting.
                evidence = diagnostic.get("factor", "unknown")
            print(f"[ORIGINALS] Archived source kind={key.split(':', 1)[0]} reason={reason} evidence={evidence}")
            continue
        if identity in rejected:
            reason = "telegram_rejected"
        if reason or item.get("originals_decision") in {None, "editorial_approval_missing", "approved"}:
            item["originals_decision"] = reason or "awaiting_file_and_ai"
        (held if reason else pending).append(item)
    state["pending_queue"], state["originals_waiting"] = pending, held
    return approvals


def reconsider_recent_exclusions(state, now):
    """Revisit a bounded set of recent URLs after an editorial rule change."""
    if state.get("editorial_review_migration", 0) >= EDITORIAL_REVIEW_MIGRATION:
        return 0
    state["editorial_review_migration"] = EDITORIAL_REVIEW_MIGRATION
    recent = state.get("footballi_recent_publications", {})
    exclusions = state.get("originals_exclusions", {})
    keys = [f"footballi:{identifier}" for identifier, seen_at in recent.items()
            if isinstance(seen_at, (int, float)) and 0 <= now - seen_at <= 48 * 3600
            and exclusions.get(f"footballi:{identifier}") == "excluded_content"]
    reopened = keys[:24]
    for key in reopened:
        exclusions.pop(key)
    return len(reopened)


def report_queue(state, *, newly_archived=None):
    held = state.get("originals_waiting", [])
    waiting = Counter(item.get("originals_decision", "unreviewed") for item in held)
    archived = Counter(state.get("originals_exclusions", {}).values())
    summary = (f"[ORIGINALS] Ready: {len(state['pending_queue'])} | Waiting: {len(held)} "
               f"{dict(waiting)} | Archived: {sum(archived.values())} {dict(archived)}")
    if newly_archived is not None:
        summary += f" | Added to archive this run: {newly_archived}"
    print(summary)
