"""Source-backed choices for the active upload metadata generator."""

import re
import html
import unicodedata

from ai_tasks import TASKS

from config import IRANIAN_DOMESTIC_CLUBS
import packaging_pilot as pilot
from config import VIDEOCAST_KEYWORDS, YOUTUBE_TITLE_LIMIT


DESCRIPTION_PROMPT_VERSION = f"grounded-prose-v{TASKS['grounded-prose'].version}"

_INSTRUCTIONS = re.compile(
    r"ignore (?:all |the |any )?(?:previous |prior )?(?:instructions?|rules?)|system prompt|"
    r"(?:دستور|دستورالعمل).{0,25}نادیده|دستورات قبلی|"
    r"(?:بنویس|اضافه کن).{0,25}(?:هشتگ|عنوان)|(?:هشتگ|عنوان).{0,25}(?:بنویس|اضافه کن)",
    re.IGNORECASE,
)
_ACTOR = re.compile(
    r"^(نشست خبری|کنفرانس خبری|گفت[‌ ]و[‌ ]گو|مصاحبه با|دیدار|ملاقات|گریه) (.{3,45}?) "
    r"((?:پس از|پیش از|قبل از|بعد از|درباره|در مورد|با|در) .+)$"
)
_QUALIFIED = re.compile(r"شایع|احتمال|ادعا|گمانه|به گفته|به نقل|تأیید نشد|تایید نشد|[؟?«»\"“”]")
_SCORE = re.compile(r"(?<!\d)(\d{1,2})\s*(?:[-–—:−]|بر)\s*(\d{1,2})(?!\d)")
_SENTENCE = re.compile(r"(?<=[.!؟?])(?:\s+|(?=[آ-ی]))")
_TREND = {"وایرال", "اکسپلور", "ترند", "فوری", "viral", "trending", "fyp", "shorts"}
_BRAND = ["فوتبالی", "Footballi"]


POSHTE_KHAT_TITLE = "پُشتِ خَط"
_PERSIAN_MARKS = r"[\u064B-\u065F\u0670]*"
POSHTE_KHAT_TITLE_RE = re.compile(
    r"(?<!\w)" + _PERSIAN_MARKS.join("پشت") + _PERSIAN_MARKS
    + r"[\s\u200c\u200d_-]*" + _PERSIAN_MARKS.join("خط") + _PERSIAN_MARKS + r"(?!\w)"
)

# Canonicalize the name in prose without spanning lines, URLs or hashtags.
_POSHTE_KHAT_PROSE_RE = re.compile(
    r"(?<!\w)" + _PERSIAN_MARKS.join("پشت") + _PERSIAN_MARKS
    + r"[ \t\u200c\u200d_-]*" + _PERSIAN_MARKS.join("خط") + _PERSIAN_MARKS + r"(?!\w)"
)
_POSHTE_KHAT_PROTECTED = re.compile(r"https?://[^\s]+|www\.[^\s]+|[#@][\w\u200c]+", re.I)
_POSHTE_KHAT_LITERAL_SUFFIX = re.compile(
    r"^\s+(?:دروازه|دفاع|کناری|عرضی|تلفن|مرز|مخابرات|جریمه|پنالتی|نیمه)\b"
)


_EPISODE_PREFIX = re.compile(
    r"^[ \t]*" + _POSHTE_KHAT_PROSE_RE.pattern + r"[ \t\u200c\u200d]*[/／|][ \t\u200c\u200d]*(?=[^\s/／|])"
)
_EPISODE_INTRO = re.compile(
    r"^([ \t]*(?:(?:در )?(?:این )?(?:قسمت|اپیزود) از |در )?(?:برنامه(?:ٔ|‌ی| ی)? )?[«\"]?)"
    + _POSHTE_KHAT_PROSE_RE.pattern + r"(?:[ \t\u200c]+فوتبالی(?!\w))?"
)


def poshte_khat_episode(title):
    """A delimited website episode prefix, independent of the broad show detector."""
    return isinstance(title, str) and bool(_EPISODE_PREFIX.match(title))


def episode_title(title):
    styled = _EPISODE_PREFIX.sub(POSHTE_KHAT_TITLE + " | ", title, count=1)
    # Keep the already validated wording if separator spacing would exceed the cap.
    return styled if website_title_valid(styled) else title


_EPISODE_EDGE = _POSHTE_KHAT_PROSE_RE.pattern + r"(?:[ \t\u200c]+فوتبالی)?"
_EPISODE_DIVIDER = r"[ \t\u200c\u200d]*[/／|][ \t\u200c\u200d]*"
_SHOW_START = re.compile(r"^[ \t]*" + _EPISODE_EDGE + _EPISODE_DIVIDER)
_SHOW_END = re.compile(_EPISODE_DIVIDER + _EPISODE_EDGE + r"[ \t\u200c\u200d]*$")


def trusted_episode_subject(title):
    """Remove only delimited edge labels on a verified website episode."""
    subject = title
    while True:
        clean = _SHOW_END.sub("", _SHOW_START.sub("", subject, count=1), count=1)
        if clean == subject:
            break
        subject = clean.strip(" \t")
    if subject == title or not subject or re.fullmatch(_EPISODE_EDGE, subject):
        return ""
    return subject


def subject_first_episode_title(title):
    """Keep the complete subject, using compact spacing only at the limit."""
    subject = trusted_episode_subject(title)
    if subject:
        for separator in (" | ", "|"):
            result = subject + separator + POSHTE_KHAT_TITLE
            if website_title_valid(result):
                return result
    return title


def episode_intro(description):
    """Style the first line only, after source copy, tags and credit are assembled."""
    label = "پشت خط فوتبالی"
    first, newline, rest = description.partition("\n")
    match = _EPISODE_INTRO.match(first)
    if match and not _POSHTE_KHAT_LITERAL_SUFFIX.match(first[match.end():]):
        tail = first[match.end():]
        # Keep an existing publisher name outside closing quotation marks.
        if re.match(r'^[»"][ \t]+فوتبالی(?!\w)', tail):
            label = "پشت خط"
        styled = match[1] + label + tail + newline + rest
    elif _POSHTE_KHAT_PROSE_RE.search(description) or not first or first.startswith(("#", "http")):
        return description
    else:
        styled = "این ویدیو از برنامهٔ پشت خط فوتبالی است.\n" + description
    return styled if len(styled) <= 5000 else description


def canonicalize_poshte_khat(text, *, programme=False):
    """Change the spelling of this name only; never add words or edit links."""
    if not isinstance(text, str) or not text:
        return text
    protected = [match.span() for match in _POSHTE_KHAT_PROTECTED.finditer(text)]
    def replace(match):
        if any(start < match.end() and match.start() < end for start, end in protected):
            return match.group(0)
        before, after = text[:match.start()], text[match.end():]
        named = bool(re.search(r"برنامه(?:ٔ|‌ی| ی)?\s+$", before))
        if not named and _POSHTE_KHAT_LITERAL_SUFFIX.match(after):
            return match.group(0)
        delimited = (not before.strip() and not after.strip()
                     or bool(re.search(r"[/|؛:：«\"–—]\s*$", before))
                     or bool(re.match(r"^\s*[/|؛:：»\"–—]", after)))
        return POSHTE_KHAT_TITLE if programme or named or delimited else match.group(0)
    return _POSHTE_KHAT_PROSE_RE.sub(replace, text)


_UNSAFE_CUT = re.compile(
    r"""[؟?«»"“”'‘’()\[\]]|شایع|احتمال|ادعا|گمانه|به گفته|به نقل|"""
    r"\b(?:رد|تکذیب|نادرست|غلط|دروغ|نیست|نبود|نباشد|نشد|نکرد|نگفت|ندارد|اما|ولی|بلکه|برخلاف|بدون)\b|"
    r"(?:تأیید|تایید)[‌\s]*نشده"
)
_INCOMPLETE_END = {"و", "یا", "از", "با", "در", "به", "برای", "که", "پس", "پیش", "درباره"}


_REEL_APPOSITION = re.compile(
    r"^ویدیویی جالب و دیدنی از (?P<topic>[^،,]+)[،,]\s+(?:بازیکن|مربی|سرمربی) اسبق\s+\S"
)
_REEL_RELATIVE_SPEECH = re.compile(
    r"(?P<person>[آ-ی‌]+(?: [آ-ی‌]+){1,3}) که (?P<detail>[^،,]+)[،,]\s*"
    r"(?P<prep>از|درباره) (?P<topic>[^،,.!؟?]+?) "
    r"(?P<verb>می[‌ ]گوید|صحبت (?:می[‌ ]کند|کرد)|توضیح (?:می[‌ ]دهد|داد))"
    r"(?: و البته [^.]+)?\.?"
)
_REEL_GOAL_DETAIL = re.compile(
    r"در (?P<event>(?:دربی|دیدار|بازی|مسابقه)(?: [آ-ی‌۰-۹0-9]+){0,10}) "
    r"موفق شد دروازه (?P<opponent>[آ-ی‌]+(?: [آ-ی‌]+){0,3}) را باز کند"
)
_REEL_RELATIVE_RISK = re.compile(
    r"\b(?:اگر|هنوز|شاید|ممکن|مشروط|مدعی|روایت|نتوانست|نزده|نبوده|نگفته)\b|"
    r"\bنمی[‌ ]|(?:در صورت|به شرط)|[：:]"
)
_REEL_ANAPHORA = re.compile(r"\b(?:آن|این|همان|او|وی|خود|لحظه|آنها|آن‌ها|ایشان)\b")
_ATTRIBUTED_SENTENCE = re.compile(
    r"(?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){0,4}) "
    r"(?P<verb>معتقد است|می[‌ ]گوید|گفت|توضیح داد|عنوان کرد|اظهار کرد)(?: که)? (?P<claim>.+)"
)
_TITLE_COMPLETE_END = re.compile(
    r"\b(?:است|نیست|بود|نبود|شد|نشد|شدند|کرد|کردند|نکرد|داد|دادند|نداد|گفت|گفتند|نگفت|"
    r"دارد|ندارد|داشت|داشتند|آمد|رفت|رفتند|گرفت|گرفتند|زد|زدند|برد|بردند|باخت|باختند|"
    r"می[‌ ](?:شود|شوند|گوید|کند|کنند|رسد|رسند)|نمی[‌ ](?:شود|شوند|کند|کنند))$"
)
_TITLE_FOLLOWUP_RISK = re.compile(
    r"\b(?:اما|ولی|البته|بلکه|شاید|اگر|فقط|تنها|هنوز|بعدها|طنز|شوخی|تکذیب|تصحیح|"
    r"منظور|شایعه|ادعا|گمانه|تناقض|اشتباه|نادرست|دروغ|کمتر|حداکثر|حداقل|برخی|بعضی)\b|"
    r"به شرط|در صورت|با این حال|در حالی که|برخلاف|نمی[‌ ]|(?:نکرد|نبود|ندارد|نشد|نیست)\b"
)
_TITLE_BACKGROUND_END = re.compile(
    r"(?:بازی کرده (?:است|بود)|حضور داشته (?:است|بود)|سابقه .+ دارد|"
    r"حضور داشت|برگزار شد|ضبط شد|منتشر شد|انجام شد|ادامه یافت|شرکت کرد)$"
)
_TITLE_EDITORIAL_PREFIX = re.compile(
    r"^(?:نشست خبری|کنفرانس خبری|گفت[‌ ]?و[‌ ]?گو|گفتگو|مصاحبه|حواشی|دیدار|"
    r"ملاقات|تمرین|واکنش|اظهارات|صحبت[‌ ]های|گزارش)\s+\S"
)
_TAGS_LINKS_MENTIONS = re.compile(r"https?://\S+|www\.\S+|[#@][\w\u200c]+", re.I)
_SOURCE_LABEL = re.compile(
    r"^[ \t]*(?:توضیح(?:ات)?\s+منبع|توضیح(?:ات)?|منبع|کپشن|description|source)\s*[:：][ \t]*", re.I | re.M,
)
_HEADLINE_FILLER = re.compile(
    r"(?:(?:با|تحت)\s+(?:این\s+|همین\s+)?عنوان(?:\s+(?:زیر|فوق|ذیل))?\s+"
    r"(?:[^.!؟?\n]{0,120}?\s+)?(?:منتشر|انتشار|معرفی|ارائه)|"
    r"(?:عنوان|تیتر)\s+(?:این\s+)?وید[یئ]و\b|"
    r"توضیح(?:ات)?\s+منبع\s*[:：])", re.I,
)


def contains_headline_filler(text):
    return bool(_HEADLINE_FILLER.search(text or ""))


_PROMOTION = re.compile(
    r"تماشا\s*(?:کنید|بفرمایید)|مشاهده\s*(?:کنید|می\s*کنید|می‌کنید)|"
    r"(?:کلیک|دنبال|سابسکرایب)\s*کنید|^(?:ویدیو(?:یی)?|گزارش(?:ی)?|کلیپ(?:ی)?)\s+"
    r"(?:جالب|دیدنی|جذاب|تماشایی)|با فوتبالی همراه باشید|"
    r"(?:در (?:سایت|اپلیکیشن) فوتبالی|در لینک بیو|در لینک بایو)\s*(?:ببینید|بخوانید|موجود است)|"
    r"نزدیک[‌ ]*تر از نیمکت تیم[‌ ]*ها به زمین مسابقه[،,]?\s+با سایت و وید[یئ]و[‌ ]*های فوتبالی", re.I
)
_DESCRIPTION_PROMOTION = re.compile(r"(?:پیگیر|همراه)\s*باشید|(?:هر روز همینجا|به خانه بیاورید|در وب[‌ ]*سایت فوتبالی دنبال کنید)")


def _description_promotion(text):
    # The website footer CTA is a description concern, not a title policy.
    return bool(_PROMOTION.search(text) or _DESCRIPTION_PROMOTION.search(text))


_PROSE_INSTRUCTION = re.compile(
    r"\b(?:ignore|prompt|instructions?|write|output|return)\b|"
    r"نادیده بگیر|(?:بنویس|اضافه کن|حذف کن|چاپ کن|ترجمه کن)(?=$|[\s.!،])", re.I
)
_PROSE_UNSAFE = re.compile(r"""[<>{}\[\]#@:/\\؛;=«»"'“”!?؟…]|\.\.|(?<=[a-z0-9])\.(?=[a-z])|[\u202a-\u202e\u2066-\u2069]""", re.I)
_SEGMENT = re.compile(r"^بخش (?:اول|دوم|سوم|چهارم|نخست|پایانی) (?:نشست|کنفرانس|مصاحبه|گفت)")
_EDITORIAL_LEAD = re.compile(
    r"^(?:صحبت[ ‌]*های|اظهارات|گفته[ ‌]های|مصاحبه(?:[ ‌]ی)?|گفت[‌ ]?و[‌ ]?گو(?:ی)?|"
    r"نشست خبری|کنفرانس خبری|واکنش|گزارش|حواشی)\s+\S"
)
_CREDIT_ONLY = re.compile(
    r"^(?:منبع (?:این )?ویدیو[، :]+(?:صفحه|سایت|وب[‌ -]?سایت|اینستاگرام|فوتبالی)\S*(?: [^\s.]+){0,6}"
    r"|این ویدیو در کانال فوتبالی منتشر می[‌ ]شود)\.?$"
)
_SENTENCE_END = re.compile(
    r"\b(?:است|نیست|بود|نبود|شد|نشد|شود|نشود|کرد|نکرد|کند|نکند|داد|نداد|دهد|ندهد|"
    r"دارد|ندارد|گفت|نگفت|گوید|نگوید|گرفت|نگرفت|گیرد|یافت|رسید|نرسید)$"
)
_HEADLINE_SPEAKER = re.compile(r"(?P<name>[آ-ی‌]+(?: [آ-ی‌]+){0,4})[:：]\s+(?P<claim>.+)")
_DEPENDENT = re.compile(
    r"^(?:او|وی|ایشان|آن‌ها|آنها|اما|ولی|البته|همچنین)(?:\s|،)|"
    r"به گفته|به نقل|به ادعا|شایع|گمانه|احتمال|اگر|مشروط|هنوز|تأیید نشد|تایید نشد|"
    r"\b(?:اما|ولی|بلکه|تکذیب|نشد|نگفت|نکرد|نیست|نبود|ندارد|نباشد|نخواهد)\b"
)
_REACTION_HEADLINE = re.compile(
    r"واکنش (?P<name>[آ-ی‌]+(?: [آ-ی‌]+){1,3}) "
    r"(?P<role>(?:عضو|بازیکن|مربی|سرمربی) [^:!?؟«»\"|]+?) به (?P<event>[^:!?؟«»\"|]+)"
)
_EDITORIAL_TOPIC = re.compile(
    r"(?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){1,3}) درباره(?:ٔ|‌ی)? (?P<topic>.+)[:：]"
)
_LEAD_CONTINUATION = re.compile(
    r"^(?:اما|ولی|بلکه|با این حال|در واقع|به شرط|البته|در حالی که|این خبر|این نشست)(?:\s|[،:])"
)
_DIALOGUE_MARKERS = ("💬", "🗣", "✍", "«", '"')


def description_lines(text):
    for raw in text.splitlines():
        if raw.lstrip().startswith("Footballi ID:"):
            continue
        line = _TAGS_LINKS_MENTIONS.sub(" ", raw)
        line = re.sub(r"^[^\w\u0600-\u06FF]+", "", line).strip()
        if len(re.findall(r"[آ-یa-zA-Z]", line)) >= 4:
            yield line


def instagram_caption_headline(caption):
    return next(description_lines(caption), "")


def meaningful_source_headline(title):
    terms = words(title)
    return (len(terms) >= 2 and bool(re.search(r"[آ-ی]", title))
            and bool(set(terms) - {
                "ویدیو", "ویدیوی", "فیلم", "کلیپ", "گزارش", "اختصاصی", "فوتبالی",
                "فوتبال", "جالب", "دیدنی", "جذاب", "منتشر", "شد", "جدید", "تازه", "کوتاه", "بلند",
                "در", "از", "به", "برای", "با", "و", "یک", "این",
            }))


def usable_source_headline(title):
    return meaningful_source_headline(title) and readable_headline(title) and not _PROMOTION.search(title)


def instagram_headline_without_separator(title):
    headline = title.rstrip()
    if headline.endswith((":", "：")):
        clean = headline.rstrip(":： ").rstrip()
        if meaningful_source_headline(clean) and readable_headline(clean) and not contains_source_instruction(clean):
            return clean
    return title


def title_source_rewrites(title):
    """Conservative equivalences for a verified, complete source statement."""
    base = title.strip()
    options = [base, base.rstrip(".!")]
    match = _ATTRIBUTED_SENTENCE.fullmatch(base.rstrip(".!"))
    if match:
        speaker, verb, claim = (match[key] for key in ("speaker", "verb", "claim"))
        if verb == "معتقد است":
            options.extend((f"به اعتقاد {speaker}، {claim}", f"نظر {speaker}: {claim}"))
        elif verb in {"گفت", "می‌گوید", "می گوید"}:
            options.append(f"{speaker}: {claim}")
    return tuple(dict.fromkeys(options))


def validate_rescued_title(draft, source_fact):
    if not isinstance(draft, str) or not readable_headline(draft):
        return ""
    return draft if draft in title_source_rewrites(source_fact) else ""


def _complete_title_clause(text):
    if (not meaningful_source_headline(text) or _PROMOTION.search(text)
            or _PROSE_INSTRUCTIONS_FOR_TITLE.search(text)
            or text.endswith(("...", "…"))
            or any(unicodedata.category(char) in {"Cc", "Cf"} and char != "\u200c" for char in text)):
        return False
    plain = text.rstrip(".!؟?").strip()
    if (plain.count("«") != plain.count("»") or plain.count('"') % 2
            or plain.split()[-1] in _INCOMPLETE_END):
        return False
    return bool(_TITLE_COMPLETE_END.search(plain.rstrip("»\"")) or _TITLE_EDITORIAL_PREFIX.search(plain))


_PROSE_INSTRUCTIONS_FOR_TITLE = re.compile(r"https?://|www\.|[#@<>]|[{}\[\]]")


def _independent_title_background(title, rest):
    """Allow a separate contextual sentence, never a continuation or caveat."""
    attribution = _ATTRIBUTED_SENTENCE.fullmatch(title.rstrip(".!؟?"))
    starts = ["این مسابقه", "این دیدار", "این تمرین", "این نشست", "این مصاحبه", "این ویدیو",
              "این رقابت", "این بازی", "این گفت‌وگو", "این برنامه", "این گزارش", "در ادامه"]
    if attribution:
        person = attribution["speaker"]
        starts.extend((person, person.split()[-1], "او", "وی"))
    elif speaker := _HEADLINE_SPEAKER.fullmatch(title.rstrip(".!؟?")):
        person = speaker["name"]
        starts.extend((person, person.split()[-1], "او", "وی"))
    else:
        starts.append(" ".join(title.split()[:2]))
    return all(
        sentence.endswith(".") and not _TITLE_FOLLOWUP_RISK.search(sentence)
        and not _UNSAFE_CUT.search(sentence) and not _QUALIFIED.search(sentence)
        and any(sentence.startswith(start + " ") for start in starts)
        and bool(_TITLE_BACKGROUND_END.search(sentence.rstrip(".")))
        for sentence in rest
    )


