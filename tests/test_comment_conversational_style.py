import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import comment_manager as cm
from test_comment_manager import YouTube
from test_comment_recovery import payload


def decision(reply="", *, anchor="", tone="LITERAL", fact_id="", action="REPLY"):
    return {"action": action, "reply": reply,
            "reason": "ENGAGE" if action == "REPLY" else "NO_REPLY_NEEDED",
            "anchor": anchor, "fact_id": fact_id, "tone": tone}


class ConversationalCommentStyleTests(unittest.TestCase):
    def test_primary_and_fallback_use_same_style_at_actual_reply_boundary(self):
        now = datetime.now(timezone.utc)
        evidence = {"id": "fixture-match", "kind": "result", "home": "پرسپولیس", "away": "سپاهان",
                    "score": (3, 1), "penalties": None, "at": now,
                    "source": "https://footballi.net/match/17"}
        cases = (
            ("به نظرم پنالتی سختگیرانه بود.", decision("سر پنالتی می‌شه نظرهای متفاوتی داشت.", anchor="پنالتی"),
             None),
            ("به نظرم پنالتی سختگیرانه بود.",
             decision("برای قضاوت درباره پنالتی، شدت تماس هم مهمه.", anchor="پنالتی"),
             "برای قضاوت درباره پنالتی، شدت تماس هم مهمه."),
            ("چه داوری بی‌نقصی! فقط سه تا پنالتی نگرفت 😂",
             decision("سر داوری می‌شه نظرهای مختلفی داشت.", anchor="داوری", tone="SARCASM"),
             None),
            ("چه داوری بی‌نقصی! فقط سه تا پنالتی نگرفت 😂",
             decision("انگار حرفت بیشتر سر صحنه‌های پنالتیه؛ کدوم پنالتی رو می‌گی؟", anchor="پنالتی", tone="SARCASM"),
             "انگار حرفت بیشتر سر صحنه‌های پنالتیه؛ کدوم پنالتی رو می‌گی؟"),
            ("نتیجه بازی امروز پرسپولیس چند شد؟", decision(fact_id="fixture-match"),
             "بازی با این نتیجه تموم شد: پرسپولیس ۳، سپاهان ۱."),
            ("مرسی از کانال خوبتون.", decision(action="IGNORE"), None),
            ("به نظرم بخش مربوط به تمرین خیلی خوب بود.", decision("مرسی که به تمرین دقت کردی.", anchor="تمرین"),
             "مرسی که به تمرین دقت کردی."),
            ("گزارشگر باید بی‌طرف باشه، حتی اگه طرفدار یه تیمه.",
             decision("با تشکر از نظر ارزشمند شما", anchor="گزارشگر"),
             "بی‌طرف موندن توی لحظه‌های حساس، به گزارش اعتبار می‌ده."),
            ("این جواب کامنت‌ها رو ربات می‌نویسه؟", decision(),
             "آره، این جواب خودکاره و ربات فوتبالی از هوش مصنوعی هم کمک می‌گیره."),
        )
        for fallback in (False, True):
            for text, response, expected in cases:
                with self.subTest(fallback=fallback, text=text):
                    youtube = YouTube(1)
                    youtube.top["0"]["snippet"]["textDisplay"] = text
                    state = {}
                    worker = cm.CommentReview(state, youtube, time.monotonic() + 210)
                    worker.channel_id = "owner"
                    prompts = []
                    def fake_post(url, **kwargs):
                        body = kwargs["json"]
                        index = payload(kwargs)[0]["index"]
                        if "systemInstruction" in body:
                            prompts.append(body["systemInstruction"]["parts"][0]["text"])
                            if fallback:
                                return SimpleNamespace(status_code=503)
                            return SimpleNamespace(status_code=200, json=lambda: {"candidates":[
                                {"content":{"parts":[{"text":json.dumps({index:response}, ensure_ascii=False)}]}}]})
                        prompts.append(body["messages"][0]["content"])
                        return SimpleNamespace(status_code=200, json=lambda: {"choices":[
                            {"message":{"content":json.dumps({index:response}, ensure_ascii=False)}}]})
                    with patch.object(cm, "save_history"), \
                         patch.dict("os.environ", {"GEMINI_API_KEY":"fixture","ARVAN_API_KEY":"fixture"}), \
                         patch.object(cm.requests, "post", side_effect=fake_post), \
                         patch.object(cm.context, "fetch_facts", return_value=[evidence]):
                        worker.scan(None, 1)
                        worker.review_pending()
                        worker.apply_decisions()
                    self.assertEqual(len(prompts), 2 if fallback else 1)
                    self.assertTrue(all(prompt == cm.COMMENT_PROMPT for prompt in prompts))
                    self.assertIn("لحن گفتاری رایج ایران", prompts[0])
                    self.assertIn("می‌باشد", prompts[0])
                    self.assertIn("شایان ذکر است", prompts[0])
                    self.assertEqual(youtube.insert_calls, int(expected is not None))
                    if expected is not None:
                        self.assertEqual(youtube.replies[0]["snippet"]["textDisplay"], expected)

    def test_clear_reporting_feedback_can_be_rescued_at_reply_boundary(self):
        feedback = "گزارشگر باید بی‌طرف باشه، حتی اگه طرفدار یه تیمه."
        ignore = decision(action="IGNORE")
        cases = (
            (feedback, ignore, 1),
            (feedback, {**ignore, "reason": "CRITICISM_KEEP"}, 1),
            (feedback, {**ignore, "reason": "UNCERTAIN_KEEP", "tone": "UNCERTAIN"}, 0),
            ("عالی بود 👏", ignore, 0),
            ("گزارشگر طرفدار تیمه و رشوه گرفته، باید بی‌طرف باشه.", ignore, 0),
            ("چه گزارش عالی و بی‌نقصی، فقط گزارشگر گل رو ندید 😂", ignore, 0),
            ("نتیجه پرسپولیس چند شد؟", ignore, 0),
        )
        for text, response, expected in cases:
            with self.subTest(text=text, reason=response["reason"]):
                youtube = YouTube(1)
                youtube.top["0"]["snippet"]["textDisplay"] = text
                worker = cm.CommentReview({}, youtube, time.monotonic() + 210)
                worker.channel_id = "owner"
                with patch.object(cm, "save_history"), \
                     patch.object(cm, "ai_evaluate_comments", return_value={"0": response}) as model, \
                     patch.object(cm.context, "fetch_facts", return_value=[]):
                    worker.scan(None, 1)
                    worker.review_pending()
                    worker.apply_decisions()
                model.assert_called_once()
                self.assertEqual(youtube.insert_calls, expected)
                if expected:
                    self.assertIn("بی‌طرف", youtube.replies[0]["snippet"]["textDisplay"])

    def test_rescue_never_reopens_a_thread_or_previously_reviewed_comment(self):
        text = "گزارشگر باید بی‌طرف باشه."
        approved_ignore = decision(action="IGNORE")
        for comment in ({"can_reply": False}, {"can_reply": True, "reply_only": True}):
            self.assertEqual(cm.recover_clear_reporting_reply(approved_ignore, {**comment, "text": text}, ()), "")

    def test_fact_renderer_keeps_exact_names_scores_and_reported_wording(self):
        result = {"kind":"result", "home":"تیم نمونه شمال", "away":"تیم نمونه جنوب",
                  "score":(2,2), "penalties":(4,5)}
        self.assertEqual(cm.context.render_fact(result),
            "بازی با این نتیجه تموم شد: تیم نمونه شمال ۲، تیم نمونه جنوب ۲. توی پنالتی‌ها هم تیم نمونه شمال ۴، تیم نمونه جنوب ۵.")
        title = "مربی نمونه: «بازیکن هنوز آماده نیست»"
        self.assertEqual(cm.context.render_fact({"kind":"news","title":title}),
                         "فوتبالی این خبر رو منتشر کرده: " + title)
