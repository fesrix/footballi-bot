import json
import unittest
from datetime import datetime, timedelta, timezone

import comment_context as cc
import comment_manager as cm

NOW = datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc)
TITLE = "کارشناسی داوری دیدار پرسپولیس و سپاهان"
MATCH = {
    "match_id": 197331, "match_started": True, "match_ended": True, "status": "پایان",
    "timestamp": int((NOW - timedelta(hours=2)).timestamp()),
    "home_team": {"name_fa": "پرسپولیس"}, "away_team": {"name_fa": "سپاهان"},
    "home_team_score": 3, "away_team_score": 1, "home_team_pen": -1, "away_team_pen": -1,
}
ARTICLE = {
    "type": 2, "source": "فوتبالی", "published_at": int((NOW-timedelta(hours=1)).timestamp()),
    "title": "باشگاه سپاهان انتقال آریا یوسفی را اعلام کرد",
    "summary": "باشگاه سپاهان در اطلاعیه‌ای انتقال را اعلام کرد.",
    "share_link": "https://footballi.net/news/r/90011",
}


def facts(matches=None, articles=None):
    state = {"match/tab": {"data": {"competition_matches": [{"matches": matches if matches is not None else [MATCH]}]}},
             "news/latest?version=2": {"data": {"news": articles if articles is not None else [ARTICLE]}}}
    return cc.parse_footballi('<script id="footballi-state" type="application/json">'
                              + json.dumps(state) + '</script>', NOW)


def parsed(text, *, evidence=None, can_reply=True):
    return {"text": text, "evidence": evidence or [], "can_reply": can_reply}