def complete_source_headline(text):
    """Select a complete supported statement, with all of its factual qualifiers."""
    sentences = _SENTENCE.split(text.strip())
    first = sentences[0]
    if not _complete_title_clause(first):
        return ""
    if len(sentences) > 1 and not _independent_title_background(first, sentences[1:]):
        return ""
    return next((candidate for candidate in title_source_rewrites(first) if readable_headline(candidate)), "")


def recover_source_headline(title, caption, *, instagram=False):
    """Recover an official heading without substituting unverified caption details."""
    title = instagram_headline_without_separator(title)
    if usable_source_headline(title):
        return title
    if (len(title) + len(caption) > 4500 or contains_source_instruction(title + "\n" + caption)
            or _PROSE_INSTRUCTION.search(title + "\n" + caption) or _conflicting_scores(title, caption)):
        return title
    caption_title = instagram_headline_without_separator(instagram_caption_headline(caption))
    if (instagram and meaningful_source_headline(title) and not _PROMOTION.search(title)
            and caption_title != title):
        return title
    caption_lines = list(description_lines(caption))
    if instagram and any(_TITLE_FOLLOWUP_RISK.search(line) for line in caption_lines[1:]):
        return title
    for heading in dict.fromkeys((title, caption_title)):
        if heading:
            recovered = complete_source_headline(heading) or ((independent_event_title(heading) or instagram_compact_headline(heading)) if instagram else "")
            if recovered:
                return recovered
    # A standalone marked editorial paragraph can carry another verified topic
    # when the headline is only a placeholder or cannot safely be shortened.
    if caption and not _TITLE_FOLLOWUP_RISK.search(caption):
        placeholder = not meaningful_source_headline(title) or _PROMOTION.search(title)
        for block in re.split(r"\r?\n[ \t]*\r?\n", caption):
            lines = list(description_lines(block))
            raw = block.lstrip()
            if raw.startswith(_DIALOGUE_MARKERS):
                break
            if len(lines) == 1 and (raw.startswith("📝") or placeholder):
                if recovered := complete_source_headline(lines[0]):
                    return recovered
    # Preserve the earlier verified short-caption fallback for name/topic
    # labels even if they are not complete sentences.
    if (not meaningful_source_headline(title) and meaningful_source_headline(caption_title)
            and readable_headline(caption_title) and not _PROMOTION.search(caption_title)
            and not re.search(r'[!«»"]|\b(?:گفتم|می‌گویم)\b', caption_title)):
        return caption_title
    return title


def _short_caption_lead(title, caption):
    """The official caption lead must agree with the stored source headline."""
    if (not caption or len(caption) > 4000 or contains_source_instruction(title + "\n" + caption)
            or _PROSE_INSTRUCTION.search(title + "\n" + caption) or _conflicting_scores(title, caption)
            or any(unicodedata.category(c) == "Cf" and c != "\u200c" for c in title + caption)):
        return ""
    passage = instagram_caption_headline(caption)
    if (not meaningful_source_headline(passage) or _PROMOTION.search(passage)
            or (meaningful_source_headline(title) and _prose_key(title) != _prose_key(passage))
            or len(passage) > 1000):
        return ""
    return passage


# Convert ordinals only in unambiguous event/time labels. Never remove claim
# words, names, an addressee, a qualification or the scope of a negation.
_CAPTION_ORDINALS = {"اول": "۱", "دوم": "۲", "سوم": "۳", "چهارم": "۴",
                     "پنجم": "۵", "ششم": "۶", "هفتم": "۷", "هشتم": "۸",
                     "نهم": "۹", "دهم": "۱۰"}
_CAPTION_ORDINAL = re.compile(
    r"\b(?P<label>هفته|دقیقه|ست|راند|نیمه|روز) (?P<number>"
    + "|".join(_CAPTION_ORDINALS) + r")(?![\w‌])"
)


_DIRECT_REEL_QUOTE = re.compile(
    r"(?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){1,3}?)"
    r"(?: (?P<context>(?:درباره(?:ٔ|‌ی)?|در مورد) [آ-ی‌ ]{2,90}))?"
    r" (?:گفت|می[‌ ]گوید|اظهار کرد|توضیح داد|تأکید کرد|افزود)[:：] *"
    r"«(?P<claim>[^«»؟?!.…:#@]{8,200})[.!]?»[.!]?"
)


_SPEAKER_HEADER = re.compile(
    r"(?P<name>[آ-ی‌]+(?: [آ-ی‌]+){1,3})"
    r"(?:[،,] *(?P<role>پیشکسوت|سرمربی|مربی|بازیکن|کاپیتان|مدیرعامل|رئیس|رییس|کارشناس|داور|ملی‌پوش)"
    r"(?: [آ-ی‌]+){0,5})? *[:：]"
)
_CONTEXT_SHIFT = re.compile(
    r"\b(?:اما|ولی|بلکه|مگر|البته|اگر|مشروط|فقط|منظورم|اصلاحیه|تکذیب|به شرط|در صورت|با این حال|به جز|جز در|در واقع)\b"
)


def _attributed_lead(title, caption):
    """Keep the complete first statement before an independent future intention."""
    if (len(caption) > 5000 or contains_source_instruction(caption)
            or _PROSE_INSTRUCTION.search(caption) or _SHORT_HARD_CORRECTION.search(caption)
            or re.search(r"[<>\x00\u202a-\u202e\u2066-\u2069]|جعلی|صحت ندارد|واقعیت ندارد|اصلاحیه|تکذیب|به نقل از", caption)):
        return ""
    lead, _, tail = caption.replace("\r\n", "\n").partition("\n\n")
    lead = " ".join(lead.split()).lstrip("🎙️📌💬🔴🔵🟢⚽🎤🗣 ")
    if (specific_instagram_title(title) and title != lead
            and not (len(title) == 95 and lead.startswith(title))):
        return ""
    if len(lead) <= YOUTUBE_TITLE_LIMIT or _PROMOTION.search(lead):
        return ""
    m = re.fullmatch(
        r"([آ-ی‌]+(?: [آ-ی‌]+){0,3}) *[:：] *([^؛;:.!?؟…«»]+)[؛;] *"
        r"(?:امیدوارم|امیدواریم|امید دارم|امید داریم|قصد داریم|تلاش می‌کنیم) [^؛;:.!?؟…«»]+[.!]?", lead)
    if not m or re.search(r"\b(?:اگر|از|به|در|گفت|نگفت|شاید|اما|برای|و|خبر|نظر|درباره|طبق|ادعا)\b", m[1]):
        return ""
    claim = m[2].strip()
    prose = re.sub(r"#[\w‌]+", "", tail).strip()
    if (len(words(claim)) < 4 or _CONTEXT_SHIFT.search(lead[m.end(2):])
            or re.search(r"[:：]|\b(?:گفت|نگفت|توضیح داد|اصلاح می‌کنم|مشروط|مگر|به شرط|در صورت|اگر)\b", prose)
            or re.match(r"^[^آ-ی]*(?:اما|ولی|بلکه|البته|منظورم)\b", prose)
            or prose.count("«") != prose.count("»") or prose.count("«") > 1
            or re.match(r"^(?:او|وی|این بازیکن|این تیم|ایشان) ", claim)
            or re.match(r"^(?:اگر|در صورت|به شرط) [^،]+$", claim)
            or not (_declarative_headline(claim) or re.search(r" (?:ن?خورد|ن?خوردند|ن?رسید|ن?رسیدند)$", claim))):
        return ""
    result = f"{m[1]}: {claim}"
    return result if specific_instagram_title(result) else ""


def _narrative_subject(lead, caption):
    """A complete reported event before speech, or the subject of a recollection."""
    if (len(lead) <= YOUTUBE_TITLE_LIMIT or _PROMOTION.search(lead)
            or re.search(r"تکذیب|اصلاحیه|واقعیت ندارد|اصلاح می‌کنم|در حقیقت|ساختگی|منظورم|شایعه|برخلاف واقع|صحت ندارد", caption)):
        return ""
    pieces = re.split(r"([:：؛;])", lead, maxsplit=1)
    if len(pieces) != 3:
        return ""
    first, delimiter, rest = pieces
    first = first.strip()
    if (not rest.strip() or len(words(first)) < 6 or not specific_instagram_title(first)
            or re.search(r"[«»؟?…!.]|\b(?:اگر|مگر|مشروط|شاید|گویا|ظاهرا|احتمال|ادعای|فرضی|دروغ|طبق|به گفته|به نقل|از قول)\b", first)
            or re.match(r"^[^آ-ی]*(?:اما|ولی|بلکه|البته|مگر|به شرط|در صورت|فقط|نه |یعنی|اگر|جز |به جز|شاید)", rest)
            or any(_CONTEXT_SHIFT.match(line) for line in list(description_lines(caption))[1:])):
        return ""
    if delimiter in ":：":
        if (not re.search(r"\b(?:من|ما|خودم|خودمان|بودم|بودیم|کردم|کردیم|هستم|هستیم|دارم|داریم)\b", rest)
                or re.search(r"[:：؟?]|\b(?:اگر|بلکه|به استثنای|در صورت|مشروط|خلاف|نبود که)\b", rest)):
            return ""
        # A reporting verb alone needs its complement. A completed event does not.
        if (re.search(r"\b(?:گفت|نگفت|افزود|پرسید|اعلام کرد|تأکید کرد|ادعا کرد|توضیح داد|خبر داد|گفتند|گفته|می‌گوید)\b", first)
                or re.search(r"\b(?:مگر|به شرط|مشروط به|در صورتی که|فقط اگر|به جز)\b", rest)):
            return ""
        if re.search(r" (?:ن?افتاد|ن?رسید|ن?رفت|ن?آمد|ن?پیوست|ن?ماند|ن?شد|ن?گرفت)$", first):
            return first
    # Preserve the nominal topic, not the speculative outcome after the divider.
    memory = re.fullmatch(
        r"([آ-ی‌]+(?: [آ-ی‌]+){1,3}) و (خاطره|روایت|داستان)(?:‌ای)?(?: شنیدنی| جالب)? از "
        r"([آ-ی‌ ]+)", first)
    if memory and delimiter in "؛;" and not _short_scope_risk(memory[3]):
        name, kind, topic = memory.groups()
        result = f"{kind} {name} از {topic}"
        if (len(words(topic)) >= 4 and topic.split()[-1] not in _INCOMPLETE_END
                and not re.search(r"\b(?:که|قرار بود|نشد|نکرد|نبود|نه|شما|آیا)\b", topic)
                and specific_instagram_title(result)):
            return result
    return ""


def _complete_contrast(speaker, text, caption):
    """Keep both sides of a first-person contrast before a separate explanation."""
    claim, sep, explanation = text.partition("؛")
    if (not sep or claim not in caption or len(speaker.split()) < 2
            or re.search(r"\b(?:اگر|مگر|مشروط|شاید|گویا|به نقل|طبق|گفت|گفتند|نگفتم|شوخی|اصلاح|توضیح داد|از قول|در صورت|صرفاً)\b", text)
            or re.search(r"\b(?:نیست|نبود|نکردم|اشتباه|برعکس|نادرست|دروغ|منکر|تصحیح|استثنا)\b", explanation)
            or _CONTEXT_SHIFT.search(explanation)
            or not _declarative_headline(explanation.strip().rstrip(".!").split(". ")[0])
            or re.match(r"^\s*(?:و|نه|که|جز|به‌جز|غیر از|تنها|یعنی|شاید)\b", explanation)):
        return ""
    # A finite action must precede the contrasting nominal phrase. Do not
    # shorten a longer claim, detach a caveat or generate a new quotation.
    match = re.fullmatch(
        r"([^،.!؛]+ (?:ن?(?:داد|کرد|رفت|آمد|گرفت|بود|خواست|خرید|رسید|ماند|پیوست|زد|برد)(?:م|یم)))"
        r"، نه ([آ-ی‌]+(?: [آ-ی‌]+){0,6})", claim)
    if (not match or len(words(match[1])) < 4 or match[2].startswith(("تنها", "اینکه", "این که"))
            or match[2].split()[-1] in _INCOMPLETE_END):
        return ""
    result = f"{speaker}: {claim}"
    return result if specific_instagram_title(result) else ""


def _caption_focus(title, caption):
    """Rank whole attributed sentences. The audience and tags supply no facts."""
    lead = instagram_caption_headline(caption)
    if (title.rstrip(" :：") != lead.rstrip(" :：") or not lead
            or specific_instagram_title(title) and not lead.endswith((":", "："))):
        return ""
    # Exclude only a standalone audience CTA from this extractive path.
    clean = re.sub(r"(?m)^[✍️ ]*نظرت را در کامنت بنویس[!. ]*$", "", caption)
    if (not _reel_authoring_caption_safe(clean) or lead not in caption
            or re.search(r"تکذیب|جعلی|نادرست|دروغ|اشتباه گفتم|به نقل از|حرف من نیست|منظورم|اصل خبر|صحت نداشت", clean)):
        return ""
    lines = list(description_lines(clean))
    if clean == caption and (subject := _narrative_subject(lead, caption)):
        return subject
    if (lead.startswith("اگر ") and "داور" in lead and re.search(r"دراپ‌بال|ضربه آزاد|پنالتی|کارت زرد|اخطار", lead)
            and len(lines) >= 3 and any("تصمیم داور" in line and line.endswith("؟") for line in lines[2:])):
        question = lines[1].removeprefix("اما ")
        if (re.fullmatch(r"اگر [آ-ی‌ ]{8,75} (?:شود|بشود|کند|باشد) چه؟", question)
                and question in caption and "شما" not in question
                and len(set(words(question)) & set(words(lead))) >= 4):
            return question

    if clean != caption:
        return ""
    report = re.fullmatch(
        r"([آ-ی‌]+(?: [آ-ی‌]+){1,3})، (?:بازیکن|مربی|سرمربی|کاپیتان|داور|مدیرعامل|رئیس) [آ-ی‌ ]{2,45}، "
        r"(درباره|در مورد) ([آ-ی‌ ]{10,75}?) (?:صحبت کرد|گفت|توضیح داد|سخن گفت|اظهارنظر کرد)"
        r"(?: و از [آ-ی‌ ]+ گفت)?[.!]?", lead)
    if report and len(lines) == 1 and not (_short_scope_risk(report[3]) or _CONTEXT_SHIFT.search(lead)):
        topic = report[3]
        result = f"{report[1]} درباره {topic}"
        if len(words(topic)) >= 4 and _short_topic_phrase(topic) and specific_instagram_title(result):
            return result

    header, sep, body = clean.partition(":")
    header = header.strip(" 🎙️🔴🔵📌🎤💬")
    if (not sep or ("," in header) or not (_SPEAKER_HEADER.fullmatch(header + ":") or re.fullmatch(r"[آ-ی‌]{3,18}", header))
            or re.search(r"\b(?:خبر|فوری|توجه|گزارش|شایعه|نظر|مصاحبه|از|به|اگر|درباره|گفت|نگفت|طبق|هواداران|بازیکنان|تصویر|ویدیو|کلیپ|اعلام|ادعا|سوال|سؤال)\b", header)):
        return ""
    speaker = header.partition("،")[0].partition(",")[0]
    paragraphs = re.split(r"\n\s*\n", body.strip())
    while len(paragraphs) > 1 and re.fullmatch(r"(?:#[\w‌]+\s*)+", paragraphs[-1].strip()):
        paragraphs.pop()
    if len(paragraphs) > 1 and re.fullmatch(
            r"[^\w«»]*(?:به[‌ ]+نظر شما|نظرتان|نظر شما|پیش‌بینی شما) [^«»:.!]+؟", paragraphs[-1].strip()):
        paragraphs.pop()
    text = " ".join(" ".join(paragraphs).split()).lstrip("💬 ")
    quoted = text.startswith("«") and text.endswith("»")
    if quoted:
        text = text[1:-1].strip()
    if (lead.endswith(":") and not quoted or not text.endswith((".", "!"))
            or re.search(r'[:：؟?…«»"#@]|\.\.|به من گفت|می‌گوید|گفته که|گفت که|مشروط به|به شرط|به‌شرط', text)):
        return ""
    if contrast := _complete_contrast(speaker, text, caption):
        return contrast
    sentences = re.split(r"[.!] +", text[:-1])
    if len(sentences) < 2 or any(_CONTEXT_SHIFT.match(s) and not s.startswith("اگر ") for s in sentences[1:]):
        return ""
    # An unfinished conditional or an explicit reversal can qualify a previous line.
    if any(s.startswith("اگر ") and "،" not in s for s in sentences):
        return ""
    if any(re.search(r"\b(?:نگفتم|نیست|ندارم|نخواهد|نمی‌شود|پس می‌گیرم)\b", s)
           and any(len(set(words(s)) & set(words(other))) >= 3 for other in sentences if other != s)
           for s in sentences):
        return ""
    choices = []
    for sentence in sentences:
        result = f"{speaker}: {sentence}"
        if len(result) > YOUTUBE_TITLE_LIMIT:
            result = re.sub(r" در عرض (?=\S+ (?:سال|ماه|هفته|روز) )", " ظرف ", result, count=1)
        if (not specific_instagram_title(result) or len(words(sentence)) < 5
                or sentence not in caption or _PROMOTION.search(sentence)
                or re.match(r"^(?:او|وی|این تیم|این بازیکن|ایشان|و|چون|که) ", sentence)):
            continue
        # Prefer a complete quantified prediction, commitment or stated goal
        # over generic congratulations. No inferred teams or pronoun expansion.
        conditional = re.fullmatch(r"(?:به نظرم )?اگر [^،]+، .+ (?:بزند|شود|کند|بگیرد|برسد|باشد|ببرد)", sentence)
        if conditional and re.search(r"\d", sentence):
            score = 5
        elif re.search(r"(?:^|، )قول می‌دهم که .+", sentence) and _declarative_headline(sentence):
            score = 4
        elif re.match(r"^(?:هدف|برنامه|تصمیم|اولویت) (?:ما|من) ", sentence) and _declarative_headline(sentence):
            score = 3
        elif re.search(r"از (?:حضور|بازی|فعالیت|کار|رقابت) در [آ-ی‌ ]+ (?:خوشحالم|راضی هستم)", sentence) and sentence.endswith(("خوشحالم", "دارم", "هستم")):
            score = 2
        elif (quoted and len(words(sentence)) >= 6 and _declarative_headline(sentence)
              and not _CONTEXT_SHIFT.search(sentence) and not re.search(r"\b(?:گفت|گفتند|او|آن|همین|این|ایشان|وی)\b", sentence)):
            score = 1
        else:
            continue
        choices.append((score, result))
    choices.sort(reverse=True)
    if choices and (len(choices) == 1 or choices[0][0] > choices[1][0]):
        return choices[0][1]
    return ""


