# -*- coding: utf-8 -*-
import os
import re
import json
import requests
from urllib.parse import quote, urlsplit, urlunsplit

from config import ARVAN_BASE_URL, ARVAN_FALLBACK_MODELS, PROTO, FORBIDDEN_KEYWORDS, YOUTUBE_TITLE_LIMIT
from ai_tasks import TASKS
import packaging_pilot
import source_packaging


def sanitize_url(url: str) -> str:
    """استانداردسازی لینک‌های دارای حروف فارسی برای دانلود بدون خطا در media_utils"""
    if not url:
        return ""
    url = str(url).strip()
    try:
        parts = urlsplit(url)
        safe_path = quote(parts.path, safe="/%:@-._~!$&'()*+,;=")
        return urlunsplit((parts.scheme, parts.netloc, safe_path, parts.query, parts.fragment))
    except Exception:
        return url


def clean_persian_text(text: str) -> str:
    if not text:
        return ""
    text = str(text).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\s+", " ", text).strip()


def validate_seo_result(res: dict, raw_title: str, raw_desc: str, is_short: bool, *, title_limit=90) -> dict:
    if not isinstance(res, dict):
        return None
    if not isinstance(res.get("title"), str) or not isinstance(res.get("description"), str):
        return None
    t = res["title"].replace("ي", "ی").replace("ك", "ک").strip()
    d = res["description"].replace("ي", "ی").replace("ك", "ک").strip()
    tags = res.get("tags", [])
    if not t or not d or not isinstance(tags, list):
        return None
    t = re.sub(r"#shorts\b", "", t, flags=re.IGNORECASE)
    t = re.sub(r"[<>\r\n]", " ", t).strip()
    if len(t) > title_limit:
        return None
    d = re.sub(r"[<>]", "", d)
    d = re.sub(r"#shorts\b", "", d, flags=re.IGNORECASE).strip()[:4800]
    if not t or not d:
        return None
    if is_short and "#shorts" not in d.lower():
        d = f"{d}\n\n#Shorts".strip()
    clean_tags = []
    total_len = 0
    for tg in tags:
        if not isinstance(tg, str):
            continue
        s = re.sub(r"[<>]", "", tg).strip()
        if s and s not in clean_tags and total_len + len(s) + 2 <= 340:
            clean_tags.append(s)
            total_len += len(s) + 2
    if not clean_tags:
        clean_tags = ["فوتبالی", "Footballi"]
    return {"title": t, "description": d, "tags": clean_tags[:8]}


