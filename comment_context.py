"""Small, time-bounded first-party evidence for Footballi comment replies."""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from config import HEADERS
from match_title_review import club_mentions
from scrapers import normalize_persian, parse_published_timestamp


TEHRAN = ZoneInfo("Asia/Tehran")
NEWS_URL = "https://footballi.net/news"
MAX_PAGE_BYTES = 2_000_000
NEWS_AGE = timedelta(hours=72)
RESULT_AGE = timedelta(hours=48)
DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
STOP = set("این اون برای خیلی امروز دیروز امشب الان بود شده شده‌است میشه هست آیا باشه بگو بازی مسابقه تیم خبر نتیجه فوتبالی خوب داد گفت دیدگاه نظر میگه ولی چرا چی چیه چقدر چند مرسی همه معلوم باشگاه ممنون لطفا واقعاً واقعا شما ما فقط بعد قبل".split())
_RESULT = re.compile(r"نتیجه|چند\s*چند|چند\s*(?:شد|زدن|زد)|چند\s*تا\s*زد|ک(?:ی|دوم تیم)\s+(?:برد|برنده شد)|کی\s+باخت|برنده\s+کی")
_OTHER_MATCH_DETAIL = re.compile(r"چرا|گلزن|گل(?:\s+(?:اول|دوم|سوم|چهارم|آخر|تساوی|برتری))?\s*(?:رو|را)?\s*کی|کی\s+گل|ترکیب|داور|آفساید|پنالتی|بعدی|ساعت|کی\s+(?:بازی|شروع)")
_UNSUPPORTED_DETAIL_QUESTION = re.compile(
    r"(?:گل(?:\s+رو|\s+را)?\s+کی\s+زد|کی\s+گل\s+زد|گلزن\s+کی|"
    r"(?:کی|چه کسی|کدوم بازیکن)\s+(?:مصدوم شد|اخراج شد|گل زد)|"
    r"(?:چه ساعتی|ساعت چند|چه روزی)\s+(?:بازی|مسابقه)|"
    r"(?:ترکیب|گلزن|داور)\s+(?:کی بود|چی بود|کیه|کیست))"
)
_NEWS_QUESTION = re.compile(r"خبر\s*(?:دار|چی)|آخرین\s+خبر|چه\s+خبری|چه\s+خبر|واقعیت\s+دار|راسته|درسته\s+که|تأیید\s+شد|تایید\s+شد|رسمی\s+شد")
_FACT_LANGUAGE = re.compile(r"\d|ساعت|فردا|امروز|دیشب|دیروز|امشب|الان|هفته\s+(?:بعد|پیش)|نتیجه|بازی بعدی|(?:منتقل|مصدوم|اخراج|تمدید|رسمی|قطعی|کنسل|لغو)\s+شد|گل\s+زد|معرفی\s+شد|(?:برد|باخت)\s+(?:تیم|استقلال|پرسپولیس|سپاهان|تراکتور)")
_UNSAFE_HEADLINE = re.compile(r"\?|؟|شنیده|شایع[هاهٔ]|گمانه|احتمال|ادعا|اتهام|رشوه|جنسی|درگذشت|کشته|توهین|هوش مصنوعی|https?:|@")
# Literal words alone are not evidence of tone: require contrast and a negative cue.
_PRAISE = re.compile(r"بی\s*نقص|عالی|شاهکار|فوق\s*العاده|چه\s+(?:داوری|بازی|عملکرد)|عجب")
_CONTRAST = re.compile(r"فقط|ولی|اما|به\s*جز|حیف")
_NEGATIVE = re.compile(r"نگرفت|ندید|نزد|نشد|نذاشت|نزاشت|اشتباه|افتضاح|خراب|باخت|رد کرد")
_LITERAL_AGREEMENT = re.compile(r"حق با|درست می|دقیقا|دقیقاً|کاملا موافق|(?:واقعا\s+)?عالی|بی\s*نقص|شاهکار|فوق\s*العاده")
_DISCLOSURE = re.compile(r"(?:هوش\s*مصنوعی|چت\s*جی\s*پی\s*تی|\b(?:ربات|روبوت|بات|ai)\b)", re.I)
_QUESTION = re.compile(r"[؟?]|میده|می\s+ده|میدین|می\s+دین|جواب می|هست(?:ی|ه|ین)|می\s?نویسه|مینویسه|جواب.*(?:هوش|ربات|بات)")
_REPLY_TOPIC = re.compile(r"کامنت|ریپلای|جواب|پاسخ|\bهستی\b|\bهستین\b")
_REPORTING = re.compile(r"\bگزارش(?:گر(?:ی|ها|های|ان|ا)?|گری|ها|های|هاش|اش|ش)?\b")
_REPORTING_STANDARD = re.compile(r"\b(?:باید|نباید|بهتره|بهتر است|مهمه|مهم است)\b")
_IMPARTIALITY = re.compile(r"بی\s*طرف(?:ی)?\b|طرفداری\s+نکن")
_REPORTING_STYLE = re.compile(r"\b(?:سبک|هیجان(?:ی)?|(?:پر\s*)?انرژی|لحن|جذاب\s*تر)\b")
_STYLE_QUESTION = re.compile(r"\b(?:چرا|چطور|چجوری)\b|[؟?]")
_STYLE_REASON = re.compile(r"\bچون\b|باعث\s+می|تماشا(?:ی)?\s+بازی.{0,25}جذاب\s*تر")
_REPORTING_FACT_QUESTION = re.compile(
    r"\b(?:کی|چه کسی|کدوم نفر|کدام نفر)\s+گزارش(?:گر\b|\s+(?:کرد|داد|می\s*کنه|می\s*کند))|"
    r"\bگزارشگر(?:\s+\S+){0,5}\s+(?:کی|چه کسی)\s+(?:بود|هست)|"
    r"\b(?:چه ساعتی|کدام شبکه|کدوم شبکه)\b"
)
_REPORTING_RISK = re.compile(
    r"رشوه|تبانی|پول گرفت|توهین|فحش|تهدید|بی\s*شرف|بی\s*ناموس|"
    r"خفه\s*شو|می\s*کشم|بکشمت|ماله\s*کش|\b(?:سگ|حروم|آشغال|دلقک|لعنت|دروغگو|خائن)\b"
)
_TACTICS = re.compile(r"\b(?:پرس|ضدحمله|آفسایدگیری|عمق دفاع|خط دفاع|بازی سازی|دفاع (?:بسته|فشرده)|فاصله خطوط|کناره ها|پاس عمقی)\b")
_COVERAGE = re.compile(r"تدوین|بازپخش|تصویر آهسته|زاویه|صدای (?:گزارشگر|ورزشگاه)|قبل از (?:صحنه|برخورد)|نمای (?:باز|بسته)")
_GENERAL = re.compile(r"\b(?:اگه|اگر|وقتی|معمولا|می تونه|میتونه|می شه|میشه|کمک می کنه)\b")
_UNSUPPORTED = re.compile(r"\b(?:دیدیم|کردیم|قول|حتما|گرفتیم|گذاشتیم|بردیم|باختیم|زدیم|زدن|زدند|بود|شد|کرد|(?<!باز )(?<!عوض )کردن|کردند|خواست|گفت|تصمیم گرفت|قطعا|عمدا)\b")
_FILLER = re.compile(r"هر کسی نظری|سلیقه ایه دیگه|سپاس از همراهی|شایان ذکر|می باشد|نظرات متفاوته|بحث برانگیزه$")