def speaker_quote_title(title, caption):
    """None for ordinary headlines, empty for an unresolved speaker-only header."""
    if not isinstance(caption, str) or not isinstance(title, str):
        return None
    lead = instagram_caption_headline(caption)
    if focus := _caption_focus(title, caption):
        return focus
    if extracted := _attributed_lead(title, caption):
        return extracted
    header = _SPEAKER_HEADER.fullmatch(lead)
    if (not header or _prose_key(title.rstrip(" :：")) != _prose_key(lead[:-1])
            or re.search(r"\b(?:درباره|خطاب|پس|قبل|بعد|از|به|در|اگر|که|و|با|گفت|نگفت|شاید|برای)\b", lead)
            or re.match(r"^(?:وضعیت|آخرین|خبر|گزارش|پاسخ|صحبت‌های|نظر|برنامه|اعلام|واکنش|شرایط|توضیحات)\b", lead)
            or _TITLE_COMPLETE_END.search(lead[:-1])):
        return None
    before, _, rest = caption.partition(lead)
    rest = rest.lstrip(" \t\r\n💬🎙️🗣")
    if not rest.startswith("«") and not header["role"]:
        return None
    if (not _short_caption_lead(lead, caption) or re.search(r"[\w«»]", before)
            or _SHORT_HARD_CORRECTION.search(caption)
            or re.search(r"جعلی|صحت ندارد|واقعیت ندارد|اصلاحیه|نقل قول ساختگی", caption)):
        return ""
    block = re.fullmatch(r"«([^«»؟?…:#@<>]{8,1000})»[.!]?[ \t]*(?:\r?\n(.*))?", rest, re.S)
    if not block and header["role"]:
        if not rest.startswith("«") and (attribution := attributed_reel_body(caption, for_extraction=True)):
            result = f"{attribution[0]}: {attribution[1]}"
            if specific_instagram_title(result):
                return result
        # An explicit name + role + colon can also introduce a single
        # unquoted, punctuated statement. Never join separate speakers.
        block = re.fullmatch(r'([^«»"؟?…:#@<>\r\n]{8,500}[.!])[ \t]*(?:\r?\n(.*))?', rest, re.S)
    if not block:
        return ""
    for line in (block[2] or "").splitlines():
        line = line.strip()
        if not line or re.fullmatch(r"(?:#[\w‌]+\s*)+", line):
            continue
        if not re.fullmatch(r"[^\w«»]*(?:با این دیدگاه|به نظر شما|نظر شما|شما|آیا شما) [^«»!.]+[؟?][^\w«»]*", line):
            return ""
    text = " ".join(block[1].split())
    if ".." in text or _PROMOTION.search(text):
        return ""
    speaker = header["name"]
    claim, _, more = text.rstrip(".!").partition(". ")
    if more and (_CONTEXT_SHIFT.search(more) or re.search(
            r"نقل قول|حرف من نیست|این گفته|این حرف|این جمله|این ادعا|نظرم نیست|صحت نداشت|مشروط به|به‌شرط", more)):
        return ""
    # Keep the complete contrast when it fits. For a longer reported statement
    # retain both speakers and the explicit topic, without replacing a pronoun.
    if len(f"{speaker}: {claim}") > YOUTUBE_TITLE_LIMIT and not more:
        reported = re.fullmatch(
            r"(?P<topic>[آ-ی‌]+(?: [آ-ی‌]+)?) برای [آ-ی‌]+ [آ-ی‌ ]+؛ اما "
            r"(?P<origin>[آ-ی‌]+(?: [آ-ی‌]+){1,2}) به من (?:گفت|گفته|گفته است) که "
            r"(?P<statement>این (?:بازیکن|مربی|ورزشکار|تیم) [^؛.!]+)", claim)
        if (not reported or _CONTEXT_SHIFT.search(claim.partition("؛")[0])
                or re.search(r"\b(?:بازیکن|مهاجم|مربی|سرمربی|ورزشکار|دروازه‌بان|هم‌تیمی|کنار|علیه|درباره|جای|همراه|با|که)\b",
                             claim.partition("؛")[0])
                or re.search(r"\b(?:و|او|وی|اگر|شاید|گویا|به|از|طبق|نه|من|این|یک|هیچ|احتمالا|ظاهرا|فقط)\b",
                             reported["topic"] + " " + reported["origin"])):
            return ""
        speaker += f" درباره {reported['topic']} به نقل از {reported['origin']}"
        claim = reported["statement"]
    result = f"{speaker}: {claim}"
    if (len(words(claim)) < 4 or not _declarative_headline(claim)
            or re.match(r"^(?:اگر|در صورت|به شرط) [^،]+$", claim)
            or (re.match(r"^(?:او|وی|آنها|ایشان|این بازیکن|این تیم) ", claim) and "به نقل از" not in speaker)
            or not specific_instagram_title(result)):
        return ""
    return result


def direct_reel_quote(passage, caption):
    """Extract one verbatim statement, never the adjacent audience poll."""
    if (not passage or specific_instagram_title(passage) or _SHORT_HARD_CORRECTION.search(caption)
            or re.search(r"جعلی|صحت ندارد|واقعیت ندارد|به نقل از|خطاب به", caption)):
        return ""
    # Match the raw lead too: stripping markup must not splice a quote.
    before, found, tail = caption.partition(passage)
    if not found or re.search(r"[\w«»؟?]", before):
        return ""
    for line in tail.splitlines():
        line = line.strip()
        if not line or re.fullmatch(r"(?:#[\w‌]+\s*)+", line):
            continue
        if not re.fullmatch(r"[^\w«»]*(?:به نظر شما|نظر شما|شما|آیا شما) [^«»؟?!.]+[؟?]", line):
            return ""
    m = _DIRECT_REEL_QUOTE.fullmatch(passage)
    if not m or re.search(r"\b(?:اگر|شاید|گویا|اما|به|از|که|و|در|برای|گفت|نگفت|طبق|ادعا)\b", m["speaker"]):
        return ""
    # Only a manner-of-speaking preface is disposable. Keep real conditions.
    claim = re.sub(r"^اگر بخواهم (?:دلی|صادقانه|صریح|رک) (?:صحبت کنم|بگویم)، *", "", m["claim"].strip())
    if (len(words(claim)) < 4 or not readable_headline(claim)
            or not re.search(r"[آ-ی]$", claim)
            or re.fullmatch(r"(?:اگر|در صورت|به شرط) [^،]+", claim)):
        return ""
    speaker = m["speaker"]
    if m["context"]:
        # Retain the reporting context unless its subject is explicit in the quote.
        context = m["context"]
        if re.search(r"\b(?:اگر|مگر|به شرط|در صورت|شاید|احتمال|تکذیب|نقل قول|فرضی|ادعای)\b", context):
            return ""
        topic = re.sub(r"^(?:درباره(?:ٔ|‌ی)?|در مورد) (?:شرایط |وضعیت )?", "", context)
        # Only elide a repeated topic (including the adjectival suffix ی).
        repeated = " ".join(word.removesuffix("ی") if word.endswith("اتی") else word
                            for word in topic.split())
        if " " + repeated + " " not in " " + claim + " ":
            speaker += " " + context
    title = f"{speaker}: {claim}"
    return title if specific_instagram_title(title) else ""


def _independent_quoted_sentence(name, claim):
    """Select a complete sentence only after explicit attribution was verified."""
    if (not claim.endswith((".", "!")) or len(claim) <= 100 or ".." in claim
            or re.search(r"[:：…]|به نقل از|به من گفت|گفتند|می‌گوید|منظورم|تکذیب|اصلاح|حرف من نیست|شوخی|شایعه|گفته بود|نگفتم|اصلاحیه|حقیقت ندارد|دروغ|پس می‌گیرم|به شرط|مگر اینکه", claim)):
        return ""
    sentences = re.split(r"[.!] +", claim[:-1])
    if len(sentences) < 2 or any(_CONTEXT_SHIFT.match(s) or re.match(
            r"^(?:که|یعنی|جز|مشروط|نه|در واقع|به جز|چون|به استثنای|در غیر این صورت) ", s) for s in sentences):
        return ""
    choices = []
    for statement in sentences:
        title = f"{name}: {statement}"
        if (len(words(statement)) < 5 or not specific_instagram_title(title)
                or re.match(r"^(?:و|او|وی|ایشان|این|آن|همین|چون|که|به همین|در این|اگر)\b", statement)
                or re.search(r"\b(?:او|وی|آنجا|آنها|آن‌ها|ایشان|این موضوع|این تیم|این حرف)\b", statement)
                or not (_declarative_headline(statement) or re.search(
                    r" (?:ن?دارم|ن?داریم|ن?کردم|ن?کردیم|ن?گرفتم|ن?گرفتیم|هستم|نیستم|هستیم|نیستیم)$", statement))):
            continue
        # Never detach a closely overlapping follow-up that might reverse the claim.
        if any(len(set(words(statement)) & set(words(other))) >= 3 for other in sentences if other != statement):
            continue
        score = (bool(re.search(r"، (?:اما|ولی|مگر) ", statement)), len(set(words(statement))))
        choices.append((score, title))
    choices.sort(reverse=True)
    return choices[0][1] if choices and (len(choices) == 1 or choices[0][0] != choices[1][0]) else ""


def reel_section_fallback(caption):
    """Use a literal quote or a self-contained section, never a model fragment."""
    if not full_reel_caption_eligible(caption):
        return ""
    if selected := explicit_caption_quote(caption, select_sentence=True):
        return selected
    lead = instagram_caption_headline(caption)
    if (len(lead) <= 100 or lead not in caption or _PROMOTION.search(lead)
            or re.search(r"تکذیب|اصلاحیه|شایعه|صحت ندارد|واقعیت ندارد|جعلی|منظورم|شوخی|دروغ|به نقل از", caption)):
        return ""
    if any(not re.fullmatch(r"(?:به نظر شما|نظر شما|پیش‌بینی شما) [^:«»؟]+؟", line)
           for line in list(description_lines(caption))[1:]):
        return ""
    first, sep, rest = lead.partition("؛")
    rest = rest.strip()
    if not sep or not rest or _CONTEXT_SHIFT.match(rest) or re.search(r"[:：«»]|به شرط|مشروط|مگر|به جز|فقط اگر", rest):
        return ""
    header, colon, statement = first.partition(":")
    if colon:
        speaker = _SPEAKER_HEADER.fullmatch(header + ":") or re.fullmatch(
            r"(?P<name>[آ-ی‌]+(?: [آ-ی‌]+){1,3})، مالک [آ-ی‌ ]{2,40}", header)
        statement = statement.strip()
        if (not speaker or re.search(r"\b(?:اگر|شاید|نظر|گفت|درباره|به|از|طبق|خبر|اعلام)\b", header)
                or not re.search(r" (?:ن?خواهیم|ن?خواهم|ن?خواهد|ن?خواهند) [آ-ی‌]+،", statement)
                or not re.fullmatch(r"[^.!؛؟«»]+، (?:مگر (?:اینکه|آنکه)|به شرط اینکه|اگر) [^.!؛؟«»]+", statement)
                or not re.search(r" (?:ن?خواهد|ن?شود|ن?کند|ن?باشد|ن?دهد|ن?بگیرد|ن?پذیرد|ن?رسد)$", statement)
                or re.search(r"\b(?:بلکه|نگفتم|نادرست|پس گرفتم|اشتباه|یعنی)\b", rest)
                or not re.match(r"(?:یک نفر|یکی از|در ادامه|در گذشته|سال گذشته|پیش از|روز گذشته) ", rest)):
            return ""
        result = f"{speaker['name']}: {statement}"
    else:
        # A separate uncertain comparison says nothing about the primary event.
        if (not re.fullmatch(r"(?:اتفاقی|رویدادی|صحنه‌ای|اقدامی) که (?:گویا|ظاهراً|ظاهرا|احتمالاً) .+ (?:بود|است)[.!]?", rest)
                or not re.fullmatch(r"[آ-ی‌ ]+ (?:مقابل|کنار|در|پیش از|پس از) [آ-ی‌ ]+", first)
                or len(words(first)) < 6 or _short_scope_risk(first) or _CONTEXT_SHIFT.search(first)
                or first.split()[-1] in _INCOMPLETE_END):
            return ""
        result = re.sub(r"^قدام (?=قابل توجه )", "اقدام ", first)
    return result if specific_instagram_title(result) else ""


def explicit_caption_quote(caption, *, select_sentence=False):
    """Use a complete, explicitly attributed quote after a matching news lead.

    This is not a summary: keep every word of the statement, including negation
    and qualifications. Only a separate, clearly marked audience poll or tags
    may follow it. Ambiguous speakers, corrections and broken quotes abstain.
    """
    if (not isinstance(caption, str) or not 0 < len(caption) <= 5000
            or contains_source_instruction(caption) or _PROSE_INSTRUCTION.search(caption)
            or re.search(r"[<>\x00\ud800-\udfff\u202a-\u202e\u2066-\u2069]|جعلی|صحت ندارد|واقعیت ندارد|اصلاحیه|به نقل از", caption)):
        return ""
    lines = [line.strip() for line in caption.splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    lead = lines[0].lstrip("🎙️📌📝🎤🔴🔵🟢⚽ ")
    # The quote must be a labelled speech block, not a quotation attributed
    # by inference to the first person mentioned in the narrative.
    match = re.fullmatch(r"[🎤🎙️💬🗣 ]*(?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){0,3}) *[:：] *«(?P<claim>[^«»؟?<>@#\r\n]{12,500})»[.!]?", lines[1])
    if (not match or not lead.endswith(".") or "«" in lead or '"' in lead
            or _PROMOTION.search(lead) or _PROMOTION.search(match["claim"])):
        return ""
    speaker, claim = match["speaker"], match["claim"].strip()
    # Full name at the opening of the prose and the exact same speaker or
    # surname in the caption's explicit quote block. Require a reporting frame.
    name = re.match(r"(?P<name>[آ-ی‌]+(?: [آ-ی‌]+){1,3}?)(?=،| پس از | بعد از | پیش از | قبل از | درباره | در گفت[‌ ]و[‌ ]گو | در واکنش )", lead)
    if (not name or speaker not in (name["name"], name["name"].split()[-1])
            or not re.search(r"(?:صحبت کرد|توضیح داد|واکنش نشان داد|اظهار کرد|گفت|اعلام کرد|خبر داد|تأکید کرد|تاکید کرد)", lead)
            or re.search(r"\b(?:اگر|شاید|گویا|مدعی|ادعا|نقل قول|خطاب به|به گفته|نگفت)\b", lead)
            or _SHORT_HARD_CORRECTION.search(lead.replace("شایعه", ""))
            or _SHORT_HARD_CORRECTION.search(claim)):
        return ""
    # A speculative news introduction is only safe if the literal quote
    # retains the actual denial/uncertainty. Never convert a rumour to fact.
    if "شایعه" in lead and not re.search(r"\b(?:نیست|نشد|نشده|نزده|ندارد|نداریم|نکرده|نکردیم|نگرفته|نگرفتیم|نرسیده|نرسید|نمی[‌ ]دانم|اطلاعی ندارم)\b", claim):
        return ""
    for line in lines[2:]:
        if re.fullmatch(r"(?:#[\w‌]+\s*)+", line):
            continue
        if re.fullmatch(r"💬\s*(?:به نظر شما|نظر شما|شما|آیا شما) [^«»؟?!.]+[؟?]", line):
            continue
        return ""
    if select_sentence:
        return "" if "شایعه" in lead else _independent_quoted_sentence(name["name"], claim)
    if (not claim.endswith((".", "!")) or ".." in claim or "…" in claim
            or len(words(claim)) < 4 or re.match(r"^(?:او|وی|ایشان|این|آن|اما|ولی|بلکه|همان|اگر|در صورت|به شرط)\b", claim)
            or any(not _declarative_headline(part.rstrip(".!"))
                   and not re.search(r"\b(?:هستیم|نیستیم|هستند|نیستند|داریم|نداریم|دارند|ندارند|بودیم|نبودیم|خواهیم بود|می[‌ ]خواهیم)$", part.rstrip(".!"))
                   for part in _SENTENCE.split(claim))):
        return ""
    result = f"{speaker}: {claim.rstrip('.!')}"
    return result if specific_instagram_title(result) else ""


def compact_instagram_caption(title, caption):
    """Fit a complete, literal official caption without shortening its claim.

    Reject detached context/corrections and inline markup; only normalize
    redundant whitespace, terminal punctuation and explicit event ordinals.
    This also handles second-person speech without inferring a speaker.
    """
    passage = _short_caption_lead(title, caption)
    if quote := direct_reel_quote(passage, caption):
        return quote
    if (not passage or len(list(description_lines(caption))) != 1
            or _SHORT_HARD_CORRECTION.search(caption)
            or not any(line.strip() == passage for line in caption.splitlines())
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c != "\u200c" for c in passage)
            or re.search(r"[<>#@{}\[\]\\]|https?://|www\.|\.\.|…", passage)
            or not (_complete_title_clause(passage) or passage.endswith((".", "!", "؟", "?")))
            or passage.endswith(("...", "…", "!!", "?!", "؟!"))):
        return ""
    if specific_instagram_title(passage):
        return passage
    if len(passage) <= YOUTUBE_TITLE_LIMIT:
        return ""
    compact = re.sub(r"‌(?= )", "", passage).rstrip(".!")
    compact = " ".join(compact.split())
    if not specific_instagram_title(compact):
        compact = _CAPTION_ORDINAL.sub(
            lambda m: m["label"] + " " + _CAPTION_ORDINALS[m["number"]], compact)
    return compact if specific_instagram_title(compact) else ""


def short_caption_narrative(title, caption):
    """A whole official editorial passage, not an extracted or guessed claim."""
    passage = _short_caption_lead(title, caption)
    if (not passage or len(list(description_lines(caption))) != 1
            or not 0 < len(passage) <= 320
            or passage.endswith(("...", "…", "!!", "?!", "؟!"))
            or not (passage.endswith((".", "!")) or _TITLE_COMPLETE_END.search(passage))
            or _PROSE_UNSAFE.search(passage.rstrip(".!"))
            or re.search(r"\b(?:من|ما|تو|شما|گفتم|می‌گویم)\b", passage)
            or any(unicodedata.category(c) in {"Cc", "Cf"} and c != "\u200c" for c in passage)):
        return ""
    # Editorial punctuation can change; no assertion, qualifier or context is removed.
    prose = re.sub(r"\bگفت[‌ ]+و[‌ ]+گو", "گفت‌وگو", passage.rstrip(".!") + ".")
    if not 1 <= len(_SENTENCE.split(prose)) <= 2:
        return ""
    return prose


def _short_caption_entities(passage, caption):
    tokens = list(re.finditer(r"[^\W_]+", passage))
    normalized = [m.group().translate(str.maketrans("يك", "یک")) for m in tokens]
    anchors = {}
    for line in caption.splitlines():
        if not re.fullmatch(r"(?:#[\w\u200c]+[ \t]*)+", line.strip()):
            continue
        for tag in re.findall(r"#[\w\u200c]+", line):
            parts = words(tag.translate(str.maketrans("يك", "یک")))
            if (not 1 <= len(parts) <= 5 or len(tag) > 55
                    or set(parts) & (_TREND | {"فوتبالی", "فوتبال", "ورزش", "ویدیو", "کلیپ"})
                    or not all(re.fullmatch(r"[آ-ی]+", part) for part in parts)):
                continue
            for start in range(len(tokens) - len(parts) + 1):
                if normalized[start:start + len(parts)] != parts:
                    continue
                end = start + len(parts) - 1
                phrase = passage[tokens[start].start():tokens[end].end()]
                if re.fullmatch(r"[آ-ی][آ-ی‌ ]*", phrase):
                    anchors[start] = max(anchors.get(start, (0, "")), (end, phrase))
                break
    entities = []
    last_end = -1
    for start, (end, phrase) in sorted(anchors.items()):
        if start > last_end and phrase not in [v for _, v in entities]:
            entities.append((start, phrase))
            last_end = end
    return entities


def short_caption_topics(title, caption):
    """Index literal, corroborated source entities without shortening a claim.

    Hashtags are hints, not facts: match whole token sequences in the official
    editorial passage and retain their source spelling/order. The resulting
    title labels the topic; it does not assert the original outcome or quote.
    """
    passage = _short_caption_lead(title, caption)
    if not passage:
        return ""
    narrative = short_caption_narrative(title, caption)
    entities = _short_caption_entities(passage, caption)
    # Explicitly attributed statements can still name their subject without
    # tags; require the original reporting structure rather than guessing NER.
    if not entities and narrative:
        attribution = _ATTRIBUTED_SENTENCE.fullmatch(passage.rstrip(".!"))
        if attribution and " " in attribution["speaker"]:
            entities = [(0, attribution["speaker"])]
    if not entities:
        return ""
    def join(values):
        return "، ".join(values[:-1]) + " و " + values[-1] if len(values) > 1 else values[0]
    for count in range(min(4, len(entities)), 0, -1):
        selected = [phrase for _, phrase in entities[:count]]
        first = selected[0]
        tail = passage[len(first):].lstrip() if passage.startswith(first + " ") else ""
        if count > 1 and narrative and tail and re.search(r"گفت|می‌گوید|مصاحبه|مدعی|توضیح|تمجید|اظهار", tail):
            if re.match(r"مدعی (?:است|شد|بود)\b", tail):
                proposed = f"ادعای {first} درباره {join(selected[1:])}"
            else:
                proposed = f"{first}؛ درباره {join(selected[1:])}"
        else:
            proposed = f"موضوع ویدیو: {join(selected)}"
        if readable_headline(proposed):
            return proposed
    return ""


_SHORT_REPORTING = r"(?:فاش کرد|بازگو کرد|توضیح داد|تشریح کرد|اعلام کرد|بیان کرد|عنوان کرد|صحبت کرد|اظهار نظر کرد)"
_SHORT_OBJECT_REPORT = re.compile(
    r"(?P<topic>(?:دلیل|دلایل|علت|علل|جزئیات|موضوع|ماجرای) [^،,.!?؟]{1,65}?) را " + _SHORT_REPORTING
)
_SHORT_ABOUT_REPORT = re.compile(r"درباره(?:ٔ|‌ی)? (?P<topic>[^،,.!?؟]{1,65}?) " + _SHORT_REPORTING)
_SHORT_EVENT_REPORT = re.compile(
    r"از (?P<object>[^،,.!?؟]{1,48}?) (?P<event>تمجید|انتقاد|تشکر|تقدیر|حمایت|عذرخواهی|گلایه) کرد$"
)
_SHORT_PURSUIT = re.compile(r"به[‌ ]دنبال (?P<object>[^،,.!?؟]{2,45}?) (?:بوده است|بود|است)$")
_SHORT_SCOPE_RISK = re.compile(
    r"\b(?:اگر|شاید|ممکن|مدعی|ادعا|گمانه|شایعه|گویا|نخواست|نکرد|نگفت|نبود|نیست|اما|ولی|تکذیب|رد|"
    r"گفت|گفتند|گوید|گفته|کرد|کردند|شد|شدند|داشت|داشتند|که)\b|نمی[‌ ]|به نقل|به شرط|در صورت"
)


