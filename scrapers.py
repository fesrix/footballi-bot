# -*- coding: utf-8 -*-
import os
import re
import json
import time
import shutil
import inspect
import hashlib
import instagram_cover
import instagram_audio
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit
from originals_policy import source_key, official_reel, prohibited, review_prohibited
from source_packaging import instagram_caption_headline, speaker_quote_title

from ai_tasks import TASKS
from config import (
    ARVAN_BASE_URL, ARVAN_FALLBACK_MODELS,
    PROTO,
    HEADERS,
    ENTRY_URLS,
    FOREIGN_BLACKLIST,
    IRANIAN_DOMESTIC_CLUBS,
    IRANIAN_SAFE_SHOWS,
    IRANIAN_FOOTBALL_ENTITIES,
    IRANIAN_DOMESTIC_CLUBS,
    APIFY_COOLDOWN_HOURS,
    LIVE_SCORES_URL,
    LIVE_SCORES_PARSER_VERSION,
)

MAX_VIDEO_ID_AGE_GAP = 650
MIN_ABSOLUTE_VIDEO_ID = 1073500
TEHRAN = ZoneInfo("Asia/Tehran")
LIVE_TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*[:٫.]\s*([0-5]\d)(?!\d)")
LIVE_STATUS_WORDS = {"پایان", "لغو", "تعویق", "زنده", "درحال برگزاری", "در حال برگزاری"}
LIVE_GENERIC_WORDS = {"بیشتر", "امروز", "فردا", "دیروز", "نتایج زنده", "پخش زنده"}
LAST_LIVE_SCORES_STATUS = "unknown"

CURATOR_PROMPT = TASKS["curator"].prompt


def normalize_persian(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"[\u064B-\u065F\u0670]", "", text)
    text = text.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    persian_digits = "۰۱۲۳۴۵۶۷۸۹"
    arabic_digits = "٠١٢٣٤٥٦٧٨٩"
    for i in range(10):
        text = text.replace(persian_digits[i], str(i)).replace(arabic_digits[i], str(i))
    return re.sub(r"\s+", " ", text).strip()


def _live_team_is_iranian(team: str) -> bool:
    normalized = normalize_persian(team).casefold()
    return any(normalize_persian(entity).casefold() in normalized
               for entity in IRANIAN_DOMESTIC_CLUBS + ["ایران", "تیم ملی"])


def _live_fixture_id(home: str, away: str, kickoff_at: str) -> str:
    raw = "|".join(normalize_persian(value).casefold() for value in (home, away, kickoff_at))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _live_status(text: str) -> str:
    normalized = normalize_persian(text)
    if "لغو" in normalized:
        return "cancelled"
    if "تعویق" in normalized:
        return "postponed"
    if "پایان" in normalized:
        return "finished"
    if "زنده" in normalized or "درحال برگزاری" in normalized or "در حال برگزاری" in normalized:
        return "live"
    return "scheduled"


def parse_live_fixtures_html(html: str, now=None) -> list:
    """Extract today's Iranian fixtures from the official Footballi page."""
    now = now or datetime.now(TEHRAN)
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()

    fixtures = []
    seen = set()

    def append_fixture(block, home, away, text, kickoff):
        home, away = normalize_persian(home), normalize_persian(away)
        if not home or not away or not (_live_team_is_iranian(home) or _live_team_is_iranian(away)):
            return
        heading = block.find_previous(["h2", "h3", "h4"])
        competition = normalize_persian(heading.get_text(" ", strip=True)) if heading else ""
        fixture_id = _live_fixture_id(home, away, kickoff.isoformat())
        if fixture_id in seen:
            return
        seen.add(fixture_id)
        fixtures.append({
            "fixture_id": fixture_id,
            "home_team": home,
            "away_team": away,
            "competition": competition,
            "kickoff_at": kickoff.isoformat(),
            "status": _live_status(text),
            "source_url": LIVE_SCORES_URL,
            "fetched_at": now.isoformat(),
            "parser_version": LIVE_SCORES_PARSER_VERSION,
        })

    # The rendered page exposes one /match/ link followed by a compact team
    # container. This is more stable than relying on CSS class names.
    for link in soup.select("a[href*='/match/']"):
        block = link.parent
        if not block:
            continue
        text = normalize_persian(block.get_text(" ", strip=True))
        names = [normalize_persian(image.get("alt", ""))
                 for image in block.find_all("img") if normalize_persian(image.get("alt", ""))]
        if len(names) < 2:
            names = [normalize_persian(anchor.get_text(" ", strip=True))
                     for anchor in block.find_all("a")
                     if normalize_persian(anchor.get_text(" ", strip=True)) not in LIVE_GENERIC_WORDS]
        if len(names) < 2:
            continue
        kickoff = None
        start_meta = block.find("meta", attrs={"itemprop": "startDate"})
        if start_meta and start_meta.get("content"):
            try:
                kickoff = datetime.fromisoformat(
                    start_meta["content"].replace("Z", "+00:00")
                ).astimezone(TEHRAN)
            except (TypeError, ValueError, OverflowError):
                kickoff = None
        if kickoff is None:
            time_match = LIVE_TIME_RE.search(text)
            kickoff = (now.replace(hour=int(time_match.group(1)), minute=int(time_match.group(2)),
                                   second=0, microsecond=0) if time_match else now)
        append_fixture(block, names[0], names[-1], text, kickoff)

    blocks = []
    for element in soup.find_all(["article", "li", "section", "div"]):
        classes = " ".join(element.get("class", []))
        marker = f"{classes} {element.get('id', '')}".casefold()
        text = normalize_persian(element.get_text(" ", strip=True))
        if LIVE_TIME_RE.search(text) and any(word in marker for word in ("match", "game", "fixture", "event", "score")):
            blocks.append(element)
    if not blocks:
        blocks = [node.parent for node in soup.find_all(string=LIVE_TIME_RE)]

    for block in blocks:
        text = normalize_persian(block.get_text(" ", strip=True))
        match = LIVE_TIME_RE.search(text)
        if not match:
            continue
        hour, minute = int(match.group(1)), int(match.group(2))
        kickoff = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        anchors = []
        for anchor in block.find_all("a"):
            value = normalize_persian(anchor.get_text(" ", strip=True))
            if value and value not in LIVE_GENERIC_WORDS and value not in LIVE_STATUS_WORDS:
                if value not in anchors:
                    anchors.append(value)
        if len(anchors) < 2:
            # Some rendered versions use image alt text instead of anchor text.
            anchors = [normalize_persian(tag.get("alt", "")) for tag in block.find_all(["img", "input"])
                       if normalize_persian(tag.get("alt", ""))]
        if len(anchors) < 2:
            continue
        append_fixture(block, anchors[0], anchors[1], text, kickoff)
    return fixtures


