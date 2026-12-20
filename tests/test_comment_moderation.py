"""Synthetic comments through discovery, provider parsing and the write boundary."""
import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import comment_manager as cm
from test_comment_manager import YouTube
from test_comment_recovery import payload, response


SPORT = "تمرین تیم فوتبال با امیر نمونه پیش از بازی"
PERSON = "DELETE:TARGETED_PROFANITY"
POLITICS = "DELETE:POLITICAL_INVECTIVE"


class ModerationTests(unittest.TestCase):
    def replay(self, text, code, *, title=SPORT, tone="LITERAL", fallback=False,
               remove=False, edit=None, owner=False, description="", channel="owner"):
        state = {}
        yt = YouTube(1)
        yt._http = SimpleNamespace(timeout=None)
        yt.top["0"]["snippet"]["textDisplay"] = text
        yt.videos = lambda: SimpleNamespace(list=lambda **kw: SimpleNamespace(
            execute=lambda: {"items": [{"id": "video", "snippet": {"title": title, "description": description, "channelId": channel}}]}))
        writes = []
        api = yt.comments()
        api.setModerationStatus = lambda **kw: SimpleNamespace(execute=lambda: writes.append(kw))
        yt.comments = lambda: api
        calls = []

        def post(url, **kw):
            calls.append(url)
            if fallback and len(calls) == 1:
                return SimpleNamespace(status_code=503)
            item, = payload(kw)
            self.assertEqual(item["comment_text"], text)
            if edit:
                yt.top["0"]["snippet"]["textDisplay"] = edit
            if owner:
                yt.top["0"]["snippet"]["authorChannelId"]["value"] = "owner"
            value = dict(decision=code, reply="", anchor="", fact_id="", tone=tone)
            return response(json.dumps({item["index"]: value}), gemini=not fallback)

        logs = io.StringIO()
        with patch.object(cm, "save_history"), patch.object(cm, "load_history", return_value=state), \
             patch.object(cm, "get_authenticated_service", return_value=yt), \
             patch.dict(cm.os.environ, {"GEMINI_API_KEY": "fixture", "ARVAN_API_KEY": "fixture"}), \
             patch.object(cm.requests, "post", side_effect=post), \
             patch.object(cm.context, "fetch_facts", return_value=[]), redirect_stdout(logs):
            self.assertEqual(cm.main(), 0)
        self.assertEqual(len(calls), 2 if fallback else 1)
        self.assertEqual(writes, [{"id": "0", "moderationStatus": "rejected"}] if remove else [])
        self.assertFalse(yt.replies)
        data = state["comment_manager"]
        self.assertNotIn(text, logs.getvalue() + json.dumps(data, ensure_ascii=False))
        self.assertEqual(data["last_run"]["deleted"], int(remove))
        if remove:
            self.assertEqual(data["records"]["0"]["reason"], code.split(":")[1])
        return data

    def test_clear_direct_attacks_on_primary_and_fallback(self):
        for text, code in (("امیر نمونه، تو حرام‌زاده هستی!", PERSON),
                           ("اين مربی یه حرومزاده‌ست", PERSON),
                           ("گوه تو شرف همه سیاستمدارها", POLITICS)):
            for fallback in (False, True):
                with self.subTest(text=text, fallback=fallback):
                    self.replay(text, code, fallback=fallback, remove=True)

    def test_bad_delete_votes_are_vetoed(self):
        for text, code in (
            ("داور بی‌شرف، این چه قضاوتیه؟", PERSON),
            ("مربی تیم افتضاحه، تعویض‌ها فاجعه بود", PERSON),
            ("استقلال با این دفاع هیچ شانسی نداره", PERSON),
            ("به داور گفتن حرامزاده، این کار درست نیست", PERSON),
            ("«این مربی یه حرومزاده‌ست»", PERSON),
            ("داور ح***زاده", PERSON),
            ("اون بازیکن حرامزاده نیست", PERSON),
            ("آرش فرضی، تو حرامزاده هستی", PERSON),
            ("چرا دولت جلوی ورود زنان به ورزشگاه رو می‌گیره؟", POLITICS),
            ("لعنت به سیاست‌های فدراسیون و وزارت ورزش", POLITICS),
            ("مجلس باید قانون مالکیت باشگاه‌ها رو تغییر بده", POLITICS),
            ("گوه تو شرف همه سیاستمدارها که ورزشگاه رو بستن", POLITICS),
            ("یکی نوشت گوه تو شرف همه سیاستمدارها", POLITICS),
            ("گوه تو شرف همه سیاستمدارها", PERSON),
        ):
            with self.subTest(text=text):
                data = self.replay(text, code)
                self.assertEqual(data["records"]["0"]["reason"], "UNCERTAIN_KEEP")

    def test_no_keyword_action_context_and_last_moment_changes(self):
        text = "گوه تو شرف همه سیاستمدارها"
        self.replay(text, "IGNORE:UNCERTAIN_KEEP")
        self.replay(text, POLITICS, tone="SARCASM")
        self.replay(text, POLITICS, title="")
        self.replay(text, POLITICS, title="گفتگو | بازی فوتبال")
        self.replay(text, POLITICS, title="تمرین فوتبال", channel="other")
        self.replay(text, POLITICS, title="نظر وزیر درباره بازی و ورود زنان به ورزشگاه")
        self.replay(text, POLITICS, edit="نقد عملکرد مربی")
        self.replay(text, POLITICS, owner=True)
        self.assertFalse(cm.corroborated_removal("POLITICAL_INVECTIVE", text, SPORT, "LITERAL", False))

    def test_long_government_attack_and_past_performance_are_review_only(self):
        title = "نظر مشترک امیر نمونه و بهرام فرضی"
        lead = "گفتگو با امیر نمونه و بهرام فرضی، پیشکسوتان فوتبال ایران درباره تمرین تیم"
        politics = ("سال‌هاست از وعده‌های بی‌نتیجه خسته شدیم. گوه تو شرف این دولت، "
                    "با این همه ادعا هنوز یک روز هم نتونستین اوضاع کشور رو درست کنین. "
                    "بس نیست این همه وعده و حرف تکراری؟")
        performance = "امیر نمونه، اون موقع که تو تیم قبلی بازی می‌کردی به کل فصل ریدی"
        for text, code, flag in ((politics, POLITICS, "review_political_context"),
                                 (performance, PERSON, "review_performance_context")):
            for vote in (code, "IGNORE:CRITICISM_KEEP", "IGNORE:UNCERTAIN_KEEP"):
                data = self.replay(text, vote, title=title, description=lead)
                record = data["records"]["0"]
                self.assertEqual(record["review_flag"], flag)
                self.assertEqual(record["status"], "reviewed_no_reply")
                self.assertFalse(data["queue"])
                self.assertNotIn("video", record)

    def test_political_scope_with_and_without_owner_editorial_context(self):
        text = "گوه تو شرف همه سیاستمدارها"
        title = "نظر مشترک امیر نمونه و بهرام فرضی"
        lead = "گفتگو با امیر نمونه و بهرام فرضی، پیشکسوتان فوتبال ایران درباره تمرین تیم"
        self.replay(text, POLITICS, title=title, description=lead, remove=True)
        for desc, channel in (("", "owner"), (lead, "other"), ("#فوتبال #بازیکن", "owner"),
                              ("مصاحبه با مربی فوتبال تیم دیگری", "owner"),
                              (lead + " و نقش دولت در ورود هواداران", "owner"),
                              ("خبر روز\n" + lead, "owner")):
            data = self.replay(text, POLITICS, title=title, description=desc, channel=channel)
            self.assertEqual(data["records"]["0"]["review_flag"], "review_unconfirmed")