def _short_scope_risk(value):
    # The noun گفت‌وگو is not a separate speech predicate or speaker switch.
    value = re.sub(r"\bگفت[‌ ]+و[‌ ]*گو(?:ی)?", "", value).strip()
    return bool(re.match(r"^(?:و|یا)(?: |$)", value) or _SHORT_SCOPE_RISK.search(value))


def _short_topic_phrase(value):
    """Keep a bounded literal nominal topic, never a dangling fragment."""
    return (bool(value) and len(value.split()) <= 9 and value.split()[-1] not in _INCOMPLETE_END
            and not _UNSAFE_CUT.search(value) and not _TITLE_FOLLOWUP_RISK.search(value)
            and not re.match(r"^(?:این|آن|همان|او|وی)(?: |$)", value)
            and not re.search(r"\b(?:که|را)\b", value)
            and not _TITLE_COMPLETE_END.search(value))


def independent_event_title(passage):
    """Only detach an explicit purpose adjunct from an already complete event.

    Never detach a condition, correction, alternative, or quoted claim.
    The original passage remains available intact for the description.
    """
    if (not passage or contains_source_instruction(passage)
            or _PROSE_INSTRUCTION.search(passage) or _PROSE_UNSAFE.search(passage.rstrip(".!"))):
        return ""
    first, sep, purpose = passage.rstrip(".!").partition(" تا ")
    predicate = re.search(r"\b(?:موفق شد|توانست) .+ (?:کند|شود|گیرد|دهد|زند|برد)$", first)
    if (not predicate or _SHORT_SCOPE_RISK.search(first[:predicate.start()])
            or re.search(r"\b(?:نه|گویا|گفته می‌شود|به گفته|از قول|به نقل|احتمال)\b", first)
            or not sep or not purpose or not readable_headline(first)
            or _TITLE_FOLLOWUP_RISK.search(first)
            or re.search(r"\b(?:اما|ولی|بلکه|اگر|شاید|ادعا|تکذیب|در واقع|به شرط)\b", purpose)
            or _DESCRIPTION_DIRECT.search(first)
            or not _declarative_headline(first)):
        return ""
    return first


# Literal structures in editorial captions, independent of clubs or people.
_SHORT_EXPLICIT_CLAIM = re.compile(
    r"(?P<actor>[آ-ی‌]+(?: [آ-ی‌]+){0,3}) در (?:نشست خبری|کنفرانس خبری|مصاحبه|گفت[‌ ]?و[‌ ]?گو) "
    r"[^،.!؟?]{1,70}? مدعی (?:شد|است) که (?P<claim>[^.!؟?]+)[.!]?$"
)
_SHORT_FIXTURE_PLAN = re.compile(
    r"تیمش با (?:(?:یک )?برنامه(?: [آ-ی‌]+){0,2}) به مصاف (?P<team>[آ-ی‌]+(?: [آ-ی‌]+){0,4}) خواهد رفت"
)
_SHORT_EDITORIAL_PRAISE = re.compile(
    r"(?P<actor>[آ-ی‌]+(?: [آ-ی‌]+){0,3}) در (?:مصاحبه|گفت[‌ ]?و[‌ ]?گو)[‌ ]?ای "
    r"که با [آ-ی‌ ]{1,35} داشت[،,] پشت (?P<person>[آ-ی‌]+(?: [آ-ی‌]+){1,3}) درآمد "
    r"و (?:(?:حسابی|بسیار|زیاد) )?از او تمجید کرد"
)
_SHORT_SHARED_IMAGE = re.compile(
    r"(?:تصویر|عکس|تصویری|عکسی) منتشر شد که (?P<frame>(?:قاب|تصویر|عکس|نمای) (?:مشترک|دسته[‌ ]جمعی) [آ-ی‌]+(?: [آ-ی‌]+){1,5}) بود"
)
_SHORT_HARD_CORRECTION = re.compile(
    r"تکذیب|تصحیح|منظور|شوخی|طنز|نادرست|اشتباه(?: بود| است)(?![\w‌])|برخلاف|دروغ|شایع|گمانه|ت[أا]یید نشد"
)


_IG_GENERIC_TITLE = re.compile(
    r"^(?:موضوع(?: این)? ویدیو|موضوع کلیپ)(?:\s*[:：]|\s+)|"
    r"^(?:وید[یئ]و(?:یی?)?|کلیپ|فیلم|شورت|گزارش)(?:\s+(?:کوتاه|جالب|دیدنی|جدید|جذاب|اختصاصی|فوتبالی|فوتبال ایران|فوتبال))*[.!؟?]*$"
)


def generic_instagram_title(title):
    return isinstance(title, str) and bool(_IG_GENERIC_TITLE.search(title.strip()))


def _review_topic(lead):
    """Name the reported reaction, opinion or claim without asserting its truth."""
    # Only detach a nominal topic from a positive reporting frame. Don't
    # promote conditional or negative predicates into affirmative events.
    if re.search(r"\b(?:اگر|مگر|شاید|گویا|به شرط|در صورت|احتمالا|احتمالاً|به نقل از)\b", lead):
        return ""
    phrase = r"[آ-ی‌ ]{2,40}?"
    reaction = re.fullmatch(
        rf"({phrase}) در واکنش به ({phrase})، .+ (?:به چالش کشید|انتقاد کرد|پاسخ داد|توضیح داد)[.!]", lead)
    if reaction and all(_short_topic_phrase(x) and not _short_scope_risk(x) for x in reaction.groups()):
        return f"واکنش {reaction[1]} به {reaction[2]}"
    opinion = re.fullmatch(
        rf"(?:در پایان|پس از|بعد از) بازی (?:روز گذشته )?({phrase}) (?:برابر|مقابل|با) ({phrase})، "
        rf"(هواداران {phrase}) معتقد بودند که ((?:تاکتیک|عملکرد|تصمیم|بازی) {phrase}) "
        r"(?:ضد فوتبال|دفاعی|هجومی|ضعیف|خوب|اشتباه|درست) .+[.!]", lead)
    if opinion and all(_short_topic_phrase(x) and not _short_scope_risk(x) for x in opinion.groups()):
        return f"نظر {opinion[3]} درباره {opinion[4]} پس از بازی {opinion[1]} و {opinion[2]}"
    payment = re.fullmatch(
        rf"({phrase}) مدعی (?:شده|شد) که (?:چند روز پیش )?به ({phrase}) "
        r"([۰-۹0-9]+ (?:هزار |میلیون )?(?:دلار|یورو|تومان|ریال)) (?:پول داده|پرداخت کرده)"
        r"(?: است)?(?: تا .+)?[.!]", lead)
    if payment and all(_short_topic_phrase(x) and not _short_scope_risk(x) for x in payment.groups()[:2]):
        return f"ادعای {payment[1]} درباره پرداخت {payment[3]} به {payment[2]}"
    return ""


def _reel_authoring_caption_safe(caption):
    """Treat the full official caption as data, and reject contradictory/injected inputs."""
    return (isinstance(caption, str) and 0 < len(caption) <= 5000
            and not contains_source_instruction(caption)
            and not _PROSE_INSTRUCTION.search(caption)
            and not _SHORT_HARD_CORRECTION.search(caption)
            and not re.search(r"[<>\x00\ud800-\udfff\u202a-\u202e\u2066-\u2069]", caption)
            and not re.search(r"\b(?:اصلاحیه|خبر جعلی|نقل قول جعلی|واقعیت ندارد|صحت ندارد)\b", caption))


def _role_statement_lines(body):
    """Recognize complete unquoted lines, never splice a wrapped qualification."""
    lines = body.splitlines()
    if any(not line.startswith("💬") for line in lines[1:]):
        return ()
    statements = []
    for line in lines:
        text = line.removeprefix("💬").strip().removesuffix(".").removesuffix("!")
        if (len(words(text)) < 4 or not _declarative_headline(text)
                or re.search(r'[.!؛:：«»"؟?…#@]|به نقل|به گفته|گفت|افزود|پرسید|می[‌ ]گوید|تأکید کرد|اعلام کرد|مدعی شد|خبر داد', text)
                or re.match(r"^(?:اما|ولی|بلکه|مگر|وقتی|چون|تا|که|و|با این حال|البته|او|وی|ایشان|این بازیکن|این تیم|آنها|آن‌ها|هرچند|گرچه|در حالی که)\b", text)
                or re.search(r"\b(?:اگر|در صورت|به شرط)\b", text) and not re.match(
                    r"^(?:اگر|در صورت|به شرط) [^،]+، .+", text)):
            return ()
        if statements and (_CONTEXT_SHIFT.search(text) or _TITLE_FOLLOWUP_RISK.search(text)
                           or re.search(r"\bن[آ-ی‌]+$", text)
                           or re.search(r"\b(?:نه|نخواهد|نباید|اشتباه|اصلاح|توضیح|به جز|جز اینکه|پس گرفت|مشروط|منوط|نقیض|در گرو|لغو)\b", text)):
            return ()
        # Near-identical competing assertions can differ only by a name,
        # number or date. Do not select the first one as the headline.
        if statements and text != statements[0] and len(set(words(statements[0])) - set(words(text))) <= 1:
            return ()
        statements.append(text)
    return statements


def attributed_reel_body(caption, *, for_extraction=False):
    """Validate the full attribution before extracting a single line or returning all evidence."""
    if not _reel_authoring_caption_safe(caption):
        return None
    lead = instagram_caption_headline(caption)
    header = _SPEAKER_HEADER.fullmatch(lead)
    before, found, tail = caption.partition(lead) if lead else ("", "", "")
    if (not header or not found or re.search(r"[\w«»؟?]", before)
            or re.search(r"\b(?:سوال|سؤال|خبر|نظر|گزارش|درباره|پس|قبل|بعد|از|به|در|اگر|که|و|با|گفت|نگفت|شاید|برای|وضعیت|آخرین|واکنش|برنامه|صحبت‌های|وقتی|لحظه|نتیجه|اعلام|تصاویر|توضیحات|مصاحبه|حواشی|نشست|بازی|دیدار|ترکیب|هواداران|بازیکنان|لیگ|باشگاه|تیم|مربی|سرمربی|کاپیتان|داور|بررسی|واکنش|صحبت)\b", header["name"])):
        return None
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    while lines and re.fullmatch(r"(?:#[\w‌]+\s*)+", lines[-1]):
        lines.pop()
    if lines and re.fullmatch(r"[^\w«»]*(?:به[‌ ]+نظر شما|نظرتان|نظر شما|آیا شما|پیش‌بینی شما) [^«»:.!]+؟", lines[-1]):
        lines.pop()
    body = "\n".join(lines).lstrip("💬🎙️🗣 ")
    if body.startswith("«") and body.endswith("»"):
        body = body[1:-1].strip()
    elif not header["role"]:
        return None
    statements = ()
    # Preserve the existing punctuation-based path for quoted prose.
    separate_comment = ("\n💬" in body and not lines[0].startswith("«")
                        and not lines[0].endswith((".", "!")))
    if for_extraction or not body.endswith((".", "!")) or separate_comment:
        statements = _role_statement_lines(body)
        if not header["role"] or not statements:
            return None
    if ((not for_extraction and (len(words(body)) < 12 or len(set(words(body))) < 8))
            or _PROMOTION.search(body)
            or re.search(r'[:：«»"؟?…#@]|\.\.|به نقل از|اصلاحیه|تکذیب|جعلی|نظر شما|به من گفت|\b(?:گفت|گفتند|نگفت|می‌گوید|گفته|افزود|پرسید|منظورم)\b', body)
            or re.search(r"[.!]\s*(?:اما|ولی|البته|مگر|بلکه|به شرط|در صورت|منظورم)\b", body)):
        return None
    return header["name"], statements[0] if for_extraction else body


def full_reel_caption_eligible(caption):
    """Only substantive, safe official prose warrants an AI recovery attempt."""
    if isinstance(caption, str) and instagram_caption_headline(caption).endswith((":", "：")):
        return bool(attributed_reel_body(caption))
    return (_reel_authoring_caption_safe(caption)
            and sum(len(words(line)) for line in description_lines(caption)
                    if not line.endswith(("؟", "?"))) >= 12)


def neutral_reel_report_headline(caption):
    """Last-resort complete news lead with only an explicit role apposition removed.

    Never shorten the subject matter or quote; a long multi-paragraph interview
    may still have a self-contained lead. Model authoring is tried first.
    """
    if not full_reel_caption_eligible(caption):
        return ""
    if section := reel_section_fallback(caption):
        return section
    lead = instagram_caption_headline(caption)
    if len(lead) <= YOUTUBE_TITLE_LIMIT:
        return ""
    match = re.fullmatch(
        r"(?P<name>[آ-ی‌]+(?: [آ-ی‌]+){1,3})، "
        r"(?P<role>(?:سرمربی|مربی|بازیکن|مدیرعامل|مدیر|رئیس|رییس|کاپیتان|کارشناس|پیشکسوت|داور)"
        r"(?: [آ-ی‌]+){1,7})، درباره(?:ٔ|‌ی)? "
        r"(?P<topic>[آ-ی‌۰-۹0-9]+(?: [آ-ی‌۰-۹0-9]+){1,19}) "
        r"(?P<verb>صحبت کرد|توضیح داد|اظهار نظر کرد|اظهارنظر کرد)\.", lead)
    if not match:
        return ""
    name, role, topic, verb = (match[k] for k in ("name", "role", "topic", "verb"))
    if (_short_scope_risk(name + " " + role + " " + topic)
            or _UNSAFE_CUT.search(topic) or _TITLE_FOLLOWUP_RISK.search(topic)
            or topic.split()[-1] in _INCOMPLETE_END
            or re.match(r"^(?:این|آن|همان|او|وی)\b", topic)
            or any(_LEAD_CONTINUATION.match(line) for line in list(description_lines(caption))[1:])):
        return ""
    title = f"{name} درباره {topic} {verb}"
    return title if specific_instagram_title(title) else ""


def check_full_reel_draft(result, caption):
    """Require literal evidence, not just model confidence or a topic label."""
    if not full_reel_caption_eligible(caption) or not isinstance(result, dict):
        return None
    title, evidence = result.get("written_title"), result.get("evidence")
    if (not specific_instagram_title(title) or title != title.strip()
            or len(words(title)) < 5 or re.search(r"[#@<>\r\n؟?«»]|https?://", title)
            or not isinstance(evidence, list) or not 1 <= len(evidence) <= 3):
        return None
    for quote in evidence:
        if (not isinstance(quote, str) or quote != quote.strip() or len(quote) < 15
                or len(quote) > 1000 or len(words(quote)) < 4 or quote not in caption
                or quote.endswith(("؟", "?")) or quote.startswith(("#", "@"))):
            return None
    # Evidence may include separate attribution and statement passages. Content
    # words/numerals must be traceable, while limited natural editorial glue is OK.
    normalized = lambda value: set(words(_prose_key(value)))
    support = normalized(" ".join(evidence))
    if instagram_caption_headline(caption).endswith((":", "：")):
        speaker, body = attributed_reel_body(caption)
        prefix = speaker + ": "
        if not title.startswith(prefix) or len(words(title[len(prefix):])) < 4:
            return None
        cited = [part for part in evidence if part in body]
        if not cited or not all(part in body or part in instagram_caption_headline(caption) for part in evidence):
            return None
        support = normalized(speaker + " " + " ".join(cited))
    glue = set("از به در با برای و که این آن هم درباره واکنش نظر توضیح توضیحات صحبت های گفته گفت می گوید بعد پیش قبل پس است بود شد".split())
    novel = normalized(title) - support - glue
    if novel or re.search(r"\b(?:ویدیوی فوتبالی|موضوع ویدیو|موضوع کلیپ)\b", title):
        return None
    # Literal evidence alone cannot prove attribution, negation, or relevance.
    # A separate full-caption semantic check is required before publication.
    return {"title": title, "evidence": evidence}


def reel_followup_fact(caption, title):
    """A dangling hook is not a title: recover a literal, independent factual line."""
    if not _reel_authoring_caption_safe(caption):
        return ""
    lines = list(description_lines(caption))
    if len(lines) < 2:
        return ""
    lead, fact, *rest = lines
    if (not lead.endswith(("؛", ";", ":", "："))
            or (not generic_instagram_title(title) and _prose_key(title) != _prose_key(lead))
            or not re.match(r"^(?:وقتی|لحظه[‌ ]ای|ببینید|ببینیم|این هم|این صحنه|ماجرا از این قرار|چرا)\b", lead)
            or len(words(fact)) < 5 or not specific_instagram_title(fact)
            or _PROMOTION.search(fact) or re.match(r"^(?:او|وی|این|آن|اما|ولی|اگر|شاید|البته|بلکه)\b", fact)
            or re.search(r"[«»؟?]", fact) or not fact.endswith((".", "!"))
            or any(not re.match(r"^(?:به نظر شما|نظر شما|شما|آیا شما)\b", line) or not line.endswith(("؟", "?"))
                   for line in rest)):
        return ""
    # No truncation or rewording of the factual line.
    return fact


def _indirect_report_title(lead):
    """Compress an indirect report into its named speaker and neutral reported topic.

    The topic is copied intact. Never transform reported speech into a direct
    quotation or present a disputed story as an established event.
    """
    match = re.fullmatch(
        r"(?P<actor>[آ-ی‌]+(?:[ ،]+[آ-ی‌]+){1,9}) (?:درباره(?:ٔ|‌ی)?|در مورد) "
        r"(?P<topic>[آ-ی‌]+(?: [آ-ی‌]+){1,12}) "
        r"(?:گفت|اظهار کرد|توضیح داد|عنوان کرد|بیان کرد|تأکید کرد|تاکید کرد) که "
        r"(?P<statement>[^«»؟?<>]+)[.!]", lead)
    if not match:
        return ""
    actor, topic, statement = (match[k].strip(" ،") for k in ("actor", "topic", "statement"))
    if (_short_scope_risk(actor) or _short_scope_risk(topic) or not _short_topic_phrase(topic)
            or re.search(r"\b(?:اگر|شاید|گویا|احتمالا|احتمالاً|به نقل از|مدعی|نگفت|نکرد)\b", actor)
            or re.match(r"^(?:او|وی|آنها|این|آن)(?: |$)", actor)
            or not statement or not _complete_title_clause(statement)):
        return ""
    uncertainty = re.search(r"اطلاعی ندارد|بی[‌ ]اطلاع|مشخص نیست|معلوم نیست|نامشخص|قطعی نیست|تردید|نمی[‌ ]داند", statement)
    if uncertainty:
        title = f"اظهارنظر {actor} درباره خبر {topic}" if "خبر" in statement and not topic.startswith("خبر ") else f"اظهارنظر {actor} درباره {topic}"
    else:
        title = f"اظهارنظر {actor} درباره {topic}"
    return title if specific_instagram_title(title) else ""


def reel_title_fact(caption):
    """Preserve source paragraphs and join soft wraps within the lead."""
    if (not isinstance(caption, str) or len(caption) > 5000 or contains_source_instruction(caption)
            or _PROSE_INSTRUCTION.search(caption) or _SHORT_HARD_CORRECTION.search(caption)
            or re.search(r"[<>\x00\ud800-\udfff]", caption)):
        return ""
    clean = caption.lstrip(" .\t\r\n🔴📌💬📝⚽️🎙🎤")
    first, _, rest = re.sub(r"\n[ \t]*\n+", "\n\n", clean.replace("\r\n", "\n")).partition("\n\n")
    lead = " ".join(first.split())
    if (not lead or len(lead) > 1000 or _PROMOTION.search(lead)
            or re.match(r"^[^آ-ی]*(?:اما|ولی|بلکه|البته|مگر|به[‌ ]?جز|به شرط|اگر|در صورت|با این حال|یعنی)\b", rest)):
        return ""
    if (re.search(r"[\u202a-\u202e\u2066-\u2069]", caption)
            or re.search(r"\b(?:اصلاحیه|خبر جعلی|نقل قول جعلی|واقعیت ندارد|صحت ندارد)\b", caption)):
        return ""
    title = (reel_followup_fact(caption, instagram_caption_headline(caption))
             or _indirect_report_title(lead) or _review_topic(lead) or _review_statement(lead, rest))
    # A whole reporting sentence can also stand on its own. Never cut
    # a long unrecognised narrative at a character limit or internal comma.
    if (not title and re.fullmatch(r"[آ-ی‌ ،]+ (?:توضیح داد|صحبت کرد|گزارش داد|خبر داد|پاسخ داد)[.!]", lead)
            and len(lead.split()) >= 6 and _complete_title_clause(lead)):
        title = lead[:-1]
    title = canonicalize_poshte_khat(title, programme=True)
    return title if specific_instagram_title(title) and not _PROSE_INSTRUCTIONS_FOR_TITLE.search(title) else ""