def _render_live_scores_html() -> str:
    chrome_path = find_system_chrome()
    if not chrome_path:
        return ""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome_path, headless=True,
                                        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="fa-IR")
            page.goto(LIVE_SCORES_URL, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)
            html = page.content()
            browser.close()
            return html
    except Exception as exc:
        print(f"[LIVE-SCORES-WARN] Browser fallback failed: {type(exc).__name__}")
        return ""


def fetch_live_fixtures(now=None, session=None) -> list:
    global LAST_LIVE_SCORES_STATUS
    now = now or datetime.now(TEHRAN)
    req = session or requests
    html = ""
    http_ok = False
    try:
        response = req.get(LIVE_SCORES_URL, headers=HEADERS, timeout=12)
        if response.status_code == 200:
            html = response.text
            http_ok = True
    except Exception as exc:
        print(f"[LIVE-SCORES-WARN] HTTP fetch failed ({type(exc).__name__}).")
    fixtures = parse_live_fixtures_html(html, now=now)
    if not fixtures:
        fixtures = parse_live_fixtures_html(_render_live_scores_html(), now=now)
    LAST_LIVE_SCORES_STATUS = "ok" if fixtures or http_ok else "failed"
    print(f"[LIVE-SCORES] Parsed {len(fixtures)} Iranian fixtures from {LIVE_SCORES_URL}.")
    return fixtures


def extract_numeric_id(url: str) -> int:
    m = re.search(r"/video/(\d+)", str(url))
    return int(m.group(1)) if m else 0


def pick_highest_quality_mp4(mp4_list: list) -> str:
    if not mp4_list:
        return ""
    def quality_score(url: str) -> int:
        u = url.lower()
        if "1080" in u or "fhd" in u:
            return 4
        if "720" in u or "_hd" in u or "-hd" in u:
            return 3
        if "480" in u or "360" in u or "240" in u or "_sd" in u:
            return 1
        return 2
    return sorted(mp4_list, key=quality_score, reverse=True)[0]


def parse_published_timestamp(value):
    """Return UTC epoch seconds for source ISO dates or Unix timestamps."""
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            timestamp = float(value)
            return timestamp if 0 < timestamp < 1e11 else None
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        # A source date without an offset is ambiguous; use other evidence.
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def is_video_too_old(title: str, page_text_sample: str = "", video_id: int = 0,
                     max_site_id: int = 0, published_at=None) -> bool:
    timestamp = parse_published_timestamp(published_at)
    if timestamp is not None:
        return time.time() - timestamp > 48 * 3600

    if video_id > 0:
        if video_id < MIN_ABSOLUTE_VIDEO_ID:
            return True
        if max_site_id > MIN_ABSOLUTE_VIDEO_ID and (max_site_id - video_id) > MAX_VIDEO_ID_AGE_GAP:
            return True

    norm_t = normalize_persian(title).lower()
    norm_page = normalize_persian(page_text_sample).lower()

    old_years = ["1398", "1399", "1400", "1401", "1402", "1403", "1404", "2020", "2021", "2022", "2023", "2024", "2025"]
    for y in old_years:
        if y in norm_t:
            return True

    if any(old_unit in norm_page for old_unit in ["هفته پیش", "ماه پیش", "سال پیش"]):
        return True

    m_hours = re.search(r"(\d+)\s*ساعت پیش", norm_page)
    if m_hours and int(m_hours.group(1)) > 48:
        return True

    m_days = re.search(r"(\d+)\s*روز پیش", norm_page)
    if m_days and int(m_days.group(1)) > 2:
        return True

    return False


def is_match_broadcast_footage(norm_title: str) -> bool:
    match_words = [
        "خلاصه بازی", "خلاصه دیدار", "خلاصه مسابقه", "هایلایت بازی", "بازی کامل",
        "گل اول", "گل دوم", "گل سوم", "گل چهارم", "گل پنجم", "گل های بازی",
        "گلهای بازی", "گل های برتر", "گلهای برتر", "گل برتر", "پاس گل های برتر",
        "پاس گلهای برتر", "تمام گل های", "ضربات پنالتی بازی", "شبیه سازی گل",
        "سوپرگل", "دیدارهای لیگ", "نوستالژی",
    ]
    if any(normalize_persian(w).lower() in norm_title for w in match_words):
        return True
    if re.search(r"(?:^|\s)گل\s+\S+.*\s+(?:به|مقابل|برابر)\s+\S+", norm_title):
        return True
    editorial = any(w in norm_title for w in ["تحلیل", "بررسی", "کارشناسی", "مصاحبه", "ویدیوکست", "پشت خط"])
    return not editorial and bool(re.search(r"(?:^|\s)(?:گل|مهار|سیو|هایلایت|highlights|goals?)\b", norm_title))


def is_foreign_or_blacklisted(title: str, desc: str = "") -> bool:
    clean_title = re.sub(r"\|.*$", "", title).strip()
    norm_title = normalize_persian(clean_title).lower()

    norm_context = normalize_persian(f"{title} {desc}").lower()
    if is_match_broadcast_footage(norm_title):
        for bad_word in FOREIGN_BLACKLIST:
            if normalize_persian(bad_word).lower() in norm_context:
                return True
        has_iranian_club = any(
            normalize_persian(club).lower() in norm_title
            for club in IRANIAN_DOMESTIC_CLUBS + ["لیگ برتر ایران", "لیگ آزادگان", "جام حذفی", "فوتبال ایران"]
        )
        return not has_iranian_club


    return False