_REPORTING_DRAFTS = {
    "impartiality": (
        ("بی‌طرف موندن توی لحظه‌های حساس، به گزارش اعتبار می‌ده.", ("طرف", "گزارش")),
        ("بی‌طرفی گزارشگر کمک می‌کنه هوادارای هر دو تیم از بازی لذت ببرن.", ("طرفی", "گزارشگر")),
    ),
    "style": (
        ("سبک گزارش سلیقه‌ایه، هیجان برای بعضیا بازی رو جذاب‌تر می‌کنه.", ("سبک", "گزارش", "هیجان", "جذاب")),
        ("بعضیا با انرژی گزارشگر بیشتر از بازی لذت می‌برن، بعضیا نه.", ("انرژی", "گزارشگر")),
        ("بعضیا گزارش هیجانی دوست دارن، بعضیا لحن آروم‌تر.", ("گزارش", "هیجانی", "لحن")),
    ),
}
DISCLOSURE_REPLY = "آره، این جواب خودکاره و ربات فوتبالی از هوش مصنوعی هم کمک می‌گیره."


def public_text(value, limit=220):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"https?://[^\s]+", " ", value, flags=re.I)
    return " ".join(re.sub(r"[<>\x00-\x1f\u202a-\u202e\u2066-\u2069]", " ", value).split())[:limit]