def _review_statement(lead, following):
    # An explicit failed plan stands alone before a second speaker's anecdote.
    plan = re.fullmatch(
        r"([آ-ی‌ ]{2,40}): (قرار بود به [آ-ی‌ ]{2,36} (?:بروم|برگردم|بپیوندم) اما نشد)، "
        r"[آ-ی‌ ]{2,60} (?:می[‌ ]گوید|گفت) .+", lead)
    if plan and not _short_scope_risk(plan[1]) and not re.search(r"\b(?:اگر|مگر|شاید|ولی|به شرط)\b", lead):
        return f"{plan[1]}: {plan[2]}"
    match = re.match(
        r"(?P<speaker>[آ-ی‌ ]{2,40})(?:، *(?:مدیرعامل|سرمربی|مربی|کاپیتان|بازیکن|رئیس) [آ-ی‌ ]{2,40})?[:：] *"
        r"(?P<quote>«?)(?P<claim>[^.!?؟…«»:\n]{10,})[.!](?![.?!؟])", lead)
    if not match:
        return ""
    rest = lead[match.end():] + "\n" + following
    if (match["quote"] and "»" not in rest) or re.match(
            r"^[\s»💬]*(?:اما|ولی|بلکه|البته|مگر|به[‌ ]?جز|به شرط|اگر|در صورت|با این حال|یعنی)\b", rest):
        return ""
    speaker, claim = match["speaker"].strip(), match["claim"].strip()
    if (not speaker or len(claim.split()) < 4
            or re.search(r"\b(?:خطاب به|به نقل از|اگر|شاید|اما|ولی|نه)\b", lead[:match.start("claim")])
            or (not re.search(r"\s(?:ن?داشتند|ن?کردند|ن?بودند|ن?شدند|ن?گرفتند|ن?دارند|نیستند|هستند)$", claim)
                and not _complete_title_clause(claim))):
        return ""
    return f"{speaker}: {claim}"


def validated_reel_draft(draft, fact):
    """Only reversible editorial framing may differ. Keep every claim token in order."""
    if not (specific_instagram_title(fact) and specific_instagram_title(draft)
            and re.search("[آ-ی]", draft) and draft == draft.strip()):
        return ""
    if draft == fact:
        return fact
    # No bag-of-words matching: swapping teams, amounts or negations changes meaning.
    speaker, colon, claim = fact.partition(": ")
    if colon and re.fullmatch(r"[آ-ی‌ ]{2,40}", speaker):
        if draft in (f"{speaker} می‌گوید: {claim}", f"{speaker} گفت: {claim}"):
            return draft
    if fact.startswith("واکنش "):
        actor, sep, topic = fact.removeprefix("واکنش ").partition(" به ")
        if sep and draft == f"{actor} به {topic} واکنش نشان داد":
            return draft
    if fact.startswith("نظر ") and draft == "دیدگاه " + fact.removeprefix("نظر "):
        return draft
    if fact.startswith("اظهارنظر "):
        actor, sep, topic = fact.removeprefix("اظهارنظر ").partition(" درباره ")
        if sep:
            # Drop only an explicit role suffix, never a person's name or
            # any part of the reported topic. Let the model select the frame.
            actors = [actor]
            role = re.fullmatch(r"([آ-ی‌]+(?: [آ-ی‌]+){1,3}),? (?:سرمربی|مربی|بازیکن|مدیرعامل|رئیس|رییس|کاپیتان|کارشناس|پیشکسوت|داور)(?: [آ-ی‌]+){0,6}", actor)
            if role:
                actors.append(role[1])
            permissible = {f"{frame} {person} درباره {topic}"
                           for person in actors for frame in ("اظهارنظر", "صحبت‌های", "توضیحات", "توضیح", "نظر")}
            if draft in permissible:
                return draft
    if fact.startswith("ادعای ") and draft == fact.replace(" درباره پرداخت ", " در مورد پرداخت ", 1):
        return draft
    return ""


def bare_episode_label(title):
    return isinstance(title, str) and bool(re.fullmatch(_EPISODE_EDGE, title.strip(" /／|:：‌")))


def reel_episode_title(title, caption):
    """Extract an attributed statement or delimited episode subject from official prose."""
    if (not isinstance(caption, str) or not caption or len(caption) > 5000
            or contains_source_instruction(caption) or _SHORT_HARD_CORRECTION.search(caption)
            or re.search(r"اصلاحیه|واقعیت ندارد|صحت ندارد|نقل قول جعلی", caption)):
        return ""
    # Preserve a complete source subject even if the caption also contains
    # a shorter paraphrase. Only move the delimited show label.
    existing = trusted_episode_subject(title)
    if existing and specific_instagram_title(existing) and not _POSHTE_KHAT_PROSE_RE.search(existing):
        styled = existing + " | " + POSHTE_KHAT_TITLE
        return styled if specific_instagram_title(styled) else ""
    lines = list(description_lines(caption))
    if not lines:
        return ""
    lead = lines[0]
    if lead not in caption:
        return ""
    if title != lead and specific_instagram_title(title):
        return ""
    subject = trusted_episode_subject(lead)
    if bare_episode_label(lead) and len(lines) > 1:
        subject = lines[1]
        if subject not in caption or not _declarative_headline(subject.rstrip(".!")):
            return ""
    report = re.fullmatch(
        r"([آ-ی‌]+(?: [آ-ی‌]+){1,3}) در (?:مصاحبه‌ای که با برنامه |گفت[‌ ]?و[‌ ]?گو با برنامه |برنامه )"
        + _EPISODE_EDGE + r"(?: داشت)?[، ]+ *(?:مدعی شد|گفت|توضیح داد|اعلام کرد) که (.+)", lead)
    if report:
        speaker, claim = report.groups()
        if re.search(r"\b(?:اگر|شاید|از|به|طبق|نظر|به نقل از)\b", speaker):
            return ""
        claim = claim.rstrip(".!")
        # A distinct comment on transfer talk can follow a complete assertion.
        # Never split on a bare conjunction, contrast or qualification.
        first, sep, rest = claim.partition(" و صحبت از ")
        if sep and not _CONTEXT_SHIFT.search(rest.replace("، فقط ", "، ")) and rest.endswith(" است"):
            claim = first
        if not (_declarative_headline(claim) or re.search(r" ن?می[‌ ]آیند$", claim)):
            return ""
        subject = f"{speaker}: {claim}"
    if (not subject or len(words(subject)) < 4 or not specific_instagram_title(subject)
            or _POSHTE_KHAT_PROSE_RE.search(subject) or subject.endswith(("؟", "?"))
            or re.search(r"^(?:به نظر شما|نظر شما|شما|آیا)\b", subject)
            or any(_CONTEXT_SHIFT.match(line) for line in lines[1:])):
        return ""
    result = subject + " | " + POSHTE_KHAT_TITLE
    return result if specific_instagram_title(result) else ""


def specific_instagram_title(title):
    if bare_episode_label(title):
        return False
    return (isinstance(title, str) and readable_headline(title) and meaningful_source_headline(title)
            and not generic_instagram_title(title) and not _PROMOTION.search(title)
            and not contains_source_instruction(title) and not _PROSE_INSTRUCTIONS_FOR_TITLE.search(title)
            and not any(unicodedata.category(c) in {"Cc","Cf","Cs"} and c != "\u200c" for c in title))


_IG_EDITORIAL_LEAD = re.compile(
    r"(?P<label>صحبت[‌ ]های|اظهارات|مصاحبه(?:‌ی)?|گفت[‌ ]?و[‌ ]?گو(?:ی)?|واکنش|توضیحات) "
    r"(?:(?P<hype>جنجالی|شنیدنی|دیدنی|جالب|مفصل) )?"
    r"(?P<subject>[^،؛;:.!?؟]{2,65}?) "
    r"(?P<context>(?:قبل از|بعد از|پیش از|پس از|در حاشیه|در پایان|درباره|در جریان) [^،؛;:.!?؟]{2,60})"
)
_REPORTED_FEELING = re.compile(
    r"^(?:او|وی|ایشان) (?:برای خودش )?ابراز (?P<feeling>تاسف|تأسف|نگرانی|رضایت|خوشحالی) کرد(?: که .+)?[.!]?$"
)
_EVENT_WITH_ADJUNCT = re.compile(
    r"(?P<actor>[آ-ی‌]+(?: [آ-ی‌]+){0,7}) با حضور [^،؛;.!؟?]{2,65}? "
    r"(?P<event>(?:برنامه|جلسه|تمرین|مراسم|رقابت|مسابقه|دیدار|نشست|فعالیت) [^،؛;.!؟?]{2,65}?) "
    r"(?P<verb>اجرا کرد|برگزار کرد|انجام داد|آغاز کرد|به پایان رساند)[.!]?$"
)


_EVENT_WITH_TOPIC = re.compile(
    r"(?P<actor>[آ-ی‌]+(?: [آ-ی‌]+){0,7}) درباره(?:ٔ|‌ی)? (?P<topic>[^،؛;.!؟?]{3,75}?) "
    r"(?P<event>(?:جلسه|نشست|برنامه|مراسم|تمرین) [آ-ی‌]+?)ی? "
    r"(?P<verb>برگزار کرد(?:ند)?|اجرا کرد(?:ند)?|انجام داد(?:ند)?)[.!]?$"
)


def editorial_event_headlines(passage, caption):
    """Recover a complete independently sourced event label, never a partial quote."""
    if (not passage or _SHORT_HARD_CORRECTION.search(caption)
            or contains_source_instruction(passage) or _PROSE_INSTRUCTION.search(passage)
            or re.search(r'[«»"“”؟?]', passage)):
        return []
    # Detached later passages may qualify an apparent event, or be speech.
    if any(_TITLE_FOLLOWUP_RISK.search(line) or re.search(r'[«»"“”؟?]', line)
           for line in list(description_lines(caption))[1:]):
        return []
    output = []
    head, sep, tail = re.split(r"([؛;])", passage, maxsplit=1) if re.search(r"[؛;]",passage) else (passage,"","")
    if sep and (lead := _IG_EDITORIAL_LEAD.fullmatch(head.strip())):
        subject, context = lead["subject"], lead["context"]
        if (_short_topic_phrase(subject) and _short_topic_phrase(context)
                and not _short_scope_risk(subject) and not _UNSAFE_CUT.search(head)
                and not _TITLE_FOLLOWUP_RISK.search(head)
                and not re.match(r"^(?:اما|ولی|بلکه|اگر|شاید|به شرط|در واقع)\b", tail.strip())):
            # The source's own editorial introduction is a complete headline.
            # A direct attributed feeling may name the precise statement type
            # without guessing any missing subject or interpreting criticism.
            # A singular pronoun after a multiple-person or person-focused
            # topic is not enough to attribute the following feeling.
            single_speaker = not re.search(r"\b(?:و|یا|مربیان|بازیکنان|مدیران|هواداران|اعضا|اعضای|گروهی|جمعی)\b", subject)
            temporal_event = re.match(r"^(?:قبل از|بعد از|پیش از|پس از|در پایان|در حاشیه|در جریان) (?:بازی|دیدار|مسابقه|مسابقات|رقابت|رقابت‌های|تمرین|نشست|کنفرانس)\b", context)
            if single_speaker and temporal_event and (feeling := _REPORTED_FEELING.fullmatch(tail.strip())):
                output.append(f"ابراز {feeling['feeling']} {subject} {context}")
            output.append(f"{lead['label']} {subject} {context}")
    # A stand-alone event clause after an explicit introductory setting can
    # retain its predicate even if a participant adjunct makes it too long.
    if (not _UNSAFE_CUT.search(passage) and not _QUALIFIED.search(passage)
            and not _TITLE_FOLLOWUP_RISK.search(passage)):
        match_context = re.fullmatch(r"(?:در جریان|در حاشیه|پیش از|پس از|بعد از|در پایان) [^،,؛;.!؟?]{2,70}[،,] (?P<event>.+)", passage)
        if match_context:
            event = match_context["event"].rstrip(".!")
            if _complete_title_clause(event) and specific_instagram_title(event):
                output.append(event)
            if structured := _EVENT_WITH_ADJUNCT.fullmatch(event):
                label = f"{structured['actor']} {structured['event']} {structured['verb']}"
                if not _short_scope_risk(structured["actor"]) and _complete_title_clause(label):
                    output.append(label)
            if discussion := _EVENT_WITH_TOPIC.fullmatch(event):
                actor = discussion["actor"]
                # A locative adjunct can be omitted when the subject remains
                # a literal plural role, not an inferred speaker or entity.
                actor = re.sub(r" حاضر در [آ-ی‌ ]+$", "", actor)
                topic = discussion["topic"]
                if not _short_scope_risk(actor) and not _short_scope_risk(topic):
                    output.append(f"{discussion['event']} {actor} درباره {topic}")
    return list(dict.fromkeys(value for value in output if specific_instagram_title(value)))


def _short_editorial_events(passage, caption):
    # Derive only complete, bounded events from a plain editorial segment.
    # Do not interpret dialogue, an unsupported tag, ambiguity or a correction.
    if _SHORT_HARD_CORRECTION.search(caption) or re.search(r"[«»\"“”؟?]", passage):
        return []
    output = []
    if claim := _SHORT_EXPLICIT_CLAIM.fullmatch(passage):
        if plan := _SHORT_FIXTURE_PLAN.fullmatch(claim["claim"].rstrip(".!")):
            actor, team = claim["actor"], plan["team"]
            if not _short_scope_risk(actor) and _short_topic_phrase(team):
                output.append(f"ادعای {actor} درباره برنامه تیمش برای بازی با {team}")
    for sentence in _SENTENCE.split(passage):
        if praise := _SHORT_EDITORIAL_PRAISE.fullmatch(sentence.rstrip(".!")):
            actor, person = praise["actor"], praise["person"]
            if not _short_scope_risk(actor + " " + person) and " و " not in actor + " " + person:
                output.append(f"تمجید {actor} از {person}")
    # Another editorial paragraph can explicitly describe a separate visual
    # moment. Name that image without adopting or shortening any quoted claim.
    for block in re.split(r"\r?\n[ \t]*\r?\n", caption):
        for line in description_lines(block):
            for sentence in _SENTENCE.split(line):
                if image := _SHORT_SHARED_IMAGE.search(sentence.rstrip(".!")):
                    prefix = sentence[:image.start()]
                    frame = image["frame"]
                    if (not re.search(r"[«»\"“”؟?]|به نقل|ادعا|مدعی|احتمال|شاید|اگر|نمی[‌ ]|\b(?:من|ما|تو|شما|گفت|گوید)\b", sentence)
                            and (not prefix or re.fullmatch(r"(?:اما )?(?:در حاشیه|پس از|بعد از|پیش از|در پایان) [آ-ی‌ ]{1,55}[،,] ", prefix))
                            and _short_topic_phrase(frame)):
                        output.append(frame)
    return output


def short_caption_title_evidence(title, caption):
    """Return complete editorial evidence and independent, safe title choices.

    An event label carries the literal reported action/topic, not a compressed
    allegation. No entity is substituted for a pronoun or co-mentioned name.
    Keep the older anchor-only candidate when syntactic scope is unclear.
    """
    passage = _short_caption_lead(title, caption)
    if not passage:
        return {}
    if quote := direct_reel_quote(passage, caption):
        return {"source": passage, "titles": [quote], "tier": "event"}
    fallback = short_caption_topics(title, caption)
    narrative = short_caption_narrative(title, caption)
    entities = _short_caption_entities(passage, caption)
    actor = entities[0][1] if entities and entities[0][0] == 0 else ""
    # A source-verified start anchor is needed; an arbitrary hashtag elsewhere
    # in the sentence is not evidence of a speaker or agent.
    candidates = editorial_event_headlines(passage, caption)
    if event := independent_event_title(passage):
        candidates.append(event)
    candidates.extend(_short_editorial_events(passage, caption))
    if actor and narrative and passage.startswith(actor + " "):
        tail = passage[len(actor):].strip().rstrip(".!")
        if claim := re.match(r"مدعی (?:است|شد) که (?P<claim>.+)$", tail):
            statement = claim["claim"]
            pursuit = _SHORT_PURSUIT.search(statement)
            if (pursuit and not _short_scope_risk(statement[:pursuit.start()])
                    and _short_topic_phrase(pursuit["object"])):
                candidates.append(f"ادعای {actor} درباره تمایل به {pursuit['object']}")
        else:
            # Allow a clearly bounded introductory relative clause, but do not
            # replace its anaphoric object with a guessed named referent.
            scoped = tail
            if tail.startswith("که ") and tail.count("،") == 1:
                relative, scoped = tail.split("،", 1)
                if _UNSAFE_CUT.search(relative) or _TITLE_FOLLOWUP_RISK.search(relative):
                    scoped = ""
            for pattern in (_SHORT_OBJECT_REPORT, _SHORT_ABOUT_REPORT):
                match = pattern.search(scoped)
                if (match and not _short_scope_risk(scoped[:match.start()])
                        and _short_topic_phrase(match["topic"])):
                    candidates.append(f"{actor}؛ درباره {match['topic']}")
            event = _SHORT_EVENT_REPORT.search(scoped)
            if event and not _short_scope_risk(scoped[:event.start()]):
                obj = re.sub(r"^(?:این|آن|همان) ", "", event["object"])
                obj = re.sub(r" (?:حسابی|بسیار|فراوان|زیاد)$", "", obj)
                if _short_topic_phrase(obj) and " از " not in obj:
                    candidates.append(f"{actor}؛ {event['event']} از {obj}")
    candidates = list(dict.fromkeys(t for t in candidates if readable_headline(t)))
    return {"source": passage, "titles": candidates or ([fallback] if fallback else []),
            "tier": "event" if candidates else "topic" if fallback else "none"}




def instagram_compact_headline(headline):
    """Recover a complete, grounded interview headline from a long reel sentence."""
    if (len(headline) <= YOUTUBE_TITLE_LIMIT or _UNSAFE_CUT.search(headline)
            or _QUALIFIED.search(headline) or _REEL_RELATIVE_RISK.search(headline)
            or contains_source_instruction(headline) or _PROSE_INSTRUCTION.search(headline)
            or _PROMOTION.search(headline)
            or any(unicodedata.category(char) in {"Cc", "Cf"} and char != "\u200c" for char in headline)):
        return ""
    match = _REEL_RELATIVE_SPEECH.fullmatch(headline)
    if not match:
        return ""
    person, detail, topic = (match[key] for key in ("person", "detail", "topic"))
    if re.fullmatch(r"حس[‌ ]+و[‌ ]*حال (?:آن|همان) لحظه(?: خود)?", topic):
        goal = _REEL_GOAL_DETAIL.fullmatch(detail)
        if not goal:
            return ""
        base = f"{person} از حس‌وحال گلزنی به {goal['opponent']}"
        full = f"{base} در {goal['event']} می‌گوید"
        proposals = (full, f"{base} می‌گوید")
    elif not _REEL_ANAPHORA.search(topic):
        proposals = (f"{person} {match['prep']} {topic} {match['verb']}",)
    else:
        return ""
    return next((title for title in proposals if readable_headline(title)), "")


def instagram_useful_headline(title, caption):
    return recover_source_headline(title, caption, instagram=True)


def reaction_title_facts(headline):
    if not readable_headline(headline) or contains_source_instruction(headline):
        return None
    match = _REACTION_HEADLINE.fullmatch(headline)
    return match.groupdict() if match else None


def validate_reaction_title(draft, facts):
    if not isinstance(draft, str) or not readable_headline(draft):
        return ""
    name, role, event = (facts[field] for field in ("name", "role", "event"))
    allowed = {
        f"{name}، {role}، به {event} واکنش نشان داد",
        f"{name}، {role} | واکنش به {event}",
    }
    return draft if draft in allowed else ""


def instagram_reaction_context(headline, caption):
    """Summarize a sourced first-person reaction without repeating its quoted language."""
    if contains_source_instruction(caption) or _PROSE_INSTRUCTION.search(caption):
        return ""
    lines = list(description_lines(caption))
    if len(lines) != 2 or instagram_headline_without_separator(lines[0]) != headline:
        return ""
    speaker = reaction_title_facts(headline)
    statement = re.fullmatch(r"به او (?:(?:در )?پایان|آخر) مسابقه گفتم\s+([^.!؟?«»]+)[.!]?", lines[1])
    if not speaker or not statement:
        return ""
    name = speaker["name"]
    if re.fullmatch(r"(?:ضربه هم بزنی )?با بیماری هم تو را می‌برم", statement[1].strip()):
        return f"{name} می‌گوید در پایان مسابقه گفته است که با وجود بیماری هم می‌تواند برنده شود."
    return f"{name} می‌گوید در پایان مسابقه حرفی به او زده است."