def is_strictly_domestic_short(title: str, desc: str = "") -> bool:
    norm_full = normalize_persian(f"{title} {desc}").lower()
    if is_match_broadcast_footage(norm_full):
        for bad_word in FOREIGN_BLACKLIST:
            if normalize_persian(bad_word).lower() in norm_full:
                return False
    return not is_foreign_or_blacklisted(title, desc)


def ai_judge_videos(candidates: list, state: dict = None) -> list:
    if not candidates:
        return []

    rejected_list = state.setdefault("rejected_urls", []) if state is not None else []
    rejected_set = set(rejected_list)

    safe_candidates = []
    for c in candidates:
        norm_t = normalize_persian(c["title"]).lower()
        if is_match_broadcast_footage(norm_t) and is_foreign_or_blacklisted(c["title"]):
            print(f"🚫 [SKIP-FOREIGN-MATCH] Blocked copyrighted match broadcast footage: {c['title']}")
            if state is not None and c["url"] not in rejected_set:
                rejected_list.append(c["url"])
                rejected_set.add(c["url"])
            continue
        safe_candidates.append(c)

    if not safe_candidates:
        return []

    arvan_key = os.environ.get("ARVAN_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

    # پردازش در دسته‌های حداکثر ۱۲ تایی طبق توصیه پرامپت جدید
    approved = []
    batch_size = 12

    for b_start in range(0, len(safe_candidates), batch_size):
        batch = safe_candidates[b_start : b_start + batch_size]
        payload = [
            {"index": i, "title": c["title"], "site_views": int(c.get("site_views", 0))}
            for i, c in enumerate(batch)
        ]

        decisions = {}

        if gemini_key:
            try:
                g_url = f"{PROTO}generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite:generateContent?key={gemini_key}"
                body = {
                    "systemInstruction": {"parts": [{"text": CURATOR_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
                    "generationConfig": {
                        "temperature": 0.0,
                        "maxOutputTokens": max(1024, 256 * len(batch)),
                        "responseMimeType": "application/json",
                    },
                }
                resp = requests.post(g_url, json=body, timeout=35)
                if resp.status_code == 200:
                    txt = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    decisions = json.loads(txt)
                    print(f"[AI-CURATOR] Scored batch of {len(batch)} via Free Gemini-2.5-Flash-lite.")
            except Exception:
                pass

        if not decisions and arvan_key:
            for model_name in ARVAN_FALLBACK_MODELS:
                try:
                    body = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": CURATOR_PROMPT},
                            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                        ],
                        "temperature": 0.0,
                        "max_completion_tokens": max(1024, 256 * len(batch)),
                    }
                    r = requests.post(
                        f"{ARVAN_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {arvan_key}", "Content-Type": "application/json"},
                        json=body,
                        allow_redirects=False,
                        timeout=35,
                    )
                    if r.status_code == 200:
                        txt = r.json()["choices"][0]["message"]["content"]
                        m = re.search(r"\{.*\}", txt, re.DOTALL)
                        if m:
                            decisions = json.loads(m.group(0))
                            print(f"[AI-CURATOR] Scored batch of {len(batch)} via {model_name}.")
                            break
                except Exception:
                    continue

        for i, c in enumerate(batch):
            dec = decisions.get(str(i)) if isinstance(decisions, dict) else None
            is_ok = False
            score = 5
            reason = "FALLBACK"

            if isinstance(dec, dict) and not isinstance(dec.get("score"), bool):
                try:
                    score = max(1, min(10, int(dec.get("score", 5))))
                except (TypeError, ValueError, OverflowError):
                    score = 5
                reason = str(dec.get("reason", "")).strip()
                raw_approve = dec.get("approve") is True

                # پذیرش آیتم‌های PASS با امتیاز بالا + خلاصه‌بازی‌ها و برنامه‌های داخلی ایران که امتیاز جذابیت >= 7 دارند
                if raw_approve and reason == "PASS" and score >= 7:
                    is_ok = True
                elif reason in ("REVIEW_DOMESTIC_RIGHTS", "REVIEW_PROVENANCE") and score >= 7:
                    if not is_foreign_or_blacklisted(c["title"], c.get("description", "")):
                        is_ok = True
            else:
                is_ok = not is_foreign_or_blacklisted(c["title"], c.get("description", ""))
                score = 7 if is_ok else 2

            # A model approval can never override the deterministic broadcast gate.
            is_ok = is_ok and not is_foreign_or_blacklisted(c["title"], c.get("description", ""))
            if is_ok:
                c["ai_score"] = score
                print(f"✅ [AI-APPROVED | Score {score}/10 | {reason}] {c['title']}")
                approved.append(c)
            else:
                print(f"🚫 [AI-REJECTED | Score {score}/10 | {reason}] {c['title']}")
                if state is not None and c["url"] not in rejected_set:
                    rejected_list.append(c["url"])
                    rejected_set.add(c["url"])

    if state is not None and len(rejected_list) > 500:
        state["rejected_urls"] = rejected_list[-500:]

    return approved


def find_system_chrome() -> str:
    candidates = [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
        shutil.which("google-chrome"),
        shutil.which("chromium-browser"),
        shutil.which("chromium"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ""


def browser_discover_links(max_pages: int = 6) -> list:
    discovered_urls = []
    seen = set()
    chrome_path = find_system_chrome()

    if not chrome_path:
        return []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return []

    print(f"[AI-BROWSER] Launching pre-installed System Chrome ({chrome_path}) to render footballi.net...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=chrome_path,
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1366, "height": 900},
                locale="fa-IR",
            )
            page = context.new_page()

            def handle_response(response):
                try:
                    if "footballi.net" in response.url and "json" in response.headers.get("content-type", ""):
                        text = response.text()
                        for m in re.finditer(r"/video/(\d+)(?:/[^\s\"\'<>\\]*)?", text):
                            full_u = urljoin("https://footballi.net", m.group(0))
                            vid_id = m.group(1)
                            if vid_id not in seen:
                                seen.add(vid_id)
                                discovered_urls.append(full_u)
                except Exception:
                    pass

            page.on("response", handle_response)

            for url in ENTRY_URLS[:max_pages]:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    for _ in range(2):
                        page.evaluate("window.scrollBy(0, 1000)")
                        page.wait_for_timeout(500)

                    anchors = page.eval_on_selector_all(
                        "a[href*='/video/']",
                        "elements => elements.map(el => ({href: el.href, text: (el.innerText || el.title || '').trim()}))",
                    )
                    for item in anchors:
                        href = item.get("href", "")
                        m = re.search(r"https?://(?:www\.)?footballi\.net/video/(\d+)(?:/[^\s\"\'<>?#]*)?", href)
                        if m:
                            vid_id = m.group(1)
                            if vid_id not in seen:
                                seen.add(vid_id)
                                discovered_urls.append(href.split("?")[0])
                except Exception as e:
                    print(f"[BROWSER-WARN] Timeout/skip on {url}: {e}")

            browser.close()
    except Exception as e:
        print(f"[BROWSER-WARN] Headless Chrome scan note: {e}")

    print(f"[AI-BROWSER] Browser rendered & discovered {len(discovered_urls)} unique video links.")
    return discovered_urls


def footballi_detail_info(soup, video_id: int) -> dict:
    """Return only the structured record belonging to the requested video."""
    node = soup.find("script", id="footballi-state")
    if not node or not node.string:
        return {}
    try:
        info = json.loads(node.string)[f"news/{video_id}/video/details"]["data"]["info"]
        if isinstance(info, dict) and info.get("news_id") == video_id:
            return info
    except (KeyError, TypeError, ValueError):
        pass
    return {}


def exact_footballi_mp4(soup, video_id: int) -> str:
    """Read media from this video's detail record, never from nearby recommendations."""
    info = footballi_detail_info(soup, video_id)
    try:
        url = info["source_url"]
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.netloc in {
                "footballi.net", "www.footballi.net", "vod.cdnboks.com", "cdn.oddrun.ir"
        } and parts.path.lower().endswith(".mp4")):
            return url
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return ""


def website_editorial_text(body):
    """Render same-record HTML without flattening its editorial paragraphs."""
    if not isinstance(body, str):
        return ""
    parsed = BeautifulSoup(body, "html.parser")
    for element in parsed.find_all(["script", "style"]):
        element.decompose()
    for element in parsed.find_all("br"):
        element.replace_with("\n")
    for element in parsed.find_all(["p", "div", "blockquote", "li"]):
        element.insert_after("\n\n")
    # Only remove whitespace at the document boundary; inline text and
    # intentional paragraph breaks remain as received.
    return parsed.get_text().strip()


def extract_video_page_details(page_url: str, max_site_id: int = 0, session: requests.Session = None,
                               *, allow_existing: bool = False) -> dict:
    video_id = extract_numeric_id(page_url)
    if video_id <= 0:
        return None

    if not allow_existing and is_video_too_old("", "", video_id=video_id, max_site_id=max_site_id):
        return None

    req = session or requests
    try:
        resp = req.get(page_url, headers=HEADERS, timeout=12)
        if resp.status_code != 200:
            return None
        html = resp.text
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")

    title = ""
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        title = og_title["content"].strip()
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
    title = re.sub(r"\s*[-|]\s*فوتبالی.*$", "", title).strip()

    for tag in soup.find_all(["aside", "footer", "nav"]):
        tag.decompose()
    published_at = None
    for attrs in ({"property": "article:published_time"}, {"itemprop": "datePublished"},
                  {"name": "datePublished"}):
        meta = soup.find("meta", attrs=attrs)
        if meta:
            published_at = parse_published_timestamp(meta.get("content"))
            if published_at is not None:
                break
    if published_at is None:
        stamp = soup.find("time", datetime=True)
        if stamp:
            published_at = parse_published_timestamp(stamp.get("datetime"))
    if published_at is None:
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                structured = json.loads(script.string or script.get_text())
                nodes = structured if isinstance(structured, list) else [structured]
                for node in nodes:
                    if isinstance(node, dict):
                        nodes_to_check = node.get("@graph", [node])
                        for entry in nodes_to_check:
                            if isinstance(entry, dict):
                                raw_date = entry.get("datePublished") or (
                                    entry.get("uploadDate") if entry.get("@type") == "VideoObject" else None
                                )
                                published_at = parse_published_timestamp(raw_date)
                                if published_at is not None:
                                    break
                    if published_at is not None:
                        break
            except (TypeError, ValueError):
                continue
            if published_at is not None:
                break
    main_text_sample = soup.get_text(" ", strip=True)[:800]
    if not allow_existing and is_video_too_old(title, main_text_sample, video_id=video_id,
                                              max_site_id=max_site_id, published_at=published_at):
        return None

    site_views = 0
    norm_sample = normalize_persian(main_text_sample)
    vm = re.search(r"(\d[\d,]*)\s*(?:بازدید|مشاهده|view)", norm_sample, re.IGNORECASE)
    if vm:
        try:
            site_views = int(vm.group(1).replace(",", ""))
        except Exception:
            pass

    poster_url = ""
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
        poster_url = og_img["content"].strip()

    description = ""
    og_desc = soup.find("meta", property="og:description")
    if og_desc and og_desc.get("content"):
        description = og_desc["content"].strip()

    # Open Graph often contains a generic site blurb. Use the same-ID record
    # for editorial evidence; do not use descriptions of related videos.
    detail = footballi_detail_info(soup, video_id)
    body = detail.get("body")
    editorial_description = (BeautifulSoup(body, "html.parser").get_text(" ", strip=True)
                             if isinstance(body, str) else "")

    source_tags = [
        tag["content"] for tag in soup.select(
            'meta[name="keywords"][content], meta[property="article:tag"][content], '
            'meta[property="video:tag"][content]'
        )
    ]

    candidate_mp4s = []
    for meta_prop in ["og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"]:
        m_tag = soup.find("meta", property=meta_prop) or soup.find("meta", attrs={"name": meta_prop})
        if m_tag and m_tag.get("content") and ".mp4" in m_tag["content"]:
            candidate_mp4s.append(m_tag["content"].strip())

    video_tag = soup.find("video")
    if video_tag:
        if video_tag.get("src") and ".mp4" in video_tag["src"]:
            candidate_mp4s.append(video_tag["src"].strip())
        for src_tag in video_tag.find_all("source"):
            if src_tag.get("src") and ".mp4" in src_tag["src"]:
                candidate_mp4s.append(src_tag["src"].strip())
        if not poster_url and video_tag.get("poster"):
            poster_url = video_tag["poster"].strip()

    idx = html.find(str(video_id))
    if idx != -1:
        window = html[max(0, idx - 1500) : min(len(html), idx + 2500)]
        candidate_mp4s.extend(re.findall(r"https?://[^\s\"\'<>\\]+\.mp4", window))

    if not candidate_mp4s:
        candidate_mp4s.extend(re.findall(r"https?://[^\s\"\'<>\\]+\.mp4", html))

    exact_mp4 = exact_footballi_mp4(soup, video_id)
    variants = [exact_mp4] if exact_mp4 else list(dict.fromkeys(candidate_mp4s))
    mp4_url = pick_highest_quality_mp4(variants)
    if not mp4_url or not title:
        return None

    return {
        "video_id": video_id,
        "published_at": published_at,
        "discovered_at": time.time(),
        "url": page_url,
        "title": title,
        "description": description or title,
        "source_editorial_description": editorial_description,
        "source_website_title": title,
        "source_website_description": website_editorial_text(body),
        "source_website_og_description": og_desc.get("content", "") if og_desc else "",
        "source_tags": source_tags,
        "mp4_url": mp4_url,
        "alternate_mp4_url": pick_highest_quality_mp4([url for url in variants if url != mp4_url]),
        "exact_mp4": bool(exact_mp4),
        "poster_url": poster_url,
        "site_views": site_views,
    }


def crawl_footballi_videos(state: dict, max_new_candidates: int = 20, *, originals_review=False) -> list:
    uploaded_urls = set(state.get("uploaded_urls", []))
    rejected_urls = set(state.get("rejected_urls", []))
    seen_mp4s = set(state.get("seen_mp4s", []))
    queued_urls = {item["url"] for item in state.get("pending_queue", []) + state.get("originals_waiting", [])
                   if item.get("url")}
    queued_mp4s = {item.get("mp4_url") for item in state.get("pending_queue", []) if item.get("mp4_url")}

    known_ids = set()
    if originals_review:
        for key in state.get("originals_exclusions", {}):
            source, _, identifier = key.partition(":")
            if source == "footballi" and identifier.isdecimal():
                known_ids.add(int(identifier))
    for u in uploaded_urls | queued_urls | rejected_urls:
        vid_id = extract_numeric_id(u)
        if vid_id:
            known_ids.add(vid_id)

    raw_discovered_links = []
    for link in browser_discover_links():
        raw_discovered_links.append(link)

    session = requests.Session()
    for hub_url in ENTRY_URLS:
        try:
            r = session.get(hub_url, headers=HEADERS, timeout=10)
            if r.status_code == 200:
                for m in re.finditer(r"https?://(?:www\.)?footballi\.net/video/(\d+)(?:/[^\s\"\'<>?#\\]*)?", r.text):
                    raw_discovered_links.append(m.group(0))
                for m in re.finditer(r"\"/video/(\d+)(?:/[^\s\"\'<>?#\\]*)?\"", r.text):
                    raw_discovered_links.append(urljoin("https://footballi.net", m.group(0).strip('"')))
        except Exception:
            continue

    all_ids = [extract_numeric_id(u) for u in raw_discovered_links if extract_numeric_id(u) > 0]
    max_site_id = max(all_ids) if all_ids else MIN_ABSOLUTE_VIDEO_ID
    previous_site_id = int(state.get("max_seen_video_id", 0))
    state["max_seen_video_id"] = max(previous_site_id, max_site_id)
    max_site_id = state["max_seen_video_id"]
    # Some Footballi pages omit a date. Record when new IDs first appeared after
    # our last known site head, so retries cannot make undated older pages fresh.
    observed_at = time.time()
    recent_ids = {
        key: stamp for key, stamp in state.get("footballi_recent_publications", {}).items()
        if 0 <= observed_at - stamp <= 48 * 3600
    }
    if previous_site_id > MIN_ABSOLUTE_VIDEO_ID:
        for video_id in set(all_ids):
            if video_id > previous_site_id:
                recent_ids.setdefault(str(video_id), observed_at)
    state["footballi_recent_publications"] = dict(
        sorted(recent_ids.items(), key=lambda item: int(item[0]), reverse=True)[:100]
    )

    candidate_links = []
    seen_candidate_ids = set()

    for u in sorted(raw_discovered_links, key=extract_numeric_id, reverse=True):
        vid_id = extract_numeric_id(u)
        if vid_id <= 0 or vid_id in known_ids or vid_id in seen_candidate_ids:
            continue
        if is_video_too_old("", "", video_id=vid_id, max_site_id=max_site_id):
            continue
        seen_candidate_ids.add(vid_id)
        candidate_links.append(u)

    print(
        f"[CRAWLER] Latest site video ID: {max_site_id} | "
        f"Found {len(candidate_links)} fresh (<48h) uninspected video pages."
    )

    raw_extracted = []
    for link in candidate_links[: max_new_candidates * 2]:
        details = extract_video_page_details(link, max_site_id=max_site_id, session=session)
        if not details:
            # Network failures and incomplete pages must remain retryable.
            continue

        if details["mp4_url"] in seen_mp4s or details["mp4_url"] in queued_mp4s:
            continue

        raw_extracted.append({
            "video_id": details["video_id"],
            "published_at": details["published_at"],
            "discovered_at": details["discovered_at"],
            "url": details["url"],
            "title": details["title"],
            "description": details["description"],
            "source_editorial_description": details.get("source_editorial_description", ""),
            "source_tags": details.get("source_tags", []),
            "mp4_url": details["mp4_url"],
            "alternate_mp4_url": details.get("alternate_mp4_url", ""),
            "exact_mp4": details.get("exact_mp4", False),
            "poster_url": details["poster_url"],
            "site_views": details["site_views"],
            "source": "footballi_web",
            "source_url": details["url"],
            "source_published_at": details["published_at"],
            # The current crawl is authoritative freshness evidence when the page omits a date.
            # This also covers newly surfaced IDs that are below the stored site head.
            "source_first_seen_at": recent_ids.get(str(details["video_id"])) or observed_at,
            "rights_status": "internal_authorized",
            "content_type": "footballi_web_video",
            "discovery_timestamp": time.time(),
            "attempt_count": 1,
            "is_short": False,
        })

    verified = raw_extracted if originals_review else ai_judge_videos(raw_extracted, state=state)
    results = []
    for item in verified[:max_new_candidates]:
        seen_mp4s.add(item["mp4_url"])
        results.append(item)

    print(f"[CRAWLER] AI Curator approved {len(results)} high-potential (<48h) videos!")
    return results


def _apify_run_field(run, api_name, sdk_name):
    return run.get(api_name, run.get(sdk_name)) if isinstance(run, dict) else getattr(run, sdk_name, None)


def _apify_crawler_result(log):
    """Read terminal Crawlee counters, not status messages or intermediate retries."""
    if not isinstance(log, str):
        return None, False
    summary = re.findall(r"Final request statistics:\s*(\{[^\r\n]+\})", log)
    if not summary:
        return None, False
    try:
        stats = json.loads(summary[-1])
        finished, failed = stats["requestsFinished"], stats["requestsFailed"]
    except (ValueError, TypeError, KeyError):
        return None, False
    if any(type(n) is not int or n < 0 for n in (finished, failed)):
        return None, False
    blocked = failed > 0 and bool(re.search(
        r"(?:maximum retries|Error analysis):?[^\r\n]*(?:request got blocked|rate.limit|\b429\b)",
        log, re.IGNORECASE,
    ))
    return (finished, failed), blocked


def _apify_retry_after(headers, now):
    value = headers.get("Retry-After") or headers.get("retry-after")
    if isinstance(value, str):
        if re.fullmatch(r"[0-9]{1,12}", value.strip()):
            return int(value)
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0, when.timestamp() - now)
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


