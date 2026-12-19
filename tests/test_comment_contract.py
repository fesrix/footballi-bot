"""Synthetic runner replays. No real comment, key, or captured model text."""
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import comment_manager as cm
from test_comment_manager import YouTube
from test_comment_recovery import decision, payload, response


def row(code="IGNORE:NO_REPLY_NEEDED", reply="", anchor=""):
    return dict(decision=code, reply=reply, anchor=anchor, fact_id="", tone="LITERAL")


class ContractTests(unittest.TestCase):
    def run_worker(self, yt, state, post):
        yt._http = SimpleNamespace(timeout=None)
        log = io.StringIO()
        with patch.dict(cm.os.environ, {"GEMINI_API_KEY": "fixture", "ARVAN_API_KEY": "fixture"}), \
             patch.object(cm, "load_history", return_value=state), patch.object(cm, "save_history"), \
             patch.object(cm, "get_authenticated_service", return_value=yt), \
             patch.object(cm.requests, "post", side_effect=post), redirect_stdout(log):
            self.assertEqual(cm.main(), 0)
        return log.getvalue()

    def test_outage_eight_invalid_then_four_valid_and_blocked_draft(self):
        yt, state, calls = YouTube(12), {}, []
        yt.top["8"]["snippet"]["textDisplay"] = "پرس چه فایده‌ای داره؟"
        def post(url, **kw):
            items = payload(kw)
            keys = [i["index"] for i in items]
            calls.append(keys)
            if len(calls) == 1:
                raise cm.requests.ReadTimeout("secret fixture")
            if len(calls) == 2:
                raise cm.requests.ReadTimeout()
            if len(calls) == 3:
                self.assertEqual(kw["json"]["model"], "GPT-4.1-Nano")
                # One possible failure shape. The production subreason is unknown.
                return response(json.dumps({k: dict(decision(), reason="private invalid reason") for k in keys}))
            self.assertIn("gemini-3.5-flash-lite", url)
            rows = {k: row() for k in keys}
            rows[keys[0]] = row("REPLY:ENGAGE", "پرس امروز عالی بود", "پرس")
            return response(json.dumps(rows), gemini=True)
        log = self.run_worker(yt, state, post)
        self.assertEqual(list(map(len, calls)), [8, 8, 8, 4])
        self.assertEqual(calls[0], calls[2])
        self.assertEqual(yt.insert_calls, 0)
        self.assertEqual(len(state["comment_manager"]["queue"]), 8)
        self.assertEqual(state["comment_manager"]["last_run"]["reviewed"], 4)
        for label in ('"unknown_reason": 8', 'contract_paused_for_run', 'insufficient_reply_quality',
                      'model_no_reply_needed', '"timeout": 1'):
            self.assertIn(label, log)
        for private in ("secret fixture", "private invalid reason", "پرس", calls[0][0]):
            self.assertNotIn(private, log)

        retry_sizes = []
        def retry(url, **kw):
            items = payload(kw)
            retry_sizes.append(len(items))
            return response(json.dumps({i["index"]: row() for i in items}), gemini=True)
        with patch.object(cm.time, "time", return_value=time.time()+1800):
            self.run_worker(yt, state, retry)
        self.assertEqual(retry_sizes, [4, 4])
        self.assertFalse(state["comment_manager"]["queue"])

    def test_503_partial_fallback_and_single_real_insert_boundary(self):
        yt, state, calls = YouTube(3), {}, []
        yt.top["1"]["snippet"]["textDisplay"] = "چطور جلوی پاس عمقی رو بگیریم؟"
        draft = "اگه خط دفاع جمع‌تر باشه، فضای پاس عمقی کمتر می‌شه."
        def post(url, **kw):
            keys = [i["index"] for i in payload(kw)]
            calls.append(keys)
            body = kw["json"]
            self.assertLessEqual(kw["timeout"][1], 14)
            if len(calls) == 1:
                self.assertIn("REPLY:ENGAGE", body["systemInstruction"]["parts"][0]["text"])
                return SimpleNamespace(status_code=503)
            self.assertLessEqual(body["max_completion_tokens"], 1024)
            if len(calls) == 2:
                return response(json.dumps({keys[0]: row(), keys[1]: row("REPLY:NOT_A_CODE")}))
            return response(json.dumps({keys[0]: row("REPLY:ENGAGE", draft, "عمقی"),
                                        keys[1]: row(), calls[0][0]: row("DELETE:FAMILY_ABUSE")}))
        log = self.run_worker(yt, state, post)
        self.assertEqual(calls, [calls[0], calls[0], calls[0][1:]])
        self.assertEqual(yt.insert_calls, 1)
        self.assertEqual(yt.replies[0]["snippet"]["textDisplay"], draft)
        self.assertIn('"status": 503', log)
        self.assertIn('"tactics.sent": 1', log)
        self.assertIn("index_unknown_or_resolved", log)

    def test_no_inference_from_ambiguous_or_malformed_decision(self):
        for raw in (dict(row(), action="DELETE"), row("DELETE:ENGAGE"),
                    row("DELETE:FAMILY_ABUSE", reply="x"), dict(row("DELETE:HATE_OR_THREAT"), tone="UNCERTAIN"),
                    row("IGNORE:UNKNOWN"), row(["DELETE:SPAM_SCAM"])):
            expanded = cm._expand_decision(raw)
            self.assertTrue(expanded is None or cm._provider_decision_issue(expanded))
        self.assertTrue(cm._provider_decision_valid(cm._expand_decision(row("DELETE:FAMILY_ABUSE"))))

    def test_systemic_invalid_isolated_without_repeating_or_charging_unattempted_rows(self):
        yt, state, calls = YouTube(12), {}, []
        def post(url, **kw):
            calls.append(url)
            return response(json.dumps({i["index"]: row("bad") for i in payload(kw)}),
                            gemini="systemInstruction" in kw["json"])
        self.run_worker(yt, state, post)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(state["comment_manager"]["queue"]), 12)
        self.assertEqual(state["comment_manager"]["last_run"]["ai_retries"], 8)
        self.assertFalse(yt.insert_calls)

    def test_eight_valid_fallback_drafts_are_independently_checked(self):
        # Recreate the provider sequence, not the unknown historic draft texts.
        cases = [
            ("توپ دوم رو چطور جمع کنیم؟", "اگه هافبک نزدیک باشه، توپ دوم راحت‌تر جمع می‌شه.", "توپ دوم", ""),
            ("چرا تعویض دیرهنگام ریسکه؟", "تعویض دیرهنگام می‌تونه فرصت هماهنگی رو کم کنه.", "«تعویض»", ""),
            ("ارسال زمینی بهتر نیست؟", "ارسال زمینی می‌تونه مفید باشه.", "سانتر", "draft_anchor_mismatch"),
            ("چطور وینگر آزاد می‌شه؟", "وقتی وینگر عرض بده، فضا باز می‌شه.", "", "draft_missing_anchor"),
            ("داوری جای بحث داره", "سر داوری می‌شه نظرهای مختلفی داشت.", "داوری", "draft_filler"),
            ("چه شوت عالی فقط باز هم نزد!", "آره، شوت عالی بود.", "شوت", "draft_tone"),
            ("تعویض دیر بود", "تعویض دقیقه ۷۰ بود.", "تعویض", "draft_fact"),
            ("به نظرم استقلال تو حمله مشکل داره", "استقلال هوادارای زیادی داره.", "استقلال", "draft_club_only"),
        ]
        yt, state, calls = YouTube(len(cases)), {}, []
        for index, (text, *_) in enumerate(cases):
            yt.top[str(index)]["snippet"]["textDisplay"] = text

        def post(url, **kw):
            items = payload(kw)
            calls.append([item["index"] for item in items])
            self.assertEqual([i["intent"] for i in items], ["conversation"] * 8)
            if len(calls) == 1:
                return SimpleNamespace(status_code=503)
            self.assertEqual(kw["json"]["model"], "GPT-4o-mini")
            self.assertEqual(kw["json"]["max_completion_tokens"], 2048)
            return response(json.dumps({i["index"]: row("REPLY:ENGAGE", draft, anchor)
                                        for i, (_, draft, anchor, _) in zip(items, cases)}))

        # These are distinct top-level threads, each with no previous reply.
        with patch.object(cm.CommentReview, "list_replies", return_value={"items": []}):
            log = self.run_worker(yt, state, post)
        self.assertEqual(calls, [calls[0], calls[0]])
        self.assertIn('"conversation.model_reply": 8', log)
        self.assertIn('"conversation.insufficient_reply_quality": 6', log)
        self.assertIn('"conversation.ready": 2', log)
        for text, draft, _, reason in cases:
            if reason:
                self.assertIn(f'"conversation.{reason}": 1', log)
            self.assertNotIn(text, log)
            self.assertNotIn(draft, log)
        self.assertIn('"conversation.sent": 2', log)
        self.assertEqual([r["snippet"]["textDisplay"] for r in yt.replies], [cases[0][1], cases[1][1]])

    def test_compounds_require_complete_words_and_no_claims(self):
        for text, draft, anchor, ok in (
            ("ضربه‌ایستگاهی چطور بهتر می‌شه؟", "اگه دیوار جا بده، ضربه ایستگاهی خطرناک‌تر می‌شه.", "ضربه‌ایستگاهی", True),
            ("چرا ارسال بلند؟", "ارسال بلندتر می‌تونه مفید باشه.", "ارسال بلند", False),
            ("چرا ارسال بلند؟", "ارسال بلند باعث گل شد.", "ارسال بلند", False),
            ("سانتر خوب بود", "سانتر خوب بود", "«سانتر»", False),
            ("دفاع چطور بهتر می‌شه؟", "دفاع امروز عالی بود.", "«دفاع»", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(cm.context.conversational_reply(text, draft, anchor, "LITERAL"), ok)