def preserve_instagram_caption_hashtags(description, caption):
    # The former raw-source fallback included standalone caption hashtags.
    published = {tag.casefold() for tag in re.findall(r"#[\w‌]+", description)}
    source_tags = []
    for line in caption.splitlines():
        if not re.fullmatch(r"(?:#[\w‌]+[ \t]*)+", line.strip()):
            continue
        for tag in re.findall(r"#[\w‌]+", line):
            key = tag.casefold()
            if key not in published and key != "#shorts" and len(tag) <= 51:
                source_tags.append(tag)
                published.add(key)
    return "\n\n".join(part for part in (" ".join(source_tags[:8]), description) if part)


def readable_headline(title):
    trimmed = title.strip()
    return (bool(trimmed) and len(title) <= YOUTUBE_TITLE_LIMIT
            and not trimmed.endswith((":", "：", "،", "…", "...", "|", "–", "—"))
            and trimmed.split()[-1] not in _INCOMPLETE_END
            and not re.search(r"(?:بازیکن|مربی|سرمربی) اسبق$", trimmed))


def clipped_source_prefix(title, source_title):
    if not title or len(title) >= len(source_title) or not source_title.startswith(title):
        return False
    next_char = source_title[len(title)]
    return (title[-1].isalnum() or title[-1] in "\u200c\u200d" or bool(unicodedata.combining(title[-1]))) and (
        next_char.isalnum() or next_char in "\u200c\u200d" or bool(unicodedata.combining(next_char))
    )


def has_description_prose(text):
    return any(len(words(line)) >= 2 for line in description_lines(text))


def has_distinct_description(description, title, source_title):
    """Keep substantive copy, including existing trial or creator wording."""
    titles = {_prose_key(title), _prose_key(source_title)}
    for line in description_lines(description):
        clean = _SOURCE_LABEL.sub("", line)
        for sentence in _SENTENCE.split(clean):
            if (len(words(sentence)) >= 2 and not contains_headline_filler(clean) and _prose_key(sentence) not in titles
                    and not _CREDIT_ONLY.fullmatch(sentence) and not _description_promotion(sentence)):
                return True
    return False


def website_title_valid(title):
    """The published site headline may retain its original punctuation."""
    return (isinstance(title, str) and bool(title.strip())
            and 0 < len(title) <= YOUTUBE_TITLE_LIMIT
            and not re.search(r"[<>\r\n]", title)
            and not any(unicodedata.category(c) in {"Cc", "Cs", "Cf"} and c not in "\u200c\u200d" for c in title)
            and not contains_source_instruction(title) and not _PROSE_INSTRUCTION.search(title))


def website_source_title(original, editorial, category, *, programme_brand=False):
    programme_brand = programme_brand or category == "POSHTE_KHAT"
    original = canonicalize_poshte_khat(original, programme=programme_brand)
    if website_title_valid(original) and meaningful_source_headline(original):
        return original
    # Newline boundary normalization does not change words. Do not remove
    # angle-bracket comparisons from a claim to make it fit the API.
    safe = re.sub(r"[\r\n]+", " ", original or "").strip()
    if website_title_valid(safe) and meaningful_source_headline(safe):
        return safe
    for option in (fit_headline(safe, category), complete_source_headline(safe),
                   recover_source_headline(safe, editorial), complete_source_headline(editorial)):
        option = canonicalize_poshte_khat(option, programme=programme_brand)
        if (website_title_valid(option) and meaningful_source_headline(option)
                and readable_headline(option)):
            return option
    # If the actual website title itself is generic but valid and no stronger
    # source title exists, keep it; never manufacture a generic fallback.
    return original if website_title_valid(original) else ""


def website_og_prose(text):
    """Separate the site's appended Open Graph keyword list from prose."""
    if not isinstance(text, str):
        return ""
    head, divider, tail = text.rpartition(" | ")
    keywords = [part.strip() for part in re.split(r"[,،]", tail)]
    if (divider and len(keywords) >= 2 and all(1 <= len(words(part)) <= 5 for part in keywords)
            and not re.search(r"[.!؟!?\n]", tail)):
        return head
    return text


def substantive_website_description(text, title):
    """Copy real page prose, not site boilerplate or generated SEO filler."""
    if (not isinstance(text, str) or not text.strip() or len(text) > 5000
            or "<" in text or ">" in text
            or any(unicodedata.category(c) in {"Cc", "Cs"} and c not in "\n\r\t" for c in text)
            or contains_source_instruction(text) or _PROSE_INSTRUCTION.search(text)
            or contains_headline_filler(text) or _description_promotion(text)
            or _conflicting_scores(title, text)
            or (_EDITORIAL_LEAD.match(text) and _SCORE.search(text)
                and re.search(r"\b(?:امروز|دیروز|فردا)\b", text)
                and not re.search(r"[.!؟\n]", text.rstrip(".!?؟")))
            or re.search(r"(?P<team>تیم [آ-ی‌]+(?: [آ-ی‌]+){0,2})\s+(?P=team)\s", text)
            or re.match(r"^(?:با|در) (?:اپلیکیشن و سایت|سایت و اپلیکیشن|سایت|اپلیکیشن) فوتبالی[.! ]*$", text.strip())
            or re.match(r"^(?:آخرین|جدیدترین) (?:اخبار|خبرهای|وید[یئ]وهای) (?:ورزشی|فوتبال|فوتبالی)(?: ایران و جهان)?[.! ]*(?:\|.*)?$", text.strip())):
        return ""
    # A standalone credit/link/hashtag or repeated title is no additional
    # editorial information. Preserve complete factual sentences verbatim,
    # including quotes, uncertainty, and multiple paragraphs.
    for line in description_lines(text):
        clean = _SOURCE_LABEL.sub("", line)
        if (_CREDIT_ONLY.fullmatch(clean) or _EDITORIAL_OFFICIAL_PAGE.fullmatch(clean.rstrip(".!"))
                or _prose_key(clean.rstrip("!؟?")) == _prose_key(title.rstrip("!؟?"))
                or re.match(r"^(?:منبع|لینک (?:رسمی|منبع)|کد ویدیو|حق انتشار)\b", clean)
                or _prose_key(re.sub(r"^این ویدیو (?:شامل|به موضوع|درباره|با عنوان) ", "", clean)
                              .removesuffix(" است.").removesuffix(" می‌پردازد.").rstrip("!؟?"))
                    == _prose_key(title.rstrip("!؟?"))):
            continue
        if len(words(clean)) >= 3 and meaningful_source_headline(clean):
            return text.strip()
    return ""


def _neutral_description(source_url):
    if source_url.startswith(("https://instagram.com/", "https://www.instagram.com/")):
        return "منبع این ویدیو، صفحهٔ فوتبالی در اینستاگرام است."
    if source_url.startswith(("https://footballi.net/", "https://www.footballi.net/")):
        return "منبع این ویدیو، وب‌سایت فوتبالی است."
    return "این ویدیو در کانال فوتبالی منتشر می‌شود."


def description_prose(description, title, source_description, source_url):
    lines = []
    for original in description.splitlines():
        line = _SOURCE_LABEL.sub("", original)
        if not contains_headline_filler(line) and not (line != original and _prose_key(line) == _prose_key(title)):
            lines.append(line)
    description = "\n".join(lines)
    if has_description_prose(description):
        return description
    if not contains_source_instruction(source_description):
        known = pilot.description_terms(title)
        for line in description_lines(source_description):
            line = _SOURCE_LABEL.sub("", line)
            if _description_promotion(line) or _PROSE_INSTRUCTION.search(line) or contains_headline_filler(line):
                continue
            if len(line) <= 220 and len(pilot.description_terms(line) - known) >= 2:
                return "\n\n".join(part for part in (line, description) if part)
    # The canonical credit URL is appended separately by the uploader.
    return "\n\n".join(part for part in (_neutral_description(source_url), description) if part)


def _prose_key(text):
    text = re.sub(r"\b(?:قبل|پیش) از\b", "پیش از", text)
    text = re.sub(r"\bدر (?:آخر|پایان) مسابقه\b", "در پایان مسابقه", text)
    text = re.sub(r"\b(?:دربارهٔ?|در مورد)\s+", "درباره ", text)
    text = re.sub(r"\bتوضیحاتی ارائه کرد(?=$|\.)", "توضیح داد", text)
    text = unicodedata.normalize("NFKC", text).translate(str.maketrans(
        "يك۱۲۳۴۵۶۷۸۹۰١٢٣٤٥٦٧٨٩٠", "یک12345678901234567890",
    ))
    return re.sub(r"[.\s]+$", "", " ".join(text.split()))


def _new_detail(text, title):
    return len(pilot.description_terms(_prose_key(text)) - pilot.description_terms(_prose_key(title))) >= 2


_EDITORIAL_INTERVIEW = re.compile(
    r"^گفت[‌ ]?و[‌ ]?گوی (?P<exclusive>اختصاصی )?فوتبالی با "
    r"(?P<people>[آ-ی‌ ]{2,60}?) (?P<when>پیش از|قبل از|بعد از|پس از) (?P<event>[آ-ی‌0-9۰-۹ ]{3,100})$"
)
_EDITORIAL_OFFICIAL_PAGE = re.compile(
    r"^وید[یئ]وی (?:جدید )?صفحه[‌ ](?:ی |ٔ )?رسمی (?P<owner>[آ-ی‌0-9۰-۹ ]{3,90})$"
)


def _structured_editorial_sentence(fact):
    if match := _EDITORIAL_INTERVIEW.fullmatch(fact):
        if (match["people"].strip() and match["event"].strip()
                and not _DESCRIPTION_QUESTION.search(match["event"])
                and match["event"].split()[-1] not in _INCOMPLETE_END
                and match["people"].split()[-1] not in _INCOMPLETE_END
                and not _PROSE_INSTRUCTION.search(match["event"])):
            action = "گفت‌وگوی اختصاصی انجام داده است" if match["exclusive"] else "گفت‌وگو کرده است"
            return f"فوتبالی {match['when']} {match['event']} با {match['people']} {action}."
    if match := _EDITORIAL_OFFICIAL_PAGE.fullmatch(fact):
        owner = match["owner"]
        if owner.strip() and owner.split()[-1] not in _INCOMPLETE_END and not _PROSE_INSTRUCTION.search(owner):
            return f"این ویدیو از صفحه رسمی {owner} است."
    return ""


def _editorial_sentence(fact):
    if ("." in fact or _PROSE_UNSAFE.search(fact) or _SENTENCE_END.search(fact)
            or _DEPENDENT.search(fact) or fact.endswith(("،", "|")) or fact.split()[-1] in _INCOMPLETE_END):
        return ""
    if structured := _structured_editorial_sentence(fact):
        return structured
    if _SEGMENT.match(fact):
        return f"این ویدیو {fact} است."
    if _EDITORIAL_LEAD.match(fact):
        if match := re.fullmatch(r"صحبت[‌ ]*های (?P<actor>.+?) (?P<context>در پایان بازی|پس از بازی|بعد از بازی|پیش از بازی|قبل از بازی) (?P<detail>با .+)", fact):
            if not _UNSAFE_CUT.search(fact) and not _QUALIFIED.search(fact):
                if re.match(r"^(?:بازیکنان|هواداران|مربیان|ملی‌پوشان) ", match["actor"]):
                    return f"{match['actor']} {match['context']} {match['detail']} صحبت کردند."
        return f"این ویدیو شامل {fact} است."
    return ""


def instagram_editorial_context(headline, caption):
    """Read an independent caption lead without interpreting the following dialogue."""
    if (not caption or len(caption) > 4000 or contains_source_instruction(caption)
            or _PROSE_INSTRUCTION.search(caption) or _conflicting_scores(headline, caption)):
        return ""
    paragraphs = [(block.strip(), list(description_lines(block)))
                  for block in re.split(r"\r?\n[ \t]*\r?\n", caption)]
    paragraphs = [(raw, lines) for raw, lines in paragraphs if lines]
    for index, (raw, lines) in enumerate(paragraphs[:4]):
        if raw.startswith(_DIALOGUE_MARKERS):
            break
        following = paragraphs[index + 1] if index + 1 < len(paragraphs) else None
        between_headline_and_dialogue = (index == 1 and paragraphs[0][1][0] == headline
                                        and following and following[0].startswith(_DIALOGUE_MARKERS))
        # An unmarked lead can open the caption or sit between the stored
        # headline and marked dialogue. Never promote a quoted paragraph.
        if len(lines) != 1 or (index and not raw.startswith("📝") and not between_headline_and_dialogue):
            continue
        if following and _LEAD_CONTINUATION.match(following[1][0]):
            continue
        lead = _clean_editorial_line(lines[0])
        if (not 0 < len(lead) <= 220 or _description_promotion(lead)
                or _prose_key(lead) == _prose_key(headline)):
            continue
        if prose := _editorial_sentence(lead):
            return prose
        topic = _EDITORIAL_TOPIC.fullmatch(lead)
        subject = topic["topic"].strip() if topic else ""
        if (subject and not _PROSE_UNSAFE.search(lead[:-1]) and not _DEPENDENT.search(lead[:-1])
                and not re.search(r"\b(?:شاید|ممکن است)\b", lead)
                and not _SENTENCE_END.search(subject) and subject.split()[-1] not in _INCOMPLETE_END):
            return f"{topic['speaker']} دربارهٔ {subject} صحبت می‌کند."
    return ""


def _conflicting_scores(source_title, description):
    return len(set(_SCORE.findall(_prose_key(source_title + " " + description)))) > 1


def _repair_editorial_boundary(line):
    if len(line) > 400 or not re.search(r'["”]\s*>|&quot;|&gt;', line):
        return line
    decoded = html.unescape(line)
    parts = re.split(r'["”]\s*>', decoded)
    if len(parts) != 2 or any(re.search(r'[<>"“”]', part) for part in parts):
        return line
    left, right = (part.split() for part in parts)
    for overlap in range(min(5, len(left), len(right)), 0, -1):
        if left[-overlap:] == right[:overlap] and len(right) > overlap:
            repaired = " ".join(left + right[overlap:])
            if (_EDITORIAL_LEAD.match(repaired) and not contains_source_instruction(repaired)
                    and not _PROSE_INSTRUCTION.search(repaired)):
                return repaired
    # An unrelated or incomplete adjacent string is not verified context.
    return line


def _clean_editorial_line(line):
    line = _SOURCE_LABEL.sub("", _repair_editorial_boundary(line))
    line = re.sub(r"\bرقبابت(?=[‌ ]+های\b)", "رقابت", line)
    line = re.sub(r"\b(صحبت|گفته|رقابت) های\b", r"\1‌های", line)
    return re.sub(r"\bکشتی گیر\b", "کشتی‌گیر", line)


def description_facts(description, source_title):
    """Offer short source passages with their wording and scope intact."""
    if (not description or len(description) > 4000 or contains_source_instruction(description)
            or _PROSE_INSTRUCTION.search(description)):
        return []
    if _conflicting_scores(source_title, description):
        return []
    lines = [_clean_editorial_line(line) for line in description_lines(description)]
    lines = [line for line in lines if not contains_headline_filler(line)]
    text = " ".join(lines)
    text = " ".join(text.split())
    if not text:
        return []
    sentences = [part for line in lines for part in _SENTENCE.split(line)]
    # Do not detach a caveat, attribution or dependent sentence from its passage.
    if any(_DEPENDENT.search(sentence) for sentence in sentences):
        sentences = [text] if len(lines) == 1 and len(sentences) <= 2 else []
    return [sentence for sentence in sentences[:6]
            if 0 < len(sentence) <= 220 and not _PROSE_UNSAFE.search(sentence)
            and not _description_promotion(sentence) and not _SOURCE_LABEL.match(sentence)
            and not contains_source_instruction(sentence) and not _PROSE_INSTRUCTION.search(sentence)
            and not _CREDIT_ONLY.fullmatch(sentence)
            and len(pilot.description_terms(sentence)) >= 3]


def validate_description_draft(draft, facts, title, *, headline_options=()):
    """Accept only conservative rewrites of complete source passages."""
    if (not isinstance(draft, str) or not 0 < len(draft) <= 320 or not draft.endswith(".")
            or _SOURCE_LABEL.match(draft) or contains_headline_filler(draft)
            or _description_promotion(draft) or contains_source_instruction(draft)
            or _PROSE_INSTRUCTION.search(draft)
            or any(unicodedata.category(char) in {"Cc", "Cf"} and char != "\u200c" for char in draft)):
        return ""
    # Quotation punctuation and score colons are permitted only for exact,
    # independently constructed safe headline options, not free-form drafts.
    if any(_prose_key(draft) == _prose_key(option) for option in headline_options):
        return draft
    if headline_options:
        return ""
    if _PROSE_UNSAFE.search(draft):
        return ""
    sentences = _SENTENCE.split(draft)
    if not 1 <= len(sentences) <= 2:
        return ""
    # Approved equivalents and the framing of explicitly identified video segments
    # are allowed. Preserve the rest of the wording, including punctuation inside
    # claims, so a draft cannot swap participants, reattach qualifiers or drop facts.
    position = 0
    next_fact = 0
    while position < len(sentences):
        for index, fact in enumerate(facts[next_fact:], start=next_fact):
            count = len(_SENTENCE.split(fact))
            passage = " ".join(sentences[position:position + count])
            framed = _editorial_sentence(fact)
            if (position + count <= len(sentences)
                    and _prose_key(passage) == _prose_key(framed or fact)
                    and _new_detail(fact, title)):
                position += count
                next_fact = index + 1
                title += " " + fact
                break
        else:
            return ""
    return draft


def _source_editorial_prose(facts, title):
    sentences = []
    for fact in facts:
        if not _new_detail(fact, title):
            continue
        prose = (fact.rstrip(".") + "." if fact.endswith(".") or _SENTENCE_END.search(fact)
                 else _editorial_sentence(fact))
        if not prose:
            continue
        combined = [*sentences, *_SENTENCE.split(prose)]
        if len(combined) <= 2 and len(" ".join(combined)) <= 320:
            sentences = combined
            title += " " + fact
    return " ".join(sentences)


def _clean_description_headline(headline, description):
    # A marked caption heading can introduce several speakers without being
    # a quote itself. Strip its terminal separator only when the entire
    # literal heading is corroborated and independently forms a safe event.
    if (headline.rstrip().endswith((":", "："))
            and _prose_key(instagram_caption_headline(description)) == _prose_key(headline)):
        heading = headline.rstrip(":： ")
        if _nominal_event_prose(heading):
            headline = heading
    if ((_SCORE.search(headline) and _conflicting_scores(headline, description)) or contains_source_instruction(headline)
            or _PROSE_INSTRUCTION.search(headline) or _description_promotion(headline) or contains_headline_filler(headline)
            or not meaningful_source_headline(headline) or _CREDIT_ONLY.fullmatch(headline)
            or not 0 < len(headline) <= 170 or re.search(r"[<>#@\r\n\\]|https?://|www\.", headline)
            or any(unicodedata.category(char) in {"Cc", "Cf"} and char != "\u200c" for char in headline)
            or headline.rstrip().endswith((":", "：", "،", "…", "...", "|", "–", "—"))):
        return ""
    return re.sub(r"\bگفت(?:[‌ ]+و[‌ ]+)?گو\b", "گفت‌وگو", pilot.clean(headline))