def _instagram_apify_client(token):
    from apify_client import ApifyClient
    from apify_client.http_clients import ImpitHttpClient

    class InstagramTransport(ImpitHttpClient):
        retry_after = 0

        def send_request(self, **request):
            response = super().send_request(**request)
            if response.status_code >= 400:
                # ApifyApiError does not retain headers in the pinned SDK.
                self.retry_after = _apify_retry_after(response.headers, time.time())
            return response

    transport = InstagramTransport(max_retries=0)
    return ApifyClient.with_custom_http_client(token=token, http_client=transport), transport


def _record_instagram_scan_failure(state, outcome, *, provider_block=False, retry_after=0):
    previous = state.get("instagram_discovery", {})
    failures = min(4, int(previous.get("failures", 0)) + 1)
    interval = max(2 if provider_block else 1, 2 ** (failures - 1)) * 3600
    state["instagram_discovery"] = {
        "failures": failures,
        "retry_at": time.time() + max(interval, retry_after),
        "provider_block": provider_block,
        "notice_pending": bool(previous.get("notice_pending") or not previous.get("failures")),
    }
    print(f"[APIFY] Instagram scan {outcome}; retry in {max(interval, retry_after) / 3600:.1f}h.")


def _instagram_views(item):
    try:
        return int(item.get("videoPlayCount") or item.get("likesCount") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _apify_status(exc):
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else getattr(getattr(exc, "response", None), "status_code", None)


# One-week Instagram discovery trial, 21–28 Dec 2026 at 12:30 UTC.
# Outside the window, the usual cooldown applies without a follow-up deployment.
_APIFY_TRIAL_START = 1797856200
_APIFY_TRIAL_END = 1798461000


def instagram_scan_cooldown_hours(now: float) -> float:
    return 4.0 if _APIFY_TRIAL_START <= now < _APIFY_TRIAL_END else APIFY_COOLDOWN_HOURS


def manual_profile_scan():
    return os.environ.get("APIFY_FORCE_CHECK", "").strip().lower() in {"1", "true", "yes"}


def log_profile_row(key, published_at, reason):
    code = key.removeprefix("instagram:")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", code):
        code = "unknown"
    stamp = datetime.fromtimestamp(published_at, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if published_at else "unknown"
    print(f"[APIFY] Official Reel {code} published={stamp} decision={reason}")


def _observe_held_caption(state, key, raw):
    """Use only an additive edit observed on a normal official scan, never replace approved copy."""
    card = state.get("telegram_review", {}).get("items", {}).get(key, {})
    if (card.get("status") != "approved" or not card.get("instagram_title_required")
            or card.get("instagram_editorial_title")):
        return
    card.pop("title_caption_extension", None)
    for item in state.get("pending_queue", []):
        if (not item.get("instagram_title_hold") or not official_reel(item)
                or source_key(item.get("url", "")) != key or source_key(item.get("source_url") or item["url"]) != key):
            continue
        old = item.get("instagram_raw_caption")
        if (isinstance(old, str) and old.strip() and isinstance(raw, str)
                and len(old) < len(raw) <= 5000 and raw.startswith(old)
                and not re.search(r"https?:|www\.|@", raw, re.I)
                and speaker_quote_title(item.get("title", ""), raw)
                and not review_prohibited(item, raw)):
            card["title_caption_extension"] = raw[len(old):]
        return


def fetch_instagram_reels(state: dict, *, originals_review=False, refresh_url="", fetch_status=None) -> list:
    if fetch_status is not None:
        fetch_status["outcome"] = "unavailable"
    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    if not apify_token:
        print("[APIFY] Instagram discovery unavailable: provider not configured.")
        return []

    health = state.get("instagram_discovery", {})
    if ((not refresh_url or health.get("provider_block"))
            and time.time() < health.get("retry_at", 0)):
        print("[APIFY] Instagram scan deferred by provider backoff.")
        if fetch_status is not None:
            fetch_status["outcome"] = "provider_backoff"
        return []
    last_check = float(state.get("last_apify_check", 0))
    now = time.time()
    elapsed_hours = (now - last_check) / 3600.0
    cooldown_hours = instagram_scan_cooldown_hours(now)
    force_check = manual_profile_scan()
    if elapsed_hours < cooldown_hours and not force_check and not refresh_url:
        rem = cooldown_hours - elapsed_hours
        print(f"[APIFY] Cooldown active ({rem:.1f}h remaining before next Instagram check).")
        return []
    if force_check and not refresh_url and elapsed_hours < cooldown_hours:
        print("[APIFY] Manual scan bypassed the successful-scan cooldown.")

    transport = None
    try:
        client, transport = _instagram_apify_client(apify_token)
        run_input = {
            "username": [refresh_url or "footballiapp"],
            "resultsLimit": 1 if refresh_url else 6,
        }
        if not refresh_url:
            # Include the entire local eligibility window plus boundary slack.
            # A newly pinned Reel is eligible too. Never use last scan as cutoff.
            cutoff = datetime.fromtimestamp(now - 48 * 3600 - 60, timezone.utc)
            run_input.update(onlyPostsNewerThan=cutoff.strftime("%Y-%m-%dT%H:%M:%S"),
                             skipPinnedPosts=False)
        print("[APIFY] Fetching latest HD Reels from @footballiapp Instagram...")
        actor = client.actor("apify/instagram-reel-scraper")
        call_kwargs = {"run_input": run_input}
        # apify-client renamed the server-side wait argument across releases.
        # Keep the workflow compatible with both the legacy and current SDKs.
        try:
            call_parameters = inspect.signature(actor.call).parameters
        except (TypeError, ValueError):
            call_parameters = {}
        if "wait_secs" in call_parameters:
            call_kwargs["wait_secs"] = 90
        elif "wait_duration" in call_parameters:
            call_kwargs["wait_duration"] = timedelta(seconds=90)
        elif "wait_for_finish" in call_parameters:
            call_kwargs["wait_for_finish"] = 90
        if "timeout_secs" in call_parameters:
            call_kwargs["timeout_secs"] = 90
        elif "run_timeout" in call_parameters:
            call_kwargs["run_timeout"] = timedelta(seconds=90)
        if "logger" in call_parameters:
            call_kwargs["logger"] = None
        if "timeout" in call_parameters:
            call_kwargs["timeout"] = timedelta(seconds=100)
        run = actor.call(**call_kwargs)
        status = _apify_run_field(run, "status", "status")
        status = getattr(status, "value", status)
        dataset_id = _apify_run_field(run, "defaultDatasetId", "default_dataset_id")
        run_id = _apify_run_field(run, "id", "id")
        counters, blocked = None, False
        issue, retry_after = "", 0

        if status not in {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED", None}:
            issue = "incomplete actor run"
        elif not isinstance(dataset_id, str) or not dataset_id:
            issue = "missing dataset"

        uploaded_urls = set(state.get("uploaded_urls", []))
        rejected_urls = set(state.get("rejected_urls", []))
        seen_mp4s = set(state.get("seen_mp4s", []))
        queued_urls = {item["url"] for item in state.get("pending_queue", []) + state.get("originals_waiting", [])
                       if item.get("url")}
        rows = []
        if not issue:
            try:
                for item in client.dataset(dataset_id).iterate_items(limit=21, timeout=timedelta(seconds=8)):
                    if len(rows) == 20:
                        issue = "dataset exceeds expected size"
                        break
                    rows.append(item)
            except Exception as exc:
                issue = "dataset read failed"
                retry_after = transport.retry_after
                blocked = _apify_status(exc) in {401, 403, 429} or retry_after > 0

        if (not blocked and isinstance(run_id, str)
                and status in {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}):
            try:
                counters, blocked = _apify_crawler_result(client.log(run_id).get(timeout=timedelta(seconds=8)))
            except Exception as exc:
                retry_after = transport.retry_after
                blocked = _apify_status(exc) in {401, 403, 429} or retry_after > 0

        window = {}
        raw_reels = []
        exclusions = state.get("originals_exclusions", {}) if originals_review else {}
        # Only reconsider recently returned official items with a demonstrated
        # difference between the old broad rule and the new private review gate.
        historical_review = state.get("telegram_review", {}).get("items", {})
        archived_retry = 0
        # Preserve the exact source-key dedupe across /p/ and /reel/ links.
        known = {source_key(url): reason for urls, reason in (
            (queued_urls, "queued"), (rejected_urls, "rejected"), (uploaded_urls, "uploaded")
        ) for url in urls}
        returned_keys = set()
        source_rows, invalid_rows, failed_rows = 0, 0, 0
        for item in rows:
            if not isinstance(item, dict):
                invalid_rows += 1
                continue
            if item.get("error") or item.get("requestErrorMessages"):
                hints = [item.get("error"), item.get("errorDescription")]
                messages = item.get("requestErrorMessages")
                # The actor's no_items code can mean empty OR private data.
                if item.get("error") == "no_items" and not messages:
                    invalid_rows += 1
                else:
                    failed_rows += 1
                if isinstance(messages, list):
                    hints.extend(messages)
                blocked |= any(isinstance(hint, str) and re.search(
                    r"blocked|rate.limit|\b429\b", hint, re.IGNORECASE) for hint in hints)
                continue
            reel_url = item.get("url")
            shortcode = item.get("shortCode")
            if not reel_url and isinstance(shortcode, str) and re.fullmatch(r"[A-Za-z0-9_-]+", shortcode):
                reel_url = f"https://www.instagram.com/p/{shortcode}/"
            key = source_key(reel_url) if isinstance(reel_url, str) else ""
            video_url = item.get("videoUrl")
            try:
                media_url = urlsplit(video_url) if isinstance(video_url, str) else None
                valid_media = media_url and media_url.scheme == "https" and media_url.hostname
            except ValueError:
                valid_media = False
            owner = item.get("ownerUsername")
            if (not key.startswith("instagram:") or not valid_media or not isinstance(owner, str) or not owner
                    or (shortcode and shortcode != key.split(":", 1)[1])):
                invalid_rows += 1
                continue
            if owner.casefold() != "footballiapp" or (refresh_url and key != source_key(refresh_url)):
                invalid_rows += 1
                continue
            source_rows += 1
            published_at = parse_published_timestamp(item.get("timestamp"))
            if not refresh_url:
                window[key] = published_at or 0
                reason = ("older_than_48h" if is_video_too_old("", published_at=published_at)
                          else known.get(key) or ("seen_media" if video_url in seen_mp4s
                          else "duplicate_row" if key in returned_keys else ""))
                if reason:
                    if originals_review and reason == "queued":
                        _observe_held_caption(state, key, item.get("caption"))
                    log_profile_row(key, published_at, reason)
                    continue
            raw_caption = item.get("caption")
            caption = raw_caption.strip() if isinstance(raw_caption, str) else ""
            first_line = instagram_caption_headline(caption) or "ویدیوی کوتاه فوتبالی"

            candidate = {
                "video_id": 0,
                "published_at": published_at,
                "discovered_at": time.time(),
                "url": reel_url,
                "title": first_line,
                "description": caption,
                **({"instagram_raw_caption": raw_caption} if isinstance(raw_caption, str) else {}),
                "source_metadata": {key: item[key] for key in (
                    "title", "alt", "hashtags", "tags", "ownerUsername", "ownerFullName",
                    "audioName", "musicInfo", "fileName",
                ) if key in item},
                "mp4_url": video_url,
                "poster_url": item.get("displayUrl", ""),
                **({"instagram_cover": cover} if (cover := instagram_cover.capture(item, reel_url)) else {}),
                **({"instagram_audio_pair": pair} if originals_review and
                    (pair := instagram_audio.capture(item, reel_url)) else {}),
                "site_views": _instagram_views(item),
                "source": "instagram",
                "source_url": reel_url,
                "source_published_at": published_at,
                "rights_status": "internal_authorized",
                "content_type": "instagram_reel",
                "discovery_timestamp": time.time(),
                "attempt_count": 1,
                "is_short": True,
            }
            if not refresh_url and key in exclusions:
                if (archived_retry >= 1 or exclusions[key] != "excluded_content"
                        or key in historical_review or not published_at
                        or not 0 <= time.time() - published_at <= 48 * 3600
                        or not official_reel(candidate)
                        or prohibited(candidate) != "excluded_content"
                        or review_prohibited(candidate, allow_ambiguous=False)):
                    log_profile_row(key, published_at, "archived")
                    continue
                exclusions.pop(key)
                archived_retry += 1
                print("[APIFY] Reconsidered recent official Reel, incidental metadata only; private review required.")
            if not refresh_url:
                log_profile_row(key, published_at, "candidate")
            raw_reels.append(candidate)
            returned_keys.add(key)

        if fetch_status is not None:
            if blocked:
                fetch_status["outcome"] = "provider_backoff"
            elif status == "SUCCEEDED" and counters and counters[0] > 0 and not counters[1] and not (
                    issue or invalid_rows or failed_rows):
                fetch_status["outcome"] = "complete"
            else:
                fetch_status["outcome"] = "incomplete"
        if not refresh_url:
            raw_reels.sort(key=lambda row: row["published_at"] or 0, reverse=True)
            # A clean empty dataset needs positive evidence the feed work
            # completed. One successful profile request alone cannot prove it.
            enough_finished = counters and counters[0] >= (1 if source_rows else 2)
            complete = (status == "SUCCEEDED" and enough_finished and counters[1] == 0
                        and not (issue or invalid_rows or failed_rows or blocked))
            if complete:
                if health.get("failures"):
                    print("[APIFY] Instagram scan recovered.")
                # Successful transport controls cost, not proof of feed freshness.
                signature = hashlib.sha256("|".join(sorted(window)).encode()).hexdigest()
                repeated = bool(window) and state.get("instagram_profile_window") == signature
                state["instagram_profile_window"] = signature
                latest = max(window.values(), default=0)
                stamp = datetime.fromtimestamp(latest, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if latest else "unknown"
                capped = source_rows >= run_input["resultsLimit"]
                print(f"[APIFY] Profile window unique={len(window)} latest={stamp} repeated={repeated} capped={capped}.")
                if repeated or capped:
                    print("[APIFY] Feed freshness unconfirmed. Repeated IDs or a full six-row sample cannot rule out unseen Reels.")
                state["last_apify_check"] = time.time()
                print(f"[APIFY] Successful scan cooldown restarted ({cooldown_hours:g}h); profile limit=6.")
                state.pop("instagram_discovery", None)
                print(f"[APIFY] Instagram scan complete; source records={source_rows}, new candidates={len(raw_reels)}.")
            else:
                if fetch_status is not None and not blocked:
                    fetch_status["outcome"] = "incomplete"
                source_failed = bool(failed_rows or (counters and counters[1]))
                actor_failed = status in {"FAILED", "TIMED-OUT", "ABORTED"}
                if source_rows and (source_failed or actor_failed or issue or invalid_rows):
                    outcome = "partial"
                elif source_failed or (blocked and not source_rows):
                    outcome = "source failed"
                elif actor_failed:
                    outcome = "actor failed"
                else:
                    outcome = "indeterminate"
                _record_instagram_scan_failure(state, outcome, provider_block=blocked, retry_after=retry_after)
        elif blocked:
            _record_instagram_scan_failure(state, "source blocked", provider_block=True, retry_after=retry_after)
    except Exception as exc:
        retry_after = transport.retry_after if transport is not None else 0
        blocked = _apify_status(exc) in {401, 403, 429} or retry_after > 0
        if fetch_status is not None and blocked:
            fetch_status["outcome"] = "provider_backoff"
        if not refresh_url or blocked:
            _record_instagram_scan_failure(state, "provider blocked" if blocked else "unavailable",
                                           provider_block=blocked, retry_after=retry_after)
        else:
            print(f"[APIFY] Exact Instagram fetch unavailable ({type(exc).__name__}).")
        return []

    if originals_review:
        print(f"[APIFY] Instagram candidates for screening={len(raw_reels)}.")
        return raw_reels
    try:
        screened = ai_judge_videos(raw_reels, state=state) if raw_reels else []
    except Exception:
        print("[APIFY] Instagram curator unavailable.")
        return []
    print(f"[APIFY] Instagram candidates after curator={len(screened)}.")
    return screened
