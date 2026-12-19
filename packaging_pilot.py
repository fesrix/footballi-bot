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
DESCRIPTION_PILOT_VERSION = "persian-description-v1"
PILOT_SETTINGS = {
    TITLE_PILOT_VERSION: ("FOOTBALLI_TITLE_PILOT", "title_pilot_sources"),
    DESCRIPTION_PILOT_VERSION: ("FOOTBALLI_DESCRIPTION_PILOT", "description_pilot_sources"),
}
_OFFICIAL_SOURCE_ID = re.compile(r"footballi:[0-9]+")
_PERSON_REACTION = re.compile(r"واکنش ((?:سرمربی|مربی|کاپیتان|بازیکن|باشگاه|تیم) [^:|،]{2,35}?) (به .+)")
_ATTRIBUTED_TITLE = re.compile(r"[\u0600-\u06ff\u200c ]{3,40}[:：]\s*\S")
_EVENT_TITLE = re.compile(
    r"^(?:چرا |چطور |چگونه |آیا |تساوی |پیروزی |شکست |قهرمانی |پایان |حواشی |گلزنی )"
)
_VIDEO_INTRO = re.compile(r"^ببینید\s*[:：|]\s*")


def trial_roster(value, version=TITLE_PILOT_VERSION):
    """A single six-source cohort with three stable assignments per arm."""
    ids = value.split()
    sources = set(ids)
    if len(ids) != 6 or len(sources) != 6 or not all(map(_OFFICIAL_SOURCE_ID.fullmatch, sources)):
        return ()
    return tuple(sorted(sources, key=lambda key: hashlib.sha256(f"{version}:{key}".encode()).digest()))


def trial_assignment(state, source_id, *, is_short, priority_class, route, category):
    if is_short or priority_class or route != "telegram_review" or category != "VIDEO":
        return None, (), None
    active = [version for version, (flag, _) in PILOT_SETTINGS.items()
              if os.getenv(flag, "").strip().lower() == "true"]
    if len(active) != 1:
        return None, (), None
    version = active[0]
    flag, state_key = PILOT_SETTINGS[version]
    roster = trial_roster(os.getenv(f"{flag}_SOURCES", ""), version)
    frozen = state.get(state_key)
    if source_id not in roster or (frozen is not None and tuple(frozen) != roster):
        return None, (), None
    other = DESCRIPTION_PILOT_VERSION if version == TITLE_PILOT_VERSION else TITLE_PILOT_VERSION
    other_flag, other_key = PILOT_SETTINGS[other]
    other_roster = trial_roster(os.getenv(f"{other_flag}_SOURCES", ""), other)
    if set(roster).intersection((*other_roster, *state.get(other_key, ()))):
        return None, (), None
    return version, roster, "control" if source_id in roster[:3] else "treatment"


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


_DESCRIPTION_BREAK = re.compile(r"(?<=[.!؟?])\s+")
_DESCRIPTION_UNSAFE = re.compile(r"[…؛!?؟«»\"“”#]|\.{2,}|[\u202a-\u202e\u2066-\u2069]")
_DESCRIPTION_QUALIFIERS = re.compile(r"احتمال|شایع|ادعا|گمانه|تکذیب|تأیید نشده|تایید نشده|به گفته|به نقل|به ادعای")
_COMMON_WORDS = set("این آن در از به و را که با برای بر هم است بود شد شده کرد می شود فوتبالی ویدیو فیلم".split())


def description_terms(text):
    normalized = unicodedata.normalize("NFKC", text).translate(str.maketrans(
        "يك۱۲۳۴۵۶۷۸۹۰١٢٣٤٥٦٧٨٩٠", "یک12345678901234567890",
    ))
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Mn")
    return set(re.findall(r"[^\W_]+", normalized)) - _COMMON_WORDS


def source_description_variant(final_title, source_title, description):
    """Keep whole official source sentences together, including attribution."""
    text = " ".join((description or "").split())
    known = description_terms(final_title) | description_terms(source_title)
    if not text or len(description_terms(text) - known) < 2:
        return None, "no_new_context"
    # Reject snippets, quoted dialogue, and blocks whose sentence boundaries are unclear.
    if (_UNSAFE.search(text) or _DESCRIPTION_UNSAFE.search(text) or not text.endswith(".")
            or not re.search(r"[آ-ی]", text)):
        return None, "unsafe_source_context"
    scores = {(int(home), int(away)) for head in (final_title, source_title, text)
              for home, away in _SCORE.findall(head)}
    if len(scores) > 1 or (_DESCRIPTION_QUALIFIERS.search(final_title + " " + source_title)
                          and not _DESCRIPTION_QUALIFIERS.search(text)):
        return None, "unsafe_source_context"
    sentences = _DESCRIPTION_BREAK.split(text)
    if not 1 <= len(sentences) <= 2:
        return None, "unsafe_source_context"
    for sentence in sentences:
        if len(description_terms(sentence) - known) < 2:
            # Dropping one sentence can also drop its attribution or qualification.
            return None, "no_new_context"
        known.update(description_terms(sentence))
    if any(len(sentence) > 220 for sentence in sentences):
        return None, "unsafe_source_context"
    return text, "source_context"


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
    return stable_arm(source_id)


def stable_arm(source_id):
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

    parser = argparse.ArgumentParser(description="Preview Persian packaging from the official source.")
    parser.add_argument("source_title")
    parser.add_argument("--source-description")
    parser.add_argument("--final-title")
    args = parser.parse_args()
    if args.source_description is None:
        preview = source_title_variant(args.source_title)
        result = dict(zip(("title", "variant"), preview)) if preview else None
    else:
        context, outcome = source_description_variant(
            args.final_title or args.source_title, args.source_title, args.source_description,
        )
        result = {"description_context": context, "outcome": outcome}
    print(json.dumps(result, ensure_ascii=False))