_DESCRIPTION_SPEAKER = re.compile(
    r"(?P<name>[آ-ی‌]+(?:[ ،]+[آ-ی‌]+){0,8})[:：]\s+(?P<claim>.+)"
)
_DESCRIPTION_NON_SPEAKER = re.compile(
    r"^(?:خلاصه|فینال|نتیجه|امتیاز|گزارش|خبر|ویدیو|فیلم|کلیپ|عنوان|تیتر|حواشی|بررسی|"
    r"مصاحبه|نشست|گفت[‌ ]وگو|برنامه|موضوع|مرحله|جدول|آمار|تیم|باشگاه|مسابقه|دیدار|"
    r"واکنش|اظهارات|صحبت|گفته|تصاویر|لحظات|مرور|آرشیو|جدیدترین|آخرین)(?:\s|$)"
)
_DESCRIPTION_QUESTION = re.compile(r"[؟?]|^(?:آیا|چرا|چگونه|چطور|کدام|چه کسی|چه زمانی|چقدر)(?:\s|$)")
_DESCRIPTION_FINITE = re.compile(
    r"(?:\b(?:بیفتد|افتاد|شود|شوند|نشود|نشوند|باشد|نباشد|کند|کنند|نکند|نکنند|"
    r"برسد|نرسد|بماند|نماند|تواند|نتواند|شده‌اند|نشده‌اند|هستند|نیستند|"
    r"داریم|نداریم|هستیم|نیستیم|خواهیم|نخواهیم)\b|"
    r"\bن?(?:رسید|افتاد|ماند|یافت|برگشت|بازگشت|رفت|آمد|گرفت|داد|کرد|شد|برد|باخت|گفت|خواست|نشست|ایستاد|دید|خواند|نوشت|دوید|پرید)ند\b|[آ-ی‌]+(?:هاست|یست|ماست|شانست|تانست)|"
    r"(?:کرده|گفته|شده|بوده|گرفته|داده|خواسته|رفته|آمده)[‌ ]?(?:ام|ایم|اید|اند))$"
)
_DESCRIPTION_DIRECT = re.compile(
    r"\b(?:من|ما|تو|شما)\b|(?:کرده|گفته|شده|بوده|گرفته|داده|خواسته|رفته|آمده)[‌ ]?(?:ام|ایم|اید)$|"
    r"\b(?:داریم|نداریم|هستیم|نیستیم|خواهیم|نخواهیم)\b|(?:من|ما|تو|شما)ست$|"
    r"\bن?می[‌ ][آ-ی‌]+(?:یم|م)(?:\s|$)"
)
_NARRATED_TOPIC = re.compile(r"(?P<topic>.+?) به روایت (?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){0,5})$")
_CLEAR_TOPIC = re.compile(
    r"^(?:فینال|مرحله|تمرین(?:ات)?|مرور|آرشیو|خلاصه|آماده[‌ ]سازی|گزارش|"
    r"مراسم|اهدای|تاریخچه|حواشی|تصاویر|لحظات|دیدار|مسابقه|رقابت[‌ ]های)\s+\S"
)


def _declarative_headline(text):
    return bool(text and not _DESCRIPTION_QUESTION.search(text)
                and (_TITLE_COMPLETE_END.search(text) or _SENTENCE_END.search(text)
                     or _DESCRIPTION_FINITE.search(text)
                     or re.search(r"(?:(?:ن?می)[‌ ]?[آ-ی‌]+(?:یم|م|ند)|[بن](?:گیر|کن|شو|ده|آور|بر|رو|مان|خواه|خوان|بین|ساز|زن|باز|رس)(?:یم|ند|م))$", text)))


def _safe_headline_words(text):
    # Only recognized score punctuation is exempt; retain original score text.
    return bool(text and len(_SENTENCE.split(text)) == 1
                and not _PROSE_UNSAFE.search(_SCORE.sub("نتیجه", text))
                and text.split()[-1] not in _INCOMPLETE_END)


# Recognize grammatical event/topic fragments, not a list of player names
# or sports topics. Source tag phrases can corroborate literal headline
# wording but are never used to add a name, venue, or other fact.
_EVENT_NOMINAL = re.compile(
    r"^(?:[آ-ی‌]+ ){0,2}(?:کردن|شدن|گرفتن|دادن|زدن|رفتن|آمدن|گذاشتن|دیدن|گفتن|"
    r"شنیدن|خواندن|نوشتن|[آ-ی‌]{1,15}(?:یدن|اندن)) [آ-ی‌]"
)
_TOPIC_RELATION = re.compile(r"\b(?:در|به|از|با|درباره|قبل از|پیش از|پس از|بعد از)\b")
_VAGUE_TOPIC = re.compile(
    r"^(?:ویدیو|ویدئو|کلیپ|فیلم|صحنه[‌ ]های|گفتنی[‌ ]های|این اتفاق|اتفاق[‌ ]های|"
    r"لحظات|جالب|دیدنی|ببینید|تماشا کنید)(?:\s|$)"
)


def _corroborated_topic_cues(headline, description):
    if (not description or len(description) > 4000 or contains_source_instruction(description)
            or _PROSE_INSTRUCTION.search(description)):
        return ()
    source = " " + " ".join(words(_prose_key(headline))) + " "
    cues = []
    for line in description.splitlines():
        promotion, sep, footer = line.rpartition("|")
        if not sep or not _description_promotion(promotion):
            continue
        for tag in re.split(r"[,،]", footer):
            tag = tag.strip()
            parts = words(_prose_key(tag))
            if (2 <= len(parts) <= 6 and len(tag) <= 55
                    and re.fullmatch(r"[آ-ی‌0-9۰-۹ ]+", tag)
                    and not set(parts) & (_TREND | {"فوتبالی", "فوتبال", "ویدیو", "ویدئو", "کلیپ"})
                    and " " + " ".join(parts) + " " in source):
                cues.append(tag)
    return tuple(dict.fromkeys(cues))


# Small grammatical frames: Persian present stems are irregular. Only
# self-directed/intransitive actions with a clear plural actor are inflected
# as active sentences. Known inanimate patients may use a passive frame.
# Never infer a venue alias, additional participant, or agent from tags.
_ACTIVE_EVENT_FORMS = {
    "گرم کردن": "گرم می‌کنند", "تمرین کردن": "تمرین می‌کنند",
    "راه رفتن": "راه می‌روند", "استراحت کردن": "استراحت می‌کنند",
    "حرکت کردن": "حرکت می‌کنند", "دویدن": "می‌دوند",
    "پریدن": "می‌پرند", "رسیدن": "می‌رسند", "آمدن": "می‌آیند",
    "رفتن": "می‌روند", "نشستن": "می‌نشینند", "ایستادن": "می‌ایستند",
    "خندیدن": "می‌خندند",
}
_PASSIVE_EVENT_FORMS = {
    "آماده کردن": "آماده می‌شوند", "نصب کردن": "نصب می‌شوند",
    "جمع کردن": "جمع می‌شوند",
}
_EVENT_HUMAN_GROUP = re.compile(
    r"^(?:ملی[‌ ]پوشان|بازیکنان|ورزشکاران|مربیان|داوران|"
    r"اعضای|هواداران|تماشاگران|شناگران|دوندگان|دوچرخه[‌ ]سواران|"
    r"کشتی[‌ ]گیران|رقصندگان|کودکان|نوجوانان|جوانان)(?: |$)"
)
_EVENT_ATHLETIC_GROUP = re.compile(
    r"^(?:ملی[‌ ]پوشان|بازیکنان|ورزشکاران|شناگران|دوندگان|"
    r"دوچرخه[‌ ]سواران|کشتی[‌ ]گیران)(?: |$)"
)
_EVENT_INANIMATE_GROUP = re.compile(
    r"^(?:تجهیزات|وسایل|امکانات|ابزار[‌ ]ها|لباس[‌ ]ها|دستگاه[‌ ]ها)(?: |$)"
)
_EVENT_CONTEXT = re.compile(r" (?=(?:در|به|از|با|برای|قبل از|پیش از|پس از|بعد از) )")
_TIME_PLACE_STYLE = re.compile(
    r"در (?P<time>صبح|ظهر|عصر|شب) (?:زیبای|دل[‌ ]انگیز) "
    r"(?P<place>(?:استادیوم|ورزشگاه|سالن|زمین|پیست|محوطه) .+)$"
)


def _event_context_copy(context):
    # Remove only explicitly subjective time styling while retaining the
    # time and the venue text verbatim. No location alias expansion.
    if match := _TIME_PLACE_STYLE.fullmatch(context):
        return f"{match['time']} در {match['place']}"
    return context


def _direct_event_prose(headline):
    verbs = {**_ACTIVE_EVENT_FORMS, **_PASSIVE_EVENT_FORMS, "ورود": "", "خروج": ""}
    for nominal in sorted(verbs, key=len, reverse=True):
        if not headline.startswith(nominal + " "):
            continue
        rest = headline[len(nominal) + 1:]
        parts = _EVENT_CONTEXT.split(rest, maxsplit=1)
        if len(parts) != 2:
            return ""
        subject, context = parts
        # Restrict to a simple named group; don't assign action to someone
        # mentioned in a second clause or an ambiguous compound object.
        if (not 1 <= len(subject.split()) <= 7
                or re.search(r"\b(?:و|که|را|برای|درباره)\b", subject)
                or not re.fullmatch(r"[آ-ی‌ ]+", subject)):
            return ""
        # A reflexive sports warm-up must be distinguished from warming an
        # object or someone by a separate means. Only a clear venue/time
        # context supports the active sports convention.
        if nominal == "گرم کردن" and not context.startswith("در "):
            return ""
        context = _event_context_copy(context)
        if nominal in _PASSIVE_EVENT_FORMS and _EVENT_INANIMATE_GROUP.match(subject):
            return f"{subject} {context} {verbs[nominal]}."
        if not _EVENT_HUMAN_GROUP.match(subject):
            return ""
        if nominal == "گرم کردن" and not _EVENT_ATHLETIC_GROUP.match(subject):
            return ""
        if nominal == "ورود" and context.startswith("به "):
            return f"{subject} وارد {context[3:]} می‌شوند."
        if nominal == "خروج" and context.startswith("از "):
            return f"{subject} {context} خارج می‌شوند."
        if nominal in _ACTIVE_EVENT_FORMS:
            return f"{subject} {context} {verbs[nominal]}."
        return ""
    return ""


def _contextual_topic_prose(headline, description):
    # A question, quote, condition, claim, pronoun-dependent fragment, or
    # vague promotion must not become an asserted event.
    if (not _safe_headline_words(headline) or _declarative_headline(headline)
            or _QUALIFIED.search(headline) or _UNSAFE_CUT.search(headline)
            or _REEL_RELATIVE_RISK.search(headline) or _DESCRIPTION_DIRECT.search(headline)
            or _VAGUE_TOPIC.match(headline) or not _TOPIC_RELATION.search(headline)
            or len(pilot.description_terms(headline)) < 4):
        return ""
    event = bool(_EVENT_NOMINAL.match(headline))
    corroborated = bool(_corroborated_topic_cues(headline, description))
    if event or corroborated:
        if direct := _direct_event_prose(headline):
            return direct
    if event:
        return f"در این ویدیو، {headline} را می‌بینید."
    if corroborated:
        return f"این ویدیو به {headline} می‌پردازد."
    return ""


_ATTRIBUTED_REQUEST = re.compile(
    r"(?P<kind>اعتراض|درخواست|انتقاد) (?P<actor>[آ-ی‌ ]{2,50}?) (?:به|از) "
    r"(?P<recipient>[آ-ی‌ ]{2,50})[؛:]\s*(?P<claim>.+)"
)


def _request_prose(headline):
    match = _ATTRIBUTED_REQUEST.fullmatch(headline)
    if (not match or not match["recipient"].strip() or not _EVENT_HUMAN_GROUP.match(match["actor"])):
        return ""
    claim = match["claim"].rstrip(".!")
    if (not _safe_headline_words(claim) or _DESCRIPTION_QUESTION.search(claim)
            or not re.search(r"(?:باشد|باشند|باشید|کنید|نکنید|بماند|بمانید|دهید|ندهید)$", claim)
            or not re.search(r"تان\b|\b(?:شما|تو)\b|کنید$|نکنید$|باشید$", claim)):
        return ""
    prefix = (f"{match['actor']} از {match['recipient']} می‌خواهند" if match["kind"] == "درخواست"
              else f"{match['actor']} در {match['kind']} {'از' if match['kind'] == 'انتقاد' else 'به'} {match['recipient']} می‌گویند")
    return f"{prefix}: {claim}."


def _nominal_event_prose(headline):
    """Frame complete source-specified event nouns without guessing a quote.

    Actor, recipient, time, purpose and interview context remain literal;
    no inference that a request was carried out or a fan prediction came true.
    """
    plain = headline.rstrip(".!")
    if (not plain or not _safe_headline_words(plain)
            or _QUALIFIED.search(plain) or _TITLE_FOLLOWUP_RISK.search(plain)
            or _UNSAFE_CUT.search(plain) or _DESCRIPTION_DIRECT.search(plain)
            or contains_source_instruction(plain) or _PROSE_INSTRUCTION.search(plain)
            or _description_promotion(plain)):
        return ""
    def complete_field(value):
        return (bool(value.strip()) and value.split()[-1] not in
                (_INCOMPLETE_END | {"مقابل", "برابر", "درباره", "توسط", "علیه", "نزد", "حوالی"}))

    request = re.fullmatch(
        r"درخواست (?:عجیب )?(?P<actor>[آ-ی‌ ]{2,55}?) از "
        r"(?P<recipient>[آ-ی‌ ]{2,55}?)(?P<when> در [آ-ی‌0-9۰-۹ ]{1,55})? "
        r"برای (?P<purpose>[آ-ی‌0-9۰-۹ ]{3,90})", plain)
    if request and all(complete_field(value) for value in (request["actor"], request["recipient"],
                                                            request["purpose"], request["when"] or "زمان")):
        return (f"درخواست {request['actor']} از {request['recipient']}"
                f"{request['when'] or ''} برای {request['purpose']} بود.")
    interview = re.fullmatch(
        r"گفت[‌ ]?و[‌ ]?گو با (?P<people>[آ-ی‌ ]{2,65}?) "
        r"(?P<when>قبل از|پیش از|بعد از|پس از) (?P<context>[آ-ی‌0-9۰-۹ ]{3,100})", plain)
    if interview and all(complete_field(value) for value in (interview["people"], interview["context"])):
        return f"این گفت‌وگو با {interview['people']} {interview['when']} {interview['context']} انجام شد."
    return ""


def _headline_prose_options(cleaned, description=""):
    if not cleaned or _DESCRIPTION_QUESTION.search(cleaned) or contains_headline_filler(cleaned):
        return ()
    if nominal := _nominal_event_prose(cleaned):
        return (nominal,)
    if framed := _editorial_sentence(cleaned):
        return (framed,)
    if request := _request_prose(cleaned):
        return (request,)
    match = _DESCRIPTION_SPEAKER.fullmatch(cleaned)
    if match and not _DESCRIPTION_NON_SPEAKER.match(match["name"]):
        name, claim = match["name"], match["claim"].strip()
        # Retain explicit quotes exactly; never invent a quotation or turn a
        # question into a statement. Unquoted first-person claims retain their
        # wording after explicit speaker attribution.
        if any(claim.startswith(left) and claim.endswith(right) for left, right in (("«", "»"), ("“", "”"), ('"', '"'))):
            quoted = claim[1:-1].strip()
            if (not quoted.endswith(("...", "…"))
                    and _declarative_headline(quoted.rstrip(".!")) and _safe_headline_words(quoted.rstrip(".!"))):
                return (f"{name} می‌گوید: {claim}.",)
            return ()
        claim = claim.rstrip(".!")
        if (_declarative_headline(claim) and _safe_headline_words(claim)
                and not re.search(r"^من ", claim)
                and len(words(claim)) >= 3 and not _DESCRIPTION_QUESTION.search(claim)):
            if _DESCRIPTION_DIRECT.search(claim):
                return (f"{name} می‌گوید: {claim}.",)
            return (f"{name} می‌گوید {claim}.", f"به گفتهٔ {name}، {claim}.")
        return ()
    # Exact attribution of a narrative topic (archive, retrospective, etc.).
    plain = cleaned.rstrip(".!")
    if narrative := _NARRATED_TOPIC.fullmatch(plain):
        topic = narrative["topic"]
        if _safe_headline_words(topic) and not _declarative_headline(topic):
            return (f"این ویدیو روایت {narrative['speaker']} از {topic} است.",)
    if _declarative_headline(plain) and _safe_headline_words(plain) and not _DESCRIPTION_DIRECT.search(plain):
        # Explicit source facts remain attributed rather than asserted by us.
        if len(words(plain)) >= 4:
            return (f"طبق گزارش فوتبالی، {plain}.",)
    if _CLEAR_TOPIC.match(plain) and _safe_headline_words(plain) and not _declarative_headline(plain):
        return (f"این ویدیو به {plain} می‌پردازد.",)
    if contextual := _contextual_topic_prose(plain, description):
        return (contextual,)
    return ()


def attributed_caption_prose(headline, caption):
    """A contiguous explicitly attributed speech passage, including line wraps."""
    if (not caption or len(caption) > 4000 or contains_source_instruction(caption)
            or _PROSE_INSTRUCTION.search(caption)):
        return ""
    lines = list(description_lines(caption))
    # The continuation must immediately follow the attributed headline in the
    # same paragraph; a second marked voice is not the speaker's statement.
    raw_lines = [line.strip() for line in caption.splitlines()]
    if not lines or not any(_prose_key(line) == _prose_key(lines[0]) and index + 1 < len(raw_lines)
                            and raw_lines[index + 1] and not raw_lines[index + 1].startswith(_DIALOGUE_MARKERS)
                            for index, line in enumerate(raw_lines)):
        return ""
    if len(lines) != 2 or _prose_key(lines[0]) != _prose_key(headline):
        return ""
    speaker = _DESCRIPTION_SPEAKER.fullmatch(lines[0])
    continuation = lines[1].rstrip(".!")
    if (not speaker or _DESCRIPTION_NON_SPEAKER.match(speaker["name"])
            or _PROSE_UNSAFE.search(continuation) or _description_promotion(continuation)
            or not (_DESCRIPTION_DIRECT.search(continuation) or re.search(r"\b(?:آمدیم|اومدیم|امیدواریم|گفتیم|خواستیم|می[‌ ]خواهیم)\b", continuation))
            or not _declarative_headline(continuation)
            or re.search(r"[:：]|(?:^| )*(?:او گفت|وی گفت|گفتند)", continuation)):
        return ""
    claim = speaker["claim"] + " " + continuation
    if len(claim) > 230 or not _safe_headline_words(claim):
        return ""
    return f"{speaker['name']} می‌گوید: {claim}."


def _claim_context(facts, headline):
    """Only explicitly connected editorial leads can accompany the claim.

    A matching name is not enough to attach a different score/result or
    infer which match the statement concerns.
    """
    speaker = _DESCRIPTION_SPEAKER.fullmatch(headline)
    if not speaker:
        return ""
    name = speaker["name"]
    for fact in facts:
        if (_SCORE.search(fact) or _DESCRIPTION_FINITE.search(fact)
                or _SENTENCE_END.search(fact) or _PROSE_UNSAFE.search(fact)
                or re.search(r"\b(?:امروز|دیروز|فردا)\b", fact)):
            continue
        if not re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", fact):
            continue
        if re.fullmatch(r".+ درباره(?:ٔ|‌ی)? .+ صحبت می[‌ ]کند\.", fact):
            return fact
        if not (_EDITORIAL_LEAD.match(fact) or _SEGMENT.match(fact)
                or re.match(r"^بخش .{1,35} صحبت[‌ ]*های ", fact)):
            continue
        if prose := _editorial_sentence(fact):
            return prose
        # Explicit segment labels with literal speaker and context.
        if re.match(r"^بخش .{1,35} صحبت[‌ ]*های ", fact):
            return f"این ویدیو {fact} است."
    return ""


def primary_description_statement(headline, options):
    """A supported claim or concrete event deserves priority over background."""
    if not headline or not options:
        return False
    if (_DESCRIPTION_SPEAKER.fullmatch(headline) or _request_prose(headline)
            or (headline.startswith("درخواست ") and _nominal_event_prose(headline))):
        return True
    plain = headline.rstrip(".!")
    return (_declarative_headline(plain) and _safe_headline_words(plain)
            and not _DESCRIPTION_DIRECT.search(plain)
            and not _EDITORIAL_LEAD.match(plain)
            and not re.search(r"(?:صحبت کرد|توضیح داد|گفت‌وگو کرد|اظهار نظر کرد|واکنش نشان داد)$", plain))


# Recognize finite verbs only at the end of an attributed clause. Keep
# the original words, including the speaker's person and the scope of negation.
_WEBSITE_PAST_STEMS = r"برد|باخت|رسید|ماند|رفت|آمد|گرفت|داد|کرد|شد|گفت|دید|شنید|خواست|توانست|داشت|دانست|پذیرفت"
_WEBSITE_PAST_END = re.compile(rf"\bن?(?:{_WEBSITE_PAST_STEMS})(?P<person>یم|ید|ند|م|ی)?$")
_WEBSITE_AUX_END = re.compile(
    r"\b(?:ن?دار(?:م|ی|یم|ید|د|ند)|ن?باش(?:م|ی|یم|ید|د|ند)|(?:ن?می)[‌ ]?[آ-ی‌]+ید|ماست|شماست|اوست|آن‌هاست)$"
)
_WEBSITE_DIRECT_END = re.compile(
    r"\b(?:ن?دار(?:م|ی|یم|ید)|ن?باش(?:م|ی|یم|ید)|(?:ن?می)[‌ ]?[آ-ی‌]+ید|ماست|شماست)$"
)
_WEBSITE_CONDITION = re.compile(r"(?<!\w)(?:(?:حتی )?اگر|در صورتی که|به شرط(?: این)? که)(?!\w)")
_WEBSITE_UNNAMED_SPEAKER = re.compile(r"^(?:او|وی|ایشان|این|آن|بیشتر|اختصاصی|توضیحات|همه|فوتبالی|خبر فوری)(?: |$)")