def _norm(value):
    return normalize_persian(value).casefold()


def tokens(value):
    return {word for word in re.findall(r"[^\W\d_]+", _norm(value)) if len(word) >= 3 and word not in STOP}


def _stamp(value):
    stamp = parse_published_timestamp(value)
    try:
        return datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _club_names(name):
    return club_mentions(_norm(name))


def parse_footballi(html, now):
    """Use only the site's structured public state, not comments or promotions."""
    script = BeautifulSoup(html, "html.parser").select_one("script#footballi-state")
    if not script or not script.string:
        return []
    try:
        data = json.loads(script.string)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    try:
        competitions = data["match/tab"]["data"]["competition_matches"]
    except (KeyError, TypeError):
        competitions = []
    facts = {}
    for league in competitions if isinstance(competitions, list) else ():
        if not isinstance(league, dict) or not isinstance(league.get("matches"), list):
            continue
        for match in league["matches"]:
            if not isinstance(match, dict) or match.get("match_ended") is not True:
                continue
            if _norm(public_text(match.get("status"))) not in {"پایان", "اتمام", "تمام شده", "پایان بازی"}:
                continue
            when = _stamp(match.get("timestamp"))
            ident = match.get("match_id")
            home = public_text((match.get("home_team") or {}).get("name_fa"), 65) if isinstance(match.get("home_team"), dict) else ""
            away = public_text((match.get("away_team") or {}).get("name_fa"), 65) if isinstance(match.get("away_team"), dict) else ""
            hs, aws = match.get("home_team_score"), match.get("away_team_score")
            if (not when or not timedelta(0) <= now - when <= RESULT_AGE or type(ident) is not int
                    or not home or not away or home == away or "http" in home + away
                    or not all(type(score) is int and 0 <= score <= 30 for score in (hs, aws))):
                continue
            hp, ap = match.get("home_team_pen"), match.get("away_team_pen")
            shootout = (hp, ap) if all(type(n) is int and 0 <= n <= 40 for n in (hp, ap)) and hp != ap else None
            if home and away:
                facts[f"match-{ident}"] = {"kind": "result", "home": home, "away": away,
                    "score": (hs, aws), "penalties": shootout, "at": when,
                    "source": f"https://footballi.net/match/{ident}"}

    latest = data.get("news/latest?version=2")
    payload = latest.get("data") if isinstance(latest, dict) else None
    news = payload.get("news") if isinstance(payload, dict) else None
    for article in news[:40] if isinstance(news, list) else ():
        if not isinstance(article, dict) or str(article.get("type")) != "2" or article.get("source") != "فوتبالی":
            continue
        published = _stamp(article.get("published_at"))
        title = public_text(article.get("title"), 181)
        try:
            link = article.get("share_link")
            url = urlsplit(link.strip()) if isinstance(link, str) and len(link) <= 500 else urlsplit("")
        except ValueError:
            continue
        if (not published or not timedelta(0) <= now - published <= NEWS_AGE
                or not title or len(title) > 180 or _UNSAFE_HEADLINE.search(title)
                or url.scheme != "https" or url.netloc != "footballi.net"
                or not (route := re.fullmatch(r"/news/r/(\d+)(?:/[^/]*)?/?", url.path))):
            continue
        facts[f"news-{route[1]}"] = {"kind": "news", "title": title,
                                   "summary": public_text(article.get("summary"), 280),
                                   "at": published, "source": f"https://footballi.net/news/r/{route[1]}"}
    return [{"id": key, **fact} for key, fact in facts.items()]


