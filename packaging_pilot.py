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



TITLE_PILOT_VERSION = "persian-title-v2"
_TITLE_SOURCE_ID = re.compile(r"footballi:[0-9]+")
_PERSON_REACTION = re.compile(r"واکنش ((?:سرمربی|مربی|کاپیتان|بازیکن|باشگاه|تیم) [^:|،]{2,35}?) (به .+)")
_ATTRIBUTED_TITLE = re.compile(r"[\u0600-\u06ff\u200c ]{3,40}[:：]\s*\S")
_EVENT_TITLE = re.compile(
    r"^(?:چرا |چطور |چگونه |آیا |تساوی |پیروزی |شکست |قهرمانی |پایان |حواشی |گلزنی )"
)
_VIDEO_INTRO = re.compile(r"^ببینید\s*[:：|]\s*")


def title_roster(value):
    """A single six-source cohort with three stable assignments per arm."""
    ids = value.split()
    sources = set(ids)
    if len(ids) != 6 or len(sources) != 6 or not all(map(_TITLE_SOURCE_ID.fullmatch, sources)):
        return ()
    return tuple(sorted(sources, key=lambda key: hashlib.sha256(
        f"{TITLE_PILOT_VERSION}:{key}".encode()).hexdigest()))


def title_assignment(state, source_id, *, is_short, priority_class, route, category):
    if (os.getenv("FOOTBALLI_TITLE_PILOT", "").strip().lower() != "true"
            or is_short or priority_class or route != "telegram_review" or category != "VIDEO"):
        return (), None
    roster = title_roster(os.getenv("FOOTBALLI_TITLE_PILOT_SOURCES", ""))
    frozen = state.get("title_pilot_sources")
    if source_id not in roster or (frozen is not None and tuple(frozen) != roster):
        return (), None
    return roster, "control" if source_id in roster[:3] else "treatment"


def source_title_variant(title):
    """Move source wording conservatively and keep questions and attribution intact."""
    title = " ".join(title.split())
    if not 0 < len(title) <= 90 or _UNSAFE.search(title) or not re.search(r"[آ-ی]", title):
        return None
    if reaction := _PERSON_REACTION.fullmatch(title):
        if not _QUALIFIED.search(title):
            subject, event = reaction.groups()
            return f"{subject} | واکنش {event}", "person_team_first"
    event = _VIDEO_INTRO.sub("", title)
    if _EVENT_TITLE.match(event) or (event != title and event.endswith(("؟", "?"))):
        return event, "event_question_first"
    if event == title and _ATTRIBUTED_TITLE.match(title):
        return title, "person_team_first"
    if title.endswith(("؟", "?")):
        return title, "event_question_first"
    return title, "source_headline"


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


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Preview a Persian title from the official source headline.")
    parser.add_argument("source_title")
    args = parser.parse_args()
    proposal = source_title_variant(args.source_title)
    print(json.dumps(dict(zip(("title", "variant"), proposal)) if proposal else None, ensure_ascii=False))