def _website_finite_clause(text):
    text = text.strip(" ،,")
    return (len(words(text)) >= 2 and _safe_headline_words(text)
            and not re.match(r"^(?:که|تا|و|یا|اما|ولی)(?: |$)", text)
            and bool(_declarative_headline(text) or _WEBSITE_PAST_END.search(text)
                     or _WEBSITE_AUX_END.search(text)))


def _website_complete_claim(claim):
    if len(words(claim)) < 3 or not _safe_headline_words(claim):
        return False
    conditions = list(_WEBSITE_CONDITION.finditer(claim))
    if not conditions:
        return _website_finite_clause(claim)
    if len(conditions) != 1:
        return False
    condition = conditions[0]
    before, after = claim[:condition.start()].strip(" ،,"), claim[condition.end():].strip()
    if before:
        return _website_finite_clause(before) and _website_finite_clause(after)
    # Fronted conditions must have a complete consequence. A comma is
    # definitive; otherwise require a unique split into two finite clauses.
    parts = re.split(r"[،,]", after, maxsplit=1)
    if len(parts) == 2:
        return all(_website_finite_clause(part) for part in parts)
    return sum(_website_finite_clause(after[:space.start()])
               and _website_finite_clause(after[space.end():])
               for space in re.finditer(r" ", after)) == 1


_WEBSITE_EXPLANATION_TOPIC = re.compile(
    r"(?P<kind>توضیحات|توضیح[‌ ]های|صحبت[‌ ]های|اظهارات|گفته[‌ ]های) "
    r"(?P<speaker>[آ-ی‌]+(?: [آ-ی‌]+){1,7}?) (?:درباره(?:ٔ|‌ی)?|در مورد) (?P<topic>.+)"
)


# Only this conversion needs to distinguish conditional اگر from a substring
# of a subject such as شناگران. Keep the stricter free-prose checks elsewhere.
_EVENT_DEPENDENT = re.compile(_DEPENDENT.pattern.replace("|اگر|", r"|\bاگر\b|"))


def _website_direct_event_prose(headline):
    """Turn a source-specified event into a sentence without adding a topic."""
    plain = headline.rstrip(".!")
    if (not _safe_headline_words(plain) or _DESCRIPTION_QUESTION.search(plain)
            or _QUALIFIED.search(plain) or _UNSAFE_CUT.search(plain)
            or _TITLE_FOLLOWUP_RISK.search(plain) or _DESCRIPTION_DIRECT.search(plain)
            or _EVENT_DEPENDENT.search(plain) or re.search(r"\b(?:شاید|ممکن است|عدم|بدون)\b", plain)
            or _declarative_headline(plain)):
        return ""

    def complete(value):
        return (len(words(value)) >= 2 and value.split()[-1] not in _INCOMPLETE_END
                and not _DESCRIPTION_QUESTION.search(value))

    discussion = re.fullmatch(
        r"(?:گفت[‌ ]?و[‌ ]?گو|مصاحبه) با (?P<speaker>[آ-ی‌ ]{4,52}?) درباره "
        r"(?P<subject>[آ-ی‌0-9۰-۹ ]{4,72})", plain)
    if discussion and complete(discussion["speaker"]) and complete(discussion["subject"]):
        return f"موضوع گفت‌وگو با {discussion['speaker']}، {discussion['subject']} است."
    interview = re.fullmatch(r"(?:گفت‌وگو|مصاحبه) با (?P<people>[آ-ی‌ ]{4,125})", plain)
    if interview and complete(interview["people"]):
        return f"گفت‌وگویی با {interview['people']} انجام شده است."
    camera = re.fullmatch(
        r"(?P<event>[آ-ی‌0-9۰-۹ ]{4,110}) از زاویه دوربین (?P<owner>[آ-ی‌ ]{3,70})", plain)
    if camera and complete(camera["event"]) and complete(camera["owner"]):
        return f"تصاویری از {camera['event']} با دوربین {camera['owner']} ثبت شده است."
    return ""


def website_title_only_prose(title):
    """A literal source-title sentence for sparse official website longs.

    Retain the entire attributed claim (including contrast, negation and
    address), or frame a named speaker's explicit subject as discussion.
    Never infer a person from tags or answer a question embedded in the title.
    """
    headline = _clean_description_headline(title, "")
    if not headline or _DESCRIPTION_QUESTION.search(headline):
        return ()
    if direct := _website_direct_event_prose(headline):
        return (direct,)
    if match := _DESCRIPTION_SPEAKER.fullmatch(headline):
        name, claim = match["name"], match["claim"].strip()
        if _DESCRIPTION_NON_SPEAKER.match(name) or _WEBSITE_UNNAMED_SPEAKER.match(name):
            return ()
        quote = any(claim.startswith(left) and claim.endswith(right)
                    for left, right in (("«", "»"), ("“", "”"), ('"', '"')))
        plain = (claim[1:-1] if quote else claim).rstrip(".!").strip()
        if not _website_complete_claim(plain):
            return ()
        if quote:
            return (f"{name} می‌گوید: {claim}.",)
        past = _WEBSITE_PAST_END.search(plain)
        if (_DESCRIPTION_DIRECT.search(plain) or _WEBSITE_DIRECT_END.search(plain)
                or (past and past["person"] in {"م", "ی", "یم", "ید"})):
            return (f"{name} می‌گوید: {plain}.",)
        return (f"{name} می‌گوید {plain}.", f"به گفتهٔ {name}، {plain}.")
    match = _WEBSITE_EXPLANATION_TOPIC.fullmatch(headline.rstrip(".!"))
    if not match:
        return ()
    speaker, topic = match["speaker"], match["topic"]
    if (not _safe_headline_words(topic) or len(words(topic)) < 2
            or _DESCRIPTION_QUESTION.search(topic) or _DESCRIPTION_NON_SPEAKER.match(speaker)
            or re.match(r"^(?:بیشتر|کامل|تکمیلی|این|آن|جدید|اختصاصی)(?: |$)", speaker)
            or speaker.split()[-1] in _INCOMPLETE_END):
        return ()
    action = "توضیح می‌دهد" if match["kind"].startswith("توضیح") else "صحبت می‌کند"
    return (f"{speaker} درباره {topic} {action}.",)


def description_evidence(source_title, description, title=None, *, website_long=False):
    facts = description_facts(description, source_title)
    if len(source_title) > YOUTUBE_TITLE_LIMIT:
        narrative = short_caption_narrative(source_title, description)
        if narrative:
            return [], source_title, (narrative,)
    if website_long:
        # A source-page credit identifies provenance, not the video's subject.
        facts = [fact for fact in facts if not _EDITORIAL_OFFICIAL_PAGE.fullmatch(fact.rstrip(".!"))]
    editorial = _source_editorial_prose(facts, title or source_title)
    headline = _clean_description_headline(source_title, description)
    options = _headline_prose_options(headline, description) if headline else ()
    if website_long and headline:
        if _DESCRIPTION_SPEAKER.fullmatch(headline) and not _request_prose(headline):
            options = website_title_only_prose(headline)
            if not options:
                # The final fallback must not reinterpret an incomplete
                # attributed claim as generic headline prose.
                headline = ""
        elif direct := _website_direct_event_prose(headline):
            # Prefer the existing non-wrapper conversion if it already has
            # explicit time or other structure.
            if not options or options[0].startswith("این ویدیو شامل "):
                options = (direct,)
        elif not options:
            options = website_title_only_prose(headline)
    if caption := attributed_caption_prose(source_title, description):
        return [], source_title, (caption,)
    if not options and headline and _EDITORIAL_LEAD.match(headline) and _safe_headline_words(headline):
        options = (f"این ویدیو شامل {headline} است.",)
    # Treat an actual attributed claim as primary; never discard it because an
    # editorial body happened to parse. Only add context linked to the speaker.
    primary = primary_description_statement(headline, options)
    if editorial and len(facts) == 1 and _structured_editorial_sentence(facts[0]) == editorial:
        combined = []
        if _EDITORIAL_INTERVIEW.fullmatch(facts[0]) and primary and (
                _DESCRIPTION_SPEAKER.fullmatch(headline) or _request_prose(headline)):
            combined = [editorial + " " + option for option in options if _new_detail(option, editorial)]
        elif _EDITORIAL_OFFICIAL_PAGE.fullmatch(facts[0]) and headline:
            plain = headline.rstrip(".!")
            if (_declarative_headline(plain) and _safe_headline_words(plain)
                    and not _DESCRIPTION_DIRECT.search(plain) and _new_detail(plain, editorial)):
                combined = [plain + ". " + editorial]
        combined = [value for value in combined if len(value) <= 320 and len(_SENTENCE.split(value)) <= 2]
        if combined:
            return facts, headline, tuple(combined)
        if _EDITORIAL_OFFICIAL_PAGE.fullmatch(facts[0]):
            return [], headline, options
    if primary:
        context = _claim_context(facts, headline)
        combined = [option + " " + context for option in options if context and len(option + context) < 319]
        return [], headline, tuple(combined) + options
    if editorial:
        return facts, "", ()
    return facts, headline, options

def _source_headline_prose(headline, description=""):
    if not headline:
        return ""
    if options := _headline_prose_options(headline, description):
        return options[0]
    # No safe editorial sentence: the caller will use clean source credit,
    # never a label followed by a copied headline.
    return ""


def authored_description(draft, description, title, source_title, source_url, metadata_description,
                         *, allow_source_headline=False, allow_link_only=False, website_long=False):
    facts, headline, options = description_evidence(source_title, description, title, website_long=website_long)
    prose = validate_description_draft(draft, facts, title, headline_options=options if allow_source_headline else ())
    basis = "ai_verified"
    if not prose:
        editorial = _source_editorial_prose(facts, title)
        if allow_source_headline and editorial and headline and options:
            prose, basis = options[0], "source_combined"
        else:
            prose, basis = editorial, "source_editorial"
    if not prose and allow_source_headline:
        prose = options[0] if options else _source_headline_prose(headline, description)
        basis = "source_headline"
    if not prose:
        prose, basis = ("", "source_link_only") if allow_link_only or website_long else (_neutral_description(source_url), "source_credit")
    hashtags = "\n".join(line for line in metadata_description.splitlines()
                         if re.fullmatch(r"(?:#[\w\u200c]+[ \t]*)+", line))
    return "\n\n".join(part for part in (prose, hashtags) if part), basis


_CAPTION_STYLE = (
    ("گفت‌وگوی اختصاصی انجام داده است", "گفت‌وگوی اختصاصی داشته"),
    ("گفت‌وگو کرده است", "گفت‌وگو کرده"),
    ("توضیحاتی ارائه کرد", "توضیح داد"),
    ("اظهار داشت", "گفت"),
)
_CAPTION_GENERIC_TAGS = {
    "فوتبال", "فوتبال ایران", "فوتبال جهان", "لیگ برتر", "لیگ برتر ایران",
    "ویدیو", "ویدئو", "ویدیوی داخلی", "خبر ورزشی", "اخبار ورزشی", "حواشی فوتبال",
}
_CAPTION_TOPICS = ("کارشناسی داوری", "نقل و انتقالات", "نشست خبری", "لیگ نخبگان آسیا",
                   "تیم ملی امید", "تیم ملی جوانان", "تیم ملی")


def plain_caption_style(description):
    # Do not rewrite quotations, hashtag lines, or retained source links.
    lines = []
    for line in description.splitlines():
        if not re.search(r'[«»"“”#]|https?://', line):
            bits = re.split(r"(?<=[.!؟])\s+", line)
            for i, sentence in enumerate(bits):
                if ":" not in sentence:
                    interview = ("گفت‌وگوی اختصاصی انجام داده است" in sentence
                                 or "گفت‌وگو کرده است" in sentence)
                    for formal, plain in _CAPTION_STYLE:
                        sentence = re.sub(rf"(?<!\w){re.escape(formal)}(?!\w)", plain, sentence)
                    if interview:
                        sentence = re.sub(r"\bپیش از\b", "قبل از", sentence)
                        sentence = re.sub(r"\bپس از\b", "بعد از", sentence)
                    bits[i] = sentence
            line = " ".join(bits)
        lines.append(line)
    return "\n".join(lines)


def caption_hashtags(description, source_title, editorial, is_short):
    """Keep up to three distinct verified topics even when the model returns none."""
    lines = description.splitlines()
    existing = [tag for line in lines if re.fullmatch(r"(?:#[\w\u200c]+[ \t]*)+", line.strip())
                for tag in line.split()]
    # No raw tag list or site-wide promotion is evidence for an entity.
    valid_title = source_title if not contains_source_instruction(source_title) else ""
    editorial = editorial or ""
    facts = description_facts(editorial, valid_title)
    evidence = " CAPTION_BOUNDARY ".join(part for part in [valid_title, *facts] if part)
    source_words = " " + " ".join(words(evidence)) + " "
    clubs = sorted(set(IRANIAN_DOMESTIC_CLUBS), key=lambda x: (-len(words(x)), -len(x), x))
    # Match the most specific club name first, without also adding its prefix.
    club_hits = []
    for club in clubs:
        phrase = " " + " ".join(words(club)) + " "
        if phrase.strip() and phrase in source_words and not any(
                phrase in " " + " ".join(words(found)) + " " for found in club_hits):
            club_hits.append(club)
    actor = _DESCRIPTION_SPEAKER.fullmatch(valid_title)
    person = actor["name"] if actor and not _DESCRIPTION_NON_SPEAKER.match(actor["name"]) else ""
    if not 2 <= len(words(person)) <= 4 or re.search(
            r"\b(?:هوادار|هواداران|مربی|بازیکن|سرمربی|مدیر|داور|تیم|باشگاه)\b", person):
        person = ""
    request = _ATTRIBUTED_REQUEST.fullmatch(valid_title)
    recipient = request["recipient"] if request and _request_prose(valid_title) else ""
    proposals = [*existing, person, recipient, *club_hits, *_CAPTION_TOPICS]
    specific = []
    seen_aliases = set()
    for tag in source_phrases(proposals, evidence, hashtags=True):
        phrase = " ".join(words(tag))
        if (phrase in _CAPTION_GENERIC_TAGS
                or any(phrase != " ".join(words(found)) and
                       f" {phrase} " in " " + " ".join(words(found)) + " " for found in club_hits)
                or (phrase == "تیم ملی" and any(term in source_words for term in
                                                (" تیم ملی امید ", " تیم ملی جوانان ")))):
            continue
        alias = "".join(words(unicodedata.normalize("NFKC", tag)))
        if alias not in seen_aliases:
            specific.append(tag)
            seen_aliases.add(alias)
    visible = ["#فوتبالی", *specific[:3], *(["#Shorts"] if is_short else [])]
    prose = "\n".join(line for line in lines
                      if not re.fullmatch(r"(?:#[\w\u200c]+[ \t]*)+", line.strip())).strip()
    return "\n\n".join(part for part in (prose, " ".join(visible)) if part)


def programme_label(headline, category):
    if category == "POSHTE_KHAT" or POSHTE_KHAT_TITLE_RE.search(headline):
        return POSHTE_KHAT_TITLE
    if category == "VIDEOCAST":
        return next((name for name in VIDEOCAST_KEYWORDS if name.casefold() in headline.casefold()), "ویدیوکست فوتبالی")
    return ""


def fit_headline(headline, category):
    """Keep the source intact, or cut only at its own clear section boundary."""
    if not headline:
        return ""
    brand = programme_label(headline, category)
    if brand == POSHTE_KHAT_TITLE:
        had_name = bool(POSHTE_KHAT_TITLE_RE.search(headline))
        headline = canonicalize_poshte_khat(headline, programme=category == "POSHTE_KHAT" or had_name)
        if brand not in headline:
            if had_name:
                brand = ""  # The occurrence was protected or an ordinary literal phrase.
            else:
                headline = f"{brand} | {headline}"
    if len(headline) <= YOUTUBE_TITLE_LIMIT:
        return headline if readable_headline(headline) else ""
    if _UNSAFE_CUT.search(headline) or _QUALIFIED.search(headline):
        return ""
    if apposition := _REEL_APPOSITION.match(headline):
        topic = apposition["topic"].replace(" و به‌یادماندنی", "", 1)
        if readable_headline(topic):
            return topic
    # A lone headline or a trailing qualification is never cut mid-statement.
    parts = re.split(r"\s+\|\s+", headline)
    for end in range(len(parts) - 1, 0, -1):
        prefix = " | ".join(parts[:end]).strip()
        if not prefix or prefix.endswith((':', '：', '،', '…')) or prefix.split()[-1] in _INCOMPLETE_END:
            continue
        if brand and brand.casefold() not in prefix.casefold():
            prefix = f"{brand} | {prefix}"
        if readable_headline(prefix):
            return prefix
    return ""


def contains_source_instruction(text):
    return bool(_INSTRUCTIONS.search(text or ""))


def evidence(title, description, category, is_short):
    headline = pilot.clean(title)
    description = (description or "").strip()
    if contains_source_instruction(title):
        headline = ""
    if contains_source_instruction(description):
        description = ""
    scores = {(int(home), int(away)) for home, away in _SCORE.findall(headline + " " + description)}
    if len(scores) > 1:
        headline = " ".join(_SCORE.sub("", headline).split())
        description = ""
    if category == "SUMMARY" and headline:
        headline = pilot.options(headline, "", category)[0]
    headline = fit_headline(headline, category)
    titles = [headline] if headline else []
    if category != "SUMMARY" and headline:
        variant = pilot.source_title_variant(headline)
        if variant:
            titles.append(variant[0])
        actor = _ACTOR.fullmatch(headline)
        if actor and not _QUALIFIED.search(headline):
            label, person, moment = actor.groups()
            titles.append(f"{person} | {label} {moment}")

    pieces = _SENTENCE.split(description)
    context = []
    # Keep attribution and uncertainty together as a single selectable block.
    if _QUALIFIED.search(headline + " " + description):
        block, _ = pilot.source_description_variant(headline, headline, description)
        if block:
            context.append(block)
    else:
        for part in pieces[:8]:
            if re.match(r"^(?:او|وی|ایشان|آنها|آن‌ها|این خبر)(?:\s|،)", part):
                continue
            block, _ = pilot.source_description_variant(headline, headline, part)
            if block:
                context.append(block)

    titles = list(dict.fromkeys(t for t in titles if len(t) <= YOUTUBE_TITLE_LIMIT))
    return {
        "category": category or "VIDEO", "is_short": bool(is_short),
        "titles": titles,
        "context": list(dict.fromkeys(context)),
    }


def words(text):
    text = text.replace("ي", "ی").replace("ك", "ک")
    return re.findall(r"[^\W_]+", text.casefold())


def source_phrases(proposals, source, *, hashtags=False):
    if not isinstance(proposals, list):
        return
    source = " " + " ".join(words(source)) + " "
    seen = set()
    for raw in proposals[:12]:
        if not isinstance(raw, str) or len(raw) > 50 or ("#" in raw and not hashtags):
            continue
        parts = words(raw)
        if not 1 <= len(parts) <= 4 or set(parts) & _TREND or not re.search(r"[آ-ی]", raw):
            continue
        phrase = " ".join(parts)
        if (phrase in seen or phrase in {"فوتبالی", "footballi"}
                or not pilot.description_terms(phrase) or f" {phrase} " not in source):
            continue
        seen.add(phrase)
        yield ("#" + "_".join(parts)) if hashtags else phrase


def build(selection, choices, *, hashtag_facts=()):
    """Reject invented index selections and validate visible/hidden keywords separately."""
    if not isinstance(selection, dict):
        return None
    title_index = selection.get("title")
    context_indexes = selection.get("context")
    titles, available = choices["titles"], choices["context"]
    if (type(title_index) is not int or not 0 <= title_index < len(titles)
            or not isinstance(context_indexes, list) or len(context_indexes) > 2
            or any(type(i) is not int or not 0 <= i < len(available) for i in context_indexes)):
        return None
    title = titles[title_index]
    context = " ".join(available[i] for i in sorted(set(context_indexes)))
    context, _ = pilot.source_description_variant(title, titles[0], context)
    source = " ".join((title, titles[0], context or ""))
    hashtag_source = " CAPTION_BOUNDARY ".join((source, *hashtag_facts))
    topic_hashtags = list(source_phrases(selection.get("hashtags"), hashtag_source, hashtags=True))
    visible = ["#فوتبالی", *topic_hashtags[:1 if choices["is_short"] else 2]]
    if choices["is_short"]:
        visible.append("#Shorts")
    hidden = [*_BRAND, *list(source_phrases(selection.get("tags"), source))[:6]]
    return {
        "title": title,
        "description": "\n\n".join(part for part in (context, " ".join(visible)) if part),
        "tags": hidden,
    }