def fetch_facts(deadline):
    remaining = deadline - time.monotonic()
    if remaining < 28:
        return []
    try:
        with requests.get(NEWS_URL, headers={**HEADERS, "Cache-Control": "no-cache"},
                          timeout=(2, 4), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                return []
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                if len(chunks) + len(chunk) > MAX_PAGE_BYTES or deadline - time.monotonic() < 24:
                    return []
                chunks.extend(chunk)
        return parse_footballi(chunks.decode("utf-8", errors="replace"), datetime.now(timezone.utc))
    except (requests.RequestException, OSError, TypeError, ValueError):
        return []


def possible_irony(text):
    text = _norm(text)
    contrast = _CONTRAST.search(text)
    return bool(contrast and _PRAISE.search(text[:contrast.start()]) and _NEGATIVE.search(text[contrast.end():]))


def reporting_feedback_topic(text):
    text = _norm(text)
    if (not _REPORTING.search(text) or _REPORTING_RISK.search(text)
            or _REPORTING_FACT_QUESTION.search(text) or possible_irony(text)):
        return ""
    # Reply to the independent professional standard, never to an alleged
    # incident elsewhere in the comment.
    for clause in re.split(r"[.!؟?؛]", text):
        if _REPORTING.search(clause) and _REPORTING_STANDARD.search(clause) and _IMPARTIALITY.search(clause):
            return "impartiality"
    if _REPORTING_STYLE.search(text) and (_STYLE_QUESTION.search(text) or _STYLE_REASON.search(text)
                                         or _REPORTING_STANDARD.search(text)):
        return "style"
    return ""


# Closed, whole-term equivalences only. The second expression requires a
# relevant explanatory detail beyond merely naming the same subject.
_FOOTBALL_TERMS = (
    (r"گلر|دروازه ?بان", r"فضای?|دفاع|محوطه|زاویه|خروج"),
    (r"ضد ?حمله", r"فضای?|دفاع|مسیر|هافبک|سرعت"),
    (r"پاس (?:عمقی|تو عمق|در عمق)", r"دفاع|مهاجم|فضای?|مدافع"),
    (r"بازپخش|تکرار صحنه", r"زاویه|برخورد|تماس|حرکت|لحظه"),
    (r"(?:تصویر|نمای|صحنه) آهسته", r"زاویه|برخورد|تماس|حرکت|لحظه"),
    (r"پنالتی", r"زاویه|برخورد|تماس|شدت|محوطه"),
    (r"هافبک", r"دفاع|پاس|فضای?|ضد ?حمله|پرس"),
)


def _equivalent_anchor(source, draft, anchor, tone):
    if (tone not in {"LITERAL", "SARCASM"} or not _GENERAL.search(draft)
            or _UNSUPPORTED.search(draft) or _club_names(draft)
            or re.search(r"کُ?ل کُ?ل|لنگی|کیسه کش|شرط بندی|تبلیغ|ربات|https?://|@", source)
            or re.search(r"[.!؟?؛]\s*\S|مصدوم|اخراج|تبانی|به گفته|طبق گفته|قطعی|پنالتیه", draft)
            or re.search(r"\b(?:داد|داده|گرفتن|گرفت|باید|حتما|می بریم|بهترین|بدترین|برد|باخت|تبانی)\b", draft)
            or _LITERAL_AGREEMENT.search(draft)):
        return False
    for term, detail in _FOOTBALL_TERMS:
        pattern = rf"(?<!\w)(?:{term})(?: ?ها(?:ی)?)?(?!\w)"
        if re.fullmatch(pattern, anchor):
            return bool(re.search(rf"(?<!\w){re.escape(anchor)}(?!\w)", source) and re.search(pattern, draft)
                        and re.search(rf"\b(?:{detail})\b", draft))
    return False


def intent_of(text):
    text = _norm(text)
    if _DISCLOSURE.search(text) and _QUESTION.search(text) and _REPLY_TOPIC.search(text):
        return "disclosure"
    if possible_irony(text):
        return "conversation"
    # A complete general question about tactical effects is not a score query.
    if re.fullmatch(r"(?:پرس(?: از جلو| شدید)?|دفاع فشرده|پاس عمقی) چه نتیجه ?ای داره ?[؟?]?", text):
        return "tactics"
    if _RESULT.search(text) and not _OTHER_MATCH_DETAIL.search(text):
        return "result"
    if _NEWS_QUESTION.search(text):
        return "news"
    if _REPORTING.search(text) and _REPORTING_FACT_QUESTION.search(text):
        return "reporting_fact"
    if _UNSUPPORTED_DETAIL_QUESTION.search(text):
        return "unverified_detail"
    if reporting_feedback_topic(text):
        return "reporting_feedback"
    # These hints never displace evidence, disclosure or irony checks.
    if _COVERAGE.search(text):
        return "coverage"
    if _TACTICS.search(text):
        return "tactics"
    return "conversation"


def matching_facts(facts, text, video_title, comment_at, video_at, now):
    intent = intent_of(text)
    if intent == "result":
        question_clubs = _club_names(text)
        video_clubs = _club_names(video_title)
        if comment_at is None or not 0 <= (now - comment_at).total_seconds() <= 48 * 3600:
            return []
        words = _norm(text)
        if "امروز" in words or "امشب" in words or "دیروز" in words or "دیشب" in words:
            day = comment_at.astimezone(TEHRAN).date() - timedelta(days=int("دیروز" in words or "دیشب" in words))
            if not question_clubs and (not video_at or not 0 <= (now - video_at).total_seconds() <= 48 * 3600):
                return []
            wanted = question_clubs or video_clubs
            date_ok = lambda at: at.astimezone(TEHRAN).date() == day
        else:
            wanted = question_clubs | video_clubs
            if len(wanted) != 2 or not video_at or not timedelta(0) <= now - video_at <= RESULT_AGE:
                return []
            date_ok = lambda at: abs(video_at - at) <= timedelta(hours=24)
        if not wanted or len(wanted) > 2:
            return []
        matches = [f for f in facts if f["kind"] == "result" and date_ok(f["at"])
                   and wanted <= (_club_names(f["home"]) | _club_names(f["away"]))]
        return matches if len(matches) == 1 else []
    if intent == "news":
        if comment_at is None or not timedelta(0) <= now - comment_at <= timedelta(hours=24):
            return []
        terms = tokens(text)
        clubs = _club_names(text)
        scored = []
        for f in facts:
            if f["kind"] != "news":
                continue
            title_terms = tokens(f["title"])
            score = len(terms & title_terms)
            if score >= 2 and (not clubs or clubs <= _club_names(f["title"])):
                scored.append((score, f))
        scored.sort(key=lambda hit: (hit[0], hit[1]["at"]), reverse=True)
        return [f for score, f in scored[:3] if score == scored[0][0]]
    return []


def evidence_prompt(fact):
    if fact["kind"] == "result":
        return {"id": fact["id"], "date_tehran": fact["at"].astimezone(TEHRAN).date().isoformat(),
                "home": fact["home"], "away": fact["away"], "final_score": fact["score"],
                "penalties": fact["penalties"]}
    return {"id": fact["id"], "reported_at": fact["at"].isoformat(), "headline": fact["title"],
            "summary": fact["summary"]}


def render_fact(fact):
    if fact["kind"] == "news":
        return "فوتبالی این خبر رو منتشر کرده: " + fact["title"]
    hs, aws = fact["score"]
    reply = f"بازی با این نتیجه تموم شد: {fact['home']} {hs}، {fact['away']} {aws}."
    if fact["penalties"]:
        hp, ap = fact["penalties"]
        reply += f" توی پنالتی‌ها هم {fact['home']} {hp}، {fact['away']} {ap}."
    return reply.translate(DIGITS)


def _specific_clarification(source, draft):
    # A question may identify a missing scene, never append a poll to an answer.
    if re.search(r"\d|دقیقه|نیمه|چرا|چطور|فرق|تفاوت|قانون", source):
        return False
    question = re.fullmatch(
        r"(?:منظورت )?کدوم (پنالتی|صحنه|برخورد|خطا|کارت زرد) (?:رو می گی|رو می گین|بود|هست)[؟?]", draft)
    if not question or question[1] not in source:
        return False
    return bool(re.search(r"\b(?:اون|کدوم|چند|دو|سه|توضیح|منظورم)\b", source))


def draft_issue(text, reply, anchor, tone, *, counts=None):
    """First failed local check, using only fixed labels safe for diagnostics."""
    if not isinstance(tone, str) or tone not in {"LITERAL", "SARCASM", "BANTER"}:
        return "draft_tone"
    if not isinstance(anchor, str):
        return "draft_missing_anchor"
    if not isinstance(reply, str) or not re.search(r"[آ-ی]", reply):
        return "draft_missing_text"
    if not 3 <= len(reply.split()) <= 18 or len(reply) > 170:
        return "draft_length"
    normalized = _norm(reply)
    if (re.search(r"[؟?]|نظرت(?:ون)? چیه|نظر شما چیه|شما چی|موافقی|فکر می کنین چی|تو چی می گی|نظرت رو بگو|نظرتون رو بگین", normalized)
            and not _specific_clarification(_norm(text), normalized)):
        return "draft_filler"
    if re.search(r"\b(?:کارت زرد|پنالتی|اخراج|آفساید)\b", normalized) and re.search(
            r"\b(?:گرفت|داد|نداد|نگرفت|درست بود|اشتباه بود|حقش بود|پنالتیه|قطعا|صد درصد|درسته|اشتباهه|باید می گرفت|باید می داد)\b", normalized):
        return "draft_fact"
    if (_FILLER.search(normalized.rstrip(" .!؟"))
            or re.search(r"نظر(?:ها|های|ات) (?:مختلف|متفاوت)|هر کسی (?:یه )?نظر|بحث برانگیز بود$", normalized.rstrip(" .!؟"))):
        return "draft_filler"
    if _club_names(reply) - _club_names(text):
        return "draft_new_club"
    intent = intent_of(text)
    anchor = _norm(anchor).strip(' «»"“”.,،!؟?')
    source = _norm(text)
    shared = tokens(text) & tokens(reply)
    equivalent = (intent in {"tactics", "coverage", "conversation"} and anchor not in shared
                  and _equivalent_anchor(source, normalized, anchor, tone))
    if intent in {"tactics", "coverage"}:
        # A general mechanism can be explained without reconstructing a play.
        topic = _TACTICS if intent == "tactics" else _COVERAGE
        if (tone != "LITERAL" or _REPORTING_RISK.search(_norm(text))
                or not any(tokens(m[0]) & tokens(reply) or (equivalent and tokens(m[0]) & tokens(anchor))
                           for m in topic.finditer(source))
                or not _GENERAL.search(normalized) or _UNSUPPORTED.search(normalized)
                or not (tokens(reply) - tokens(text) - {"تونه", "وقتی", "اگه", "اگر", "میشه", "میتونه"})):
            return "draft_mechanism"
    ironic = possible_irony(text)
    if _REPORTING_RISK.search(_norm(text)):
        return "draft_risk"
    if ironic and tone != "SARCASM":
        return "draft_tone"
    if tone == "SARCASM" and (_LITERAL_AGREEMENT.search(normalized) or _NEGATIVE.search(normalized)
                              or re.search(r"^(?:آره|اره|بله|موافقم)\b", normalized)):
        return "draft_tone"
    if _FACT_LANGUAGE.search(normalized):
        return "draft_fact"
    if ("http" in normalized or "@" in normalized
            or re.search(r"\b(?:قول می دم|قول می دیم|حتما می ذاریم|کاملا موافقم|حق با توئه)\b", normalized)
            or _REPORTING_RISK.search(normalized)
            or re.search(r"(?:گل رو زد|گل زدند|گل شد|داور اشتباه کرد|پنالتی بود|آفساید بود|من آدمم|من ادمینم|ما دیدیم|همراه گرامی|نظر ارزشمند|درست می\s*گی|دقیقا|حق با شما|ممنون از نظرت|"
                         r"خودم|دیدم|ما رفتیم|من اونجا|من انسان|من ربات نیستم|پیگیری می\s*کنیم)", normalized)):
        return "draft_risk"
    if normalized == source or (_DISCLOSURE.search(normalized) and intent != "disclosure"):
        return "draft_echo_or_identity"
    # A quoted word or short Persian compound can normalize to multiple
    # tokens. Require the entire phrase on both sides, never a guessed anchor.
    if not anchor:
        return "draft_missing_anchor"
    if intent == "conversation" and _club_names(anchor):
        return "draft_club_only"
    if anchor in shared:
        return ""
    if (intent in {"coverage", "tactics", "conversation"}
            and 2 <= len(anchor.split()) <= 3 and len(tokens(anchor) & shared) >= 2
            and not _DISCLOSURE.search(normalized)):
        phrase = r"(?<!\w)" + re.escape(anchor) + r"(?!\w)"
        if re.search(phrase, source) and re.search(phrase, normalized):
            if intent != "conversation" or (_GENERAL.search(normalized) and not _UNSUPPORTED.search(normalized)):
                return ""
    if equivalent:
        if counts is not None:
            counts.count("draft_equivalent_anchor", intent)
        return ""
    return "draft_anchor_mismatch"


def conversational_reply(text, reply, anchor, tone):
    return not draft_issue(text, reply, anchor, tone)


def reporting_feedback_reply(text, proposed, tone, used, *, anchor=None):
    """Keep an approved engagement on the general topic and within the usual gate."""
    if tone != "LITERAL":
        return ""
    topic = reporting_feedback_topic(text)
    # A tailored reply must remain a viewer-attributed observation, or a
    # general professional principle. Never endorse a specific allegation or
    # claim a motive on the outlet's behalf.
    normalized = _norm(proposed)
    attributed = re.match(r"^(?:منظورت اینه که|میگی که|به نظرت|از دید تو)\s", normalized)
    # New content words are limited to generic attribution and style
    # vocabulary, so a new player/team/event cannot enter a paraphrase.
    allowed = set("منظورت اینه میگی میگی‌که دید نظرت باید نباید بهتر باشه میداشت داشت داشته می‌داشت بشه پرهیجان هیجان بیشتری کمتر بیشتر انرژی پرانرژی لحن".split())
    source_words = tokens(text)
    if (topic and proposed not in used and attributed
            and _REPORTING_STANDARD.search(normalized)
            and len(source_words & tokens(proposed)) >= 2
            and not (tokens(proposed) - source_words - allowed)
            and not _REPORTING_RISK.search(normalized)
            and not re.search(r"مدیر|سردبیر|کانال|فوتبالی|ما\s|من\s|چون|عمدا|عمدی", normalized)
            and conversational_reply(text, proposed, anchor, tone)):
        return proposed
    if attributed:
        return ""  # Do not replace a failed specific paraphrase with a stock summary.
    if topic == "style" and re.search(r"\bگزارش گل\b", _norm(text)):
        # Don't swap a specific request for a generic taste-in-commentary answer.
        match = re.fullmatch(
            r"(?:به نظرم )?(?:سبک )?گزارش گل ([آ-ی ]{3,32}) باید هیجان بیشتری "
            r"(?:داشت|می داشت|داشته باشه)[.!]?", _norm(text))
        if match and match[1] in _club_names(text):
            reply = f"هیجان گزارش می‌تونه حس گل {match[1]} رو بهتر منتقل کنه."
            if reply not in used and conversational_reply(text, reply, "گزارش", tone):
                return reply
        return ""
    drafts = _REPORTING_DRAFTS.get(topic, ())
    # Prefer the approved wording when supplied. Otherwise try the small local
    # set without another model request or bypassing batch deduplication.
    for reply, anchors in sorted(drafts, key=lambda draft: draft[0] != proposed):
        if reply not in used and any(conversational_reply(text, reply, anchor, tone) for anchor in anchors):
            return reply
    return ""