def generate_seo_metadata(title: str, description: str = "", category: str = "VIDEO",
                          is_short: bool = False, learning_context: str | None = None,
                          match_context: dict | None = None, packaging_arm: str | None = None,
                          description_source: str | None = None, write_title: bool = False,
                          rescue_title: bool = False, short_title_evidence=None, description_title: str | None = None,
                          preserve_description: bool = False, fixed_title: str | None = None,
                          reel_recovery: bool = False) -> dict:
    from learning import TITLE_STYLES

    def report_description(outcome):
        if description_source is not None:
            print(f"[DESCRIPTION-MODEL] outcome={outcome}")

    guide = TITLE_STYLES.get(learning_context)
    system_prompt = TASKS["metadata"].prompt
    if guide and fixed_title is None:
        system_prompt += f"\nTitle preference, where supported by the choices: {guide}"
    choices = {}
    short_authoring = short_title_evidence if is_short and packaging_arm != "treatment" else None
    if packaging_arm != "treatment":
        choices = source_packaging.evidence(title, description, category, is_short)
        if short_authoring:
            # Do not let a too-long offer prevent the model receiving the
            # full trusted passage. A generic title is only a last resort.
            choices["titles"] = short_authoring.get("titles") or ["ویدیوی فوتبالی"]
        if fixed_title is not None:
            choices["titles"] = [fixed_title]
            system_prompt += TASKS["website_title"].prompt
        if not choices["titles"]:
            report_description("no_title_candidates")
            return source_seo_metadata(title, description, category, is_short)
    payload_data = choices
    can_write = fixed_title is None and packaging_arm != "treatment"
    title_facts = (source_packaging.reaction_title_facts(title)
                   if can_write and write_title and not short_authoring else None)
    if title_facts:
        system_prompt += TASKS["reaction_title"].prompt
        payload_data = {**payload_data, "reaction_title_facts": title_facts}
    if packaging_arm == "treatment":
        _, titles, sentences = packaging_pilot.options(title, description, category)
        if not titles:
            report_description("no_title_candidates")
            return None
        system_prompt = TASKS["metadata_pilot"].prompt
        payload_data = {"category": category, "titles": titles, "context": sentences}
    if short_authoring:
        system_prompt += TASKS["short_title"].prompt
        payload_data = {**payload_data, "title_source_fact": short_authoring["source"]}
    elif rescue_title and can_write and not title_facts:
        system_prompt += TASKS["title_rescue"].prompt
        payload_data = {**payload_data, "title_source_fact": title}
    if preserve_description:
        system_prompt += TASKS["exact_caption"].prompt
        description_source = None
    facts, headline, headline_options = (source_packaging.description_evidence(description_title or title, description_source,
                                                                            website_long=fixed_title is not None)
                                         if description_source is not None else ([], "", ()))
    if facts or headline:
        system_prompt += TASKS["grounded-prose"].prompt
        payload_data = {**payload_data, "description_facts": facts, "description_headline": headline,
                        "description_prose_options": list(headline_options)}

    if reel_recovery:
        # One low-cost request, never a chain of calls for an already grounded fallback.
        system_prompt = TASKS["reel_recovery"].prompt
        payload_data = {"title_source_fact": description, "titles": [title]}
    request_timeout = 8 if reel_recovery else (15 if category == "SUMMARY" else 30)
    token_limit = 256 if reel_recovery else 1200
    last_reason = "not_configured"
    has_prose_evidence = bool(facts or headline_options)

    accepted_prose = ""
    def validate(result, *, provider_reply=True):
        nonlocal last_reason, accepted_prose
        if reel_recovery:
            draft = result.get("written_title") if isinstance(result, dict) else None
            safe = source_packaging.validated_reel_draft(draft, title)
            return {"title": safe} if safe else None
        # The prose contract uses its own source evidence. A valid sentence
        # must survive unrelated invalid SEO choices.
        if provider_reply and isinstance(result, dict) and has_prose_evidence:
            draft = source_packaging.validate_description_draft(
                result.get("prose"), facts, title, headline_options=headline_options,
            )
            if draft:
                accepted_prose = draft
        if not isinstance(result, dict):
            if provider_reply:
                last_reason = "package_rejected"
            return None
        if packaging_arm != "treatment":
            package = source_packaging.build(result, choices, hashtag_facts=facts)
            valid = validate_seo_result(package, title, description, is_short, title_limit=YOUTUBE_TITLE_LIMIT)
            if valid and title_facts:
                written = source_packaging.validate_reaction_title(result.get("written_title"), title_facts)
                if written:
                    valid["title"] = written
        else:
            valid = packaging_pilot.build_metadata(result, title, description, category)
            if not valid or valid["packaging_outcome"] != "selected":
                if provider_reply:
                    last_reason = "package_rejected"
                return None
        if not valid and provider_reply:
            last_reason = "package_rejected"
        if valid and short_authoring:
            written = next((safe for offered in choices["titles"]
                            if (safe := source_packaging.validate_rescued_title(result.get("written_title"), offered))), "")
            if written:
                valid["title"] = written
        elif valid and rescue_title and can_write and not title_facts:
            written = source_packaging.validate_rescued_title(result.get("written_title"), title)
            if written:
                valid["title"] = written
        if valid and has_prose_evidence:
            draft = source_packaging.validate_description_draft(
                result.get("prose"), facts, valid["title"], headline_options=headline_options,
            )
            if draft:
                valid["description_draft"] = draft
            if provider_reply:
                raw = result.get("prose")
                last_reason = "verified" if draft else ("missing_draft" if raw in (None, "") else "draft_rejected")
        elif valid and provider_reply:
            last_reason = "no_supported_evidence"
        return valid

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    arvan_key = os.environ.get("ARVAN_API_KEY", "").strip()

    if gemini_key:
        last_reason = "provider_failure"
        try:
            g_url = f"{PROTO}generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
            body = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": json.dumps(payload_data, ensure_ascii=False)}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": token_limit,
                    "responseMimeType": "application/json",
                },
            }
            r = requests.post(g_url, headers={"x-goog-api-key": gemini_key}, json=body,
                              timeout=request_timeout)
            if r.status_code == 200:
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(txt)
                valid = validate(parsed)
                if valid:
                    report_description(last_reason)
                    if accepted_prose and not valid.get("description_draft"):
                        valid["description_draft"] = accepted_prose
                        print("[DESCRIPTION-MODEL] independent_prose_retained=true")
                    return dict(valid, title_style=learning_context) if guide else valid
        except Exception:
            pass

    if arvan_key and not (reel_recovery and gemini_key):
        for model_name in (ARVAN_FALLBACK_MODELS[:1] if reel_recovery else ARVAN_FALLBACK_MODELS):
            last_reason = "provider_failure"
            try:
                body = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(payload_data, ensure_ascii=False)},
                    ],
                    "temperature": 0.2,
                    "max_completion_tokens": token_limit,
                }
                r = requests.post(
                    f"{ARVAN_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {arvan_key}", "Content-Type": "application/json"},
                    json=body,
                    allow_redirects=False,
                    timeout=request_timeout,
                )
                if r.status_code == 200:
                    txt = r.json()["choices"][0]["message"]["content"].strip()
                    m = re.search(r"\{.*\}", txt, re.DOTALL)
                    if m:
                        parsed = json.loads(m.group(0))
                        valid = validate(parsed)
                        if valid:
                            report_description(last_reason)
                            if accepted_prose and not valid.get("description_draft"):
                                valid["description_draft"] = accepted_prose
                                print("[DESCRIPTION-MODEL] independent_prose_retained=true")
                            return dict(valid, title_style=learning_context) if guide else valid
            except Exception:
                continue

    if reel_recovery:
        return {}
    report_description(last_reason)
    if packaging_arm == "treatment":
        fallback = packaging_pilot.build_metadata(None, title, description, category)
    else:
        fallback = validate({"title": 0, "context": list(range(min(2, len(choices["context"]))))}, provider_reply=False)
    if accepted_prose and fallback:
        print("[DESCRIPTION-MODEL] independent_prose_retained=true")
        fallback = {**fallback, "description_draft": accepted_prose}
    return fallback


