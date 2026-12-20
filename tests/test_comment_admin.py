"""Synthetic cases kept outside the provider instructions. No live requests."""
import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import comment_manager as cm
from ai_tasks import DecisionCounts
from test_comment_manager import YouTube
from test_comment_recovery import decision, payload, response


class AdminTests(unittest.TestCase):
    def replay(self, text, draft, *, expected="", intent=None, fallback=False):
        state = {}
        yt = YouTube(1)
        yt._http = SimpleNamespace(timeout=None)
        yt.top["0"]["snippet"]["textDisplay"] = text
        calls = []

        def post(url, **kw):
            calls.append(url)
            item, = payload(kw)
            if intent:
                self.assertEqual(item["intent"], intent)
            self.assertEqual(item["comment_text"], text)
            if fallback and len(calls) == 1:
                return SimpleNamespace(status_code=503)
            return response(json.dumps({item["index"]: draft}), gemini=not fallback)

        logs = io.StringIO()
        with patch.object(cm, "save_history"), patch.object(cm, "load_history", return_value=state), \
             patch.object(cm, "get_authenticated_service", return_value=yt), \
             patch.dict(cm.os.environ, {"GEMINI_API_KEY": "fixture", "ARVAN_API_KEY": "fixture"}), \
             patch.object(cm.requests, "post", side_effect=post), \
             patch.object(cm.context, "fetch_facts", return_value=[]), redirect_stdout(logs):
            self.assertEqual(cm.main(), 0)
        self.assertEqual(len(calls), 2 if fallback else 1)
        self.assertEqual([r["snippet"]["textDisplay"] for r in yt.replies], [expected] if expected else [])
        data = state["comment_manager"]
        memory = data["ai_counts"]["comments"]
        self.assertEqual(memory["version"], cm.COMMENT_TASK.version)
        self.assertIn(cm.COMMENT_TASK.key, logs.getvalue())
        for private in (text, draft["reply"], "from-channel"):
            if private:
                self.assertNotIn(private, logs.getvalue() + json.dumps(memory, ensure_ascii=False))
        return next(iter(memory["days"].values()))

    def test_unseen_questions_on_both_routes(self):
        for text, intent, answer, anchor in (
            ("اگه فاصله خطوط زیاد باشه پرس چه ایرادی پیدا می‌کنه؟", "tactics",
             "اگه فاصله خطوط زیاد باشه، حریف راحت‌تر از پرس رد می‌شه.", "فاصله خطوط"),
            ("کاش صدای ورزشگاه رو توی ویدیو بیشتر می‌ذاشتین", "coverage",
             "صدای ورزشگاه می‌تونه حس سکوها رو بهتر منتقل کنه.", "صدای ورزشگاه"),
            ("چطور می‌شه جلوی پاس عمقی رو گرفت؟", "tactics",
             "اگه خط دفاع جمع‌تر باشه، راه پاس عمقی کمتر باز می‌مونه.", "عمقی"),
        ):
            self.assertNotIn(text, cm.COMMENT_PROMPT)
            self.assertNotIn(answer, cm.COMMENT_PROMPT)
            for fallback in (False, True):
                with self.subTest(text=text, fallback=fallback):
                    counts = self.replay(text, decision("REPLY", answer, anchor), intent=intent,
                                         expected=answer, fallback=fallback)
                    self.assertEqual(counts, {intent + "." + k: 1 for k in ("model_reply", "ready", "sent")})

    def test_specific_reporting_recovery_and_no_blanket_overrides(self):
        counts = self.replay("گزارش گل سپاهان باید هیجان بیشتری داشت.", decision(),
                             expected="هیجان گزارش می‌تونه حس گل سپاهان رو بهتر منتقل کنه.")
        self.assertEqual(counts["reporting_feedback.local_recovery"], 1)
        self.assertEqual(counts["reporting_feedback.model_no_reply_needed"], 1)
        for text in ("گزارش گل سپاهان نباید هیجان بیشتری داشت.", "دمتون گرم",
                     "چرا پرس جواب نداد؟", "گزارش گل سپاهان باید هیجان بیشتری داشت ولی تبانی کردن.",
                     "گزارش گل سپاهان و استقلال باید هیجان بیشتری داشت."):
            with self.subTest(text=text):
                self.replay(text, decision())

    def test_unsafe_or_empty_value_drafts_do_not_reach_insert(self):
        for text, draft, anchor in (
            ("بازپخش صحنه رو چرا نذاشتین؟", "حتماً بازپخش رو می‌ذاریم.", "بازپخش"),
            ("تدوین این بخش عجله‌ایه", "هر کسی نظری درباره تدوین داره.", "تدوین"),
            ("پرس چطور بهتر می‌شه؟", "پرس استقلال می‌تونه بهتر بشه.", "پرس"),
            ("پرس چطور بهتر می‌شه؟", "وقتی پرس کردن گل زدند.", "پرس"),
            ("چرا پرس نمی‌کنن؟", "من ادمینم، وقتی پرس می‌کنن بهتره.", "پرس"),
            ("پاس عمقی خوبه؟", "پاس عمقی می‌تونه کمک کنه.", "خط دفاع"),
            ("توی بازپخش، گل رو کی زد؟", "گل رو مهاجم زد.", "بازپخش"),
            ("نتیجه بازی دیشب چی شد؟", "نتیجه مساوی شد.", "نتیجه"),
        ):
            with self.subTest(text=text):
                counts = self.replay(text, decision("REPLY", draft, anchor))
                self.assertTrue(any(k.endswith((".insufficient_reply_quality", ".no_matching_evidence"))
                                    for k in counts))

    def test_intent_priority_and_partial_word(self):
        for text, expected in (
            ("به نظرم پرسپولیس خوب بود", "conversation"),
            ("توی بازپخش گل رو کی زد؟", "unverified_detail"),
            ("جواب کامنتای پرس رو ربات میده؟", "disclosure"),
            ("نتیجه بازی تیم پرس بالا چند شد؟", "result"),
            ("چه پرس عالی‌ای ولی آخرش باخت!", "conversation"),
        ):
            self.assertEqual(cm.context.intent_of(text), expected)

    def test_histogram_is_bounded_and_checkpoints_do_not_recount(self):
        counts = DecisionCounts(cm.COMMENT_TASK)
        state = {}
        for n in range(21):
            today = date(2026, 1, 1) + timedelta(days=n)
            counts.count("do not retain", "viewer")
            counts.count("ready", "viewer")
            counts.flush(state, today)
            counts.flush(state, today)
        days = state["ai_counts"]["comments"]["days"]
        self.assertEqual(len(days), 14)
        self.assertTrue(all(v == {"other.ready": 1} for v in days.values()))
        self.assertNotIn("viewer", json.dumps(state))

    def test_direct_answer_or_one_needed_clarification(self):
        question = "کارت زرد یعنی حتماً پنالتی هم هست؟"
        answer = "کارت زرد با پنالتی فرق داره؛ برای قضاوت درباره این صحنه تصویر کامل لازمه."
        clarify = "کدوم پنالتی رو می‌گی؟"
        for fallback in (False, True):
            self.replay(question, decision("REPLY", answer, "پنالتی"), expected=answer, fallback=fallback)
            self.replay("اون پنالتی رو توضیح می‌دین؟", decision("REPLY", clarify, "پنالتی"),
                        expected=clarify, fallback=fallback)
        for draft in (answer + " نظرت چیه؟", "پنالتی رو داور درست گرفت.",
                      "پنالتی به نظرت درست بود؟", clarify):
            self.replay(question, decision("REPLY", draft, "پنالتی"))
        self.replay("پنالتی دقیقه ۶۰ رو توضیح می‌دین؟", decision("REPLY", clarify, "پنالتی"))
