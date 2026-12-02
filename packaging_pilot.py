"""Stable pilot assignment and evidence-grounded Persian metadata."""

import hashlib
import os
import re
import unicodedata
from datetime import date, timedelta


PILOT_VERSION = "persian-packaging-v1"
CONTROL_VERSION = "legacy-v1"
TREATMENT_VERSION = "extractive-v1"
BRAND_TAGS = ["فوتبالی", "Footballi"]
_UNSAFE = re.compile(r"https?://|www\.|[@<>]|پخش\s+زنده|اختصاصی|باورنکردنی|فوری|تماس\s+با|تبلیغات", re.I)
_QUALIFIED = re.compile(r"احتمال|شایع|ادعا|گمانه|به گفته|(?:گفت|نوشته|نقل)\s*[:：]|تکذیب|تایید نشد|تأیید نشد|[؟?«»\"“”]")
_SCORE = re.compile(r"(?<!\d)(\d{1,2})\s*[-–—:−]\s*(\d{1,2})(?!\d)")


def assignment(source_id, *, is_short, priority_class, route, today):
    enabled = os.environ.get("FOOTBALLI_PACKAGING_PILOT", "").lower() == "true"
    if not enabled or not source_id or is_short or priority_class or route == "manual_link":
        return None
    try:
        start = date.fromisoformat(os.environ.get("FOOTBALLI_PACKAGING_START", ""))
    except ValueError:
        return None
    if not start <= today < start + timedelta(weeks=8):
        return None
    digest = hashlib.sha256(f"{PILOT_VERSION}:{source_id}".encode()).digest()
    return "treatment" if digest[0] % 2 else "control"


def clean(text):
    text = unicodedata.normalize("NFC", text or "").translate(str.maketrans("يك", "یک"))
    text = re.sub(r"[<>]|https?://\S+|www\.\S+|@\S+|#\S+", " ", text, flags=re.I)
    return " ".join(text.split())


def options(title, description, category):
    """Only allow full source clauses and preserve qualified source headlines."""
    original = clean(title)
    sentences = [
        clean(part) for part in re.split(r"(?<=[.!؟؛])\s+|[\r\n]+", description or "")
        if not _UNSAFE.search(part)
    ]
    sentences = list(dict.fromkeys(part for part in sentences if 12 <= len(part) <= 220))[:8]
    source_title = original
    if category == "SUMMARY":
        source_title = re.sub(r"^(?:خلاصه\s+(?:بازی|دیدار|مسابقه)|گل[‌\s]*های بازی)\s*[:،\-–]?\s*", "", original)
        source_title = f"خلاصه بازی {source_title}".strip()
        all_scores = {
            (int(home), int(away)) for part in [original, *sentences] for home, away in _SCORE.findall(part)
        }
        if len(all_scores) > 1:
            source_title = clean(_SCORE.sub("", source_title))
            sentences = [part for part in sentences if not _SCORE.search(part)]
    titles = [source_title]
    qualified = _QUALIFIED.search(original) or any(_QUALIFIED.search(part) for part in sentences)
    if category == "VIDEO" and not qualified:
        # A complete source sentence may itself supply the actual person and action.
        headline_words = set(re.findall(r"[^\W\d_]{3,}", original))
        titles.extend(part.rstrip(".؛") for part in sentences
                      if not _SCORE.search(part)
                      and len(headline_words & set(re.findall(r"[^\W\d_]{3,}", part))) >= 2)
    titles = list(dict.fromkeys(t for t in titles if 0 < len(t) <= 90 and not _UNSAFE.search(t)))
    return source_title, titles, sentences if not qualified else []


def build_metadata(selection, title, description, category):
    original, titles, sentences = options(title, description, category)
    if not isinstance(selection, dict):
        selection = {}
    chosen = selection.get("title")
    valid_title = isinstance(chosen, str) and chosen in titles
    final_title = chosen if valid_title else original
    # Do not truncate a source statement and risk losing its qualification.
    safe_title = final_title if len(final_title) <= 90 and not _UNSAFE.search(final_title) else ""
    if not safe_title:
        return None
    context = selection.get("description")
    valid_context = context == "" or (isinstance(context, str) and context in sentences)
    if not valid_title or not valid_context:
        safe_title = original if original in titles else ""
        if not safe_title:
            return None
        context = ""
    parts = [safe_title]
    if context and context.rstrip(".؛") != safe_title:
        parts.append(context)
    return {
        "title": safe_title,
        "description": ". ".join(part.rstrip(".؛") for part in parts) + "\n\n#فوتبالی",
        "tags": list(BRAND_TAGS),
        "packaging_outcome": "selected" if valid_title and valid_context else "source_fallback",
    }