def source_seo_metadata(title, description, category, is_short):
    """Build provider-free metadata using the source copy and brand tags."""
    if source_packaging.contains_source_instruction(title):
        title = "ویدیوی فوتبالی"
    if source_packaging.contains_source_instruction(description):
        description = ""
    clean_t = re.sub(r"[<>\r\n]", " ", title).replace("ي", "ی").replace("ك", "ک").strip()
    if category == "SUMMARY":
        prefix = re.compile(r"^(?:خلاصه\s+(?:بازی|دیدار|مسابقه)|گل[‌\s]*های بازی)\s*[:،\-–]?\s*")
        clean_t = f"خلاصه بازی {prefix.sub('', clean_t)}".strip()
    fitted = source_packaging.fit_headline(clean_t, category)
    fallback = source_packaging.programme_label(clean_t, category) or "ویدیوی فوتبالی"
    hashtag_tail = "#فوتبالی #Shorts" if is_short else "#فوتبالی"
    clean_d = f"{clean_t}\n\n{description or clean_t}\n\n{hashtag_tail}".strip()
    return validate_seo_result({
        "title": fitted or fallback,
        "description": clean_d,
        "tags": ["فوتبالی", "Footballi"],
    }, title, description, is_short, title_limit=YOUTUBE_TITLE_LIMIT)