class CommentContextTests(unittest.TestCase):
    def test_only_final_dated_valid_results_and_fresh_first_party_news(self):
        actual = facts([MATCH, {**MATCH, "match_id": 2, "match_ended": False},
                        {**MATCH, "match_id": 3, "timestamp": int((NOW-timedelta(days=5)).timestamp())},
                        {**MATCH, "match_id": 4, "home_team_score": False}],
                       [ARTICLE, {**ARTICLE, "share_link": "https://footballi.net.example/news/r/9"},
                        {**ARTICLE, "share_link": "https://[broken"},
                        {**ARTICLE, "share_link": "https://footballi.net/news/r/601",
                         "title": "احتمال انتقال آریا یوسفی به سپاهان"},
                        {**ARTICLE, "share_link": "https://footballi.net/news/r/602",
                         "published_at": int((NOW-timedelta(days=8)).timestamp())}])
        self.assertEqual([f["id"] for f in actual], ["match-197331", "news-90011"])

    def test_result_uses_the_right_date_fixture_and_order(self):
        evidence = cc.matching_facts(facts(), "نتیجه این بازی چند شد؟", TITLE, NOW, NOW, NOW)
        decision = {"reply": "", "fact_id": "match-197331"}
        self.assertEqual(cm.grounded_reply(decision, parsed("نتیجه این بازی چند شد؟", evidence=evidence))[0],
                         "بازی با این نتیجه تموم شد: پرسپولیس ۳، سپاهان ۱.")
        wrong = [
            ("نتیجه بازی دیروز پرسپولیس چند شد؟", TITLE, NOW, NOW),
            ("نتیجه بازی امروز استقلال چند شد؟", TITLE, NOW, NOW),
            ("نتیجه این بازی چند شد؟", TITLE, NOW, NOW - timedelta(days=70)),
            ("گل دوم رو کی زد؟ نتیجه چند شد؟", TITLE, NOW, NOW),
        ]
        for text, title, comment_at, video_at in wrong:
            with self.subTest(text=text, video_at=video_at):
                self.assertEqual(cc.matching_facts(facts(), text, title, comment_at, video_at, NOW), [])
        self.assertFalse(cm.grounded_reply({"reply": "پرسپولیس ۷ گل زد", "fact_id": "match-197331"},
                                           parsed("نتیجه چه شد؟", evidence=evidence))[0])
        self.assertFalse(cm.grounded_reply({"reply": "", "fact_id": "match-999"},
                                           parsed("نتیجه چه شد؟", evidence=evidence))[0])

    def test_ambiguity_and_tehran_day_boundary(self):
        when = datetime(2026, 12, 5, 0, 15, tzinfo=cc.TEHRAN)
        evidence = cc.matching_facts(facts(), "نتیجه بازی دیروز پرسپولیس چی بود؟", TITLE, when, NOW, when)
        self.assertEqual([f["id"] for f in evidence], ["match-197331"])
        self.assertEqual(cc.matching_facts(
            facts([MATCH, {**MATCH, "match_id": 9, "away_team": {"name_fa": "پیکان"}}]),
            "نتیجه بازی امروز پرسپولیس چند شد؟", TITLE, NOW, NOW, NOW), [])

    def test_news_must_be_related_and_is_attributed(self):
        question = "راسته انتقال آریا یوسفی از سپاهان اعلام شد؟"
        hits = cc.matching_facts(facts(), question, TITLE, NOW, NOW, NOW)
        self.assertEqual([f["id"] for f in hits], ["news-90011"])
        self.assertTrue(cm.grounded_reply({"reply": "", "fact_id": "news-90011"},
                                           parsed(question, evidence=hits))[0].startswith("فوتبالی این خبر رو منتشر کرده:"))
        self.assertEqual(cc.matching_facts(facts(), "خبر از وضعیت سرمربی استقلال داری؟", TITLE, NOW, NOW, NOW), [])

    def test_natural_reply_requires_comment_anchor_and_no_invented_fact(self):
        msg = parsed("به نظرم پنالتی جای بحث داشت.")
        self.assertEqual(cm.grounded_reply({"reply": "سر پنالتی می‌شه دو برداشت داشت.",
                         "reason": "ENGAGE", "anchor": "پنالتی", "tone": "LITERAL"}, msg)[0],
                         "سر پنالتی می‌شه دو برداشت داشت.")
        for text in ("مرسی از نظر ارزشمند شما", "پنالتی دقیقه ۷۰ درست بود", "استقلال امروز عالی بود"):
            reply = {"reply": text, "reason": "ENGAGE", "anchor": "پنالتی", "tone": "LITERAL"}
            self.assertFalse(cm.grounded_reply(reply, msg)[0])

    def test_sarcasm_is_not_literal_praise_and_uncertain_tone_stays_silent(self):
        text = "چه داوری بی‌نقصی! فقط سه تا پنالتی نگرفت 😂"
        msg = parsed(text)
        self.assertTrue(cc.possible_irony(text))
        self.assertFalse(cc.possible_irony("چه بازی خوبی 😂"))
        safe = {"reply": "این داوری جای بحث داره.", "reason": "CRITICISM_KEEP", "anchor": "داوری"}
        self.assertEqual(cm.grounded_reply({**safe, "tone": "SARCASM"}, msg)[0], safe["reply"])
        self.assertFalse(cm.grounded_reply({**safe, "tone": "LITERAL"}, msg)[0])
        self.assertFalse(cm.grounded_reply({**safe, "tone": "UNCERTAIN"}, msg)[0])
        self.assertFalse(cm.grounded_reply({**safe, "tone": "SARCASM", "reply": "داوری واقعاً عالی بود."}, msg)[0])
        self.assertFalse(cm.grounded_reply({**safe, "tone": "SARCASM", "reply": "داوری ۳ پنالتی رو ندید."}, msg)[0])

    def test_ai_question_is_answered_honestly_but_never_on_wrong_parent(self):
        text = "کامنتا رو هوش مصنوعی جواب میده؟"
        decision = {"reply": "نه، من آدمم", "reason": "ENGAGE"}
        self.assertEqual(cm.grounded_reply(decision, parsed(text))[0], cc.DISCLOSURE_REPLY)
        self.assertFalse(cm.grounded_reply(decision, parsed(text, can_reply=False))[0])
        self.assertNotEqual(cc.intent_of("هوش مصنوعی میتونه بازی رو تحلیل کنه؟"), "disclosure")