ai_generate_seo_metadata = generate_seo_metadata
build_seo_package = generate_seo_metadata


def ai_free_copyright_audit(title: str, desc: str = "", source_type: str = "WEB") -> bool:
    from scrapers import is_foreign_or_blacklisted
    return not is_foreign_or_blacklisted(title, desc)


def ai_rank_and_filter_candidates(candidates: list) -> list:
    return candidates or []


def author_full_reel_title(caption):
    """Use at most three economical calls; alternate only after a failed stage."""
    if not source_packaging.full_reel_caption_eligible(caption):
        return ""
    from editorial_prompts import REEL_FULL_DRAFT, REEL_FULL_VERIFY
    gemini = os.environ.get("GEMINI_API_KEY", "").strip()
    arvan = os.environ.get("ARVAN_API_KEY", "").strip()
    providers = (["Gemini"] if gemini else []) + (["Arvan"] if arvan else [])
    remaining = 3

    def call(provider, stage, prompt, payload):
        nonlocal remaining
        if remaining <= 0:
            return None
        remaining -= 1
        try:
            if provider == "Gemini":
                url = f"{PROTO}generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
                response = requests.post(url, headers={"x-goog-api-key": gemini}, json={
                    "systemInstruction": {"parts": [{"text": prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 512,
                                         "responseMimeType": "application/json"},
                }, timeout=8)
            else:
                response = requests.post(f"{ARVAN_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {arvan}", "Content-Type": "application/json"},
                    json={"model": ARVAN_FALLBACK_MODELS[0], "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                        "temperature": 0.1, "max_completion_tokens": 512},
                    allow_redirects=False, timeout=8)
            if response.status_code != 200:
                print(f"[REEL-TITLE-AI] {stage} {provider}: HTTP {response.status_code}")
                return None
            data = response.json()
            raw = (data["candidates"][0]["content"]["parts"][0]["text"] if provider == "Gemini"
                   else data["choices"][0]["message"]["content"])
            result = json.loads(raw)
            if not isinstance(result, dict):
                print(f"[REEL-TITLE-AI] {stage} {provider}: invalid JSON object")
                return None
            return result
        except Exception as exc:
            print(f"[REEL-TITLE-AI] {stage} {provider}: {type(exc).__name__}")
            return None

    payload = {"official_caption": caption}
    if source_packaging.instagram_caption_headline(caption).endswith((":", "：")):
        speaker, _ = source_packaging.attributed_reel_body(caption)
        payload.update(required_title_prefix=speaker + ": ", evidence_source="verbatim body only, exclude poll and tags")
    for provider in providers:
        diagnostics = {}
        offer = source_packaging.check_full_reel_draft(
            call(provider, "draft", REEL_FULL_DRAFT, payload), caption, diagnostics=diagnostics)
        if not offer:
            print(f"[REEL-TITLE-AI] draft {provider}: no supported headline reason={diagnostics.get('reason', 'unknown')}")
            continue
        # A verifier's explicit rejection is authoritative; only invalid or absent
        # decisions may use the remaining call on the alternate provider.
        for verifier in [provider] + [other for other in providers if other != provider]:
            if not remaining:
                break
            review = call(verifier, "verify", REEL_FULL_VERIFY, {"official_caption": caption, **offer})
            if isinstance(review, dict) and isinstance(review.get("supported"), bool):
                print(f"[REEL-TITLE-AI] verify {verifier}: {'supported' if review['supported'] else 'rejected'}")
                return offer["title"] if review["supported"] else ""
            print(f"[REEL-TITLE-AI] verify {verifier}: unavailable or invalid decision")
        return ""
    return ""
