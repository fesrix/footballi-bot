import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import comment_manager as cm
from test_comment_manager import YouTube


def decision(action="IGNORE", reply="", anchor="", tone="LITERAL"):
    return {"action": action, "reason": {"IGNORE":"NO_REPLY_NEEDED", "REPLY":"ENGAGE",
            "DELETE":"FAMILY_ABUSE"}[action], "reply": reply, "anchor": anchor,
            "fact_id": "", "tone": tone}


def payload(kwargs):
    body = kwargs["json"]
    return json.loads(body["contents"][0]["parts"][0]["text"] if "contents" in body
                      else body["messages"][1]["content"])


def response(text, gemini=False):
    body = ({"candidates":[{"content":{"parts":[{"text":text}]}}]} if gemini else
            {"choices":[{"message":{"content":text}}]})
    return SimpleNamespace(status_code=200, json=lambda: body)


class RecoveryTests(unittest.TestCase):
    def test_conflicting_duplicate_never_overwrites_and_other_items_survive(self):
        a, b = "opaque-a", "opaque-b"
        good, bad = json.dumps(decision()), json.dumps(decision("DELETE"))
        for raw in (f'{{"{a}":{good},"{a}":{bad},"{b}":{good}}}',
                    json.dumps([dict(decision(), index=a), dict(decision("DELETE"), index=a),
                                dict(decision(), index=b)])):
            self.assertEqual(cm._parse_ai_json(raw), {b: decision()})
        self.assertEqual(cm._parse_ai_json('{"a":{"action":"IGNORE","action":"DELETE"}}'), {})

    def test_production_shape_partial_and_next_half_hour_via_main(self):
        state = {}
        yt = YouTube(7)
        yt._http = SimpleNamespace(timeout=None)
        yt.top["0"]["snippet"]["textDisplay"] = "به نظرم گزارش گل سپاهان باید هیجان بیشتری داشت."
        calls = []
        def post(url, **kwargs):
            ids = [i["index"] for i in payload(kwargs)]
            calls.append(ids)
            if len(calls) == 1:
                return SimpleNamespace(status_code=503)
            if len(calls) == 2:
                vals = {i: decision() for i in ids[:4]}
                vals[ids[0]] = decision("REPLY", "منظورت اینه که گزارش گل سپاهان باید پرهیجان‌تر باشه.", "سپاهان")
                vals["0"] = decision("DELETE")
                return response(json.dumps(vals))
            if len(calls) == 3:
                raise cm.requests.ReadTimeout()
            return response(json.dumps({i: decision() for i in ids}), gemini=True)
        now = time.time()
        with patch.object(cm, "save_history"), patch.object(cm, "load_history", return_value=state), \
             patch.object(cm, "get_authenticated_service", return_value=yt), \
             patch.dict(cm.os.environ, {"GEMINI_API_KEY":"fixture","ARVAN_API_KEY":"fixture"}), \
             patch.object(cm.requests, "post", side_effect=post), patch.object(cm.time, "time", return_value=now):
            self.assertEqual(cm.main(), 0)
            data = state["comment_manager"]
            self.assertEqual(data["last_run"]["reviewed"], 4)
            self.assertEqual(data["last_run"]["ai_retries"], 3)
            self.assertEqual(yt.insert_calls, 1)
            self.assertEqual(calls[0], calls[1])
            self.assertEqual(calls[2], calls[1][4:])
            self.assertTrue(all(isinstance(i, str) and not i.isdigit() for i in calls[0]))
            self.assertEqual(len(set(calls[0])), 7)
            self.assertTrue(all(e["retry_at"] < now + 1788 for e in data["queue"].values()))
            with patch.object(cm.time, "time", return_value=now + 1788):
                self.assertEqual(cm.main(), 0)
            self.assertEqual(data["last_run"]["reviewed"], 3)
            self.assertEqual(data["queue"], {})
            self.assertEqual(yt.insert_calls, 1)
            self.assertFalse(set(calls[0]) & set(calls[3]))

    def test_specific_reporting_reply_is_preferred_at_boundary(self):
        text = "به نظرم سبک گزارش گل سپاهان باید هیجان بیشتری داشته باشه."
        reply = "منظورت اینه که گزارش گل سپاهان باید پرهیجان‌تر باشه."
        yt = YouTube(1)
        yt.top["0"]["snippet"]["textDisplay"] = text
        worker = cm.CommentReview({}, yt, time.monotonic()+210)
        worker.channel_id = "owner"
        with patch.object(cm, "save_history"), patch.object(cm, "ai_evaluate_comments",
                 return_value={"0":decision("REPLY", reply, "سپاهان")}):
            worker.scan(None, 1)
            worker.review_pending()
            worker.apply_decisions()
        self.assertEqual(yt.replies[0]["snippet"]["textDisplay"], reply)
        self.assertEqual(worker.records["0"]["reply_basis"], "reporting_feedback")

    def test_write_retry_not_shortened(self):
        worker = cm.CommentReview({}, YouTube(1), time.monotonic()+210)
        worker.queue.update({"ai":{}, "write": {"action":"REPLY", "sent_at":123}})
        with patch.object(cm.time, "time", return_value=10000):
            worker.retry("ai", "ai_missing_or_invalid", ai_deferred=True)
            worker.retry("write", "timeout")
        self.assertLess(worker.queue["ai"]["retry_at"], 11788)
        self.assertEqual(worker.queue["write"]["retry_at"], 11800)

    def test_tactical_sarcasm_and_unknown_facts_at_write_boundary(self):
        cases = (
            ("چرا وقتی دفاع بسته‌ست از وسط بازی می‌کنن؟",
             decision("REPLY", "وقتی دفاع بسته‌ست، باز کردن بازی از کناره‌ها می‌تونه کمک کنه.", "دفاع"), True),
            ("چه داوری بی‌نقصی! فقط سه تا پنالتی نگرفت 😂",
             decision("REPLY", "انگار بیشتر از همه سر صحنه‌های پنالتی حرف داری 😅", "پنالتی", "SARCASM"), True),
            ("گل رو کی زد؟", decision("REPLY", "گل رو مهاجم زد.", "گل"), False),
            ("گزارشگر پول گرفت تا طرفداری کنه.", decision("REPLY", "گزارشگر پول گرفت.", "گزارشگر"), False),
            ("به نظرم پنالتی جای بحث داشت.", decision("REPLY", "پنالتی بود و داور اشتباه کرد.", "پنالتی"), False),
            ("گزارش عالی بود", decision(), False),
            ("به نظرم گزارشگر باید بی‌طرف باشه.", decision(), False),
            ("به نظرم سبک گزارش گل سپاهان باید هیجان بیشتری داشته باشه.",
             decision("REPLY", "منظورت اینه که گزارش گل تراکتور باید هیجان بیشتری داشته باشه.", "گزارش"), False),
        )
        for text, proposed, should_write in cases:
            with self.subTest(text=text):
                yt = YouTube(1)
                yt.top["0"]["snippet"]["textDisplay"] = text
                worker = cm.CommentReview({}, yt, time.monotonic()+210)
                worker.channel_id = "owner"
                with patch.object(cm, "save_history"), patch.object(cm, "ai_evaluate_comments",
                          return_value={"0":proposed}):
                    worker.scan(None, 1)
                    worker.review_pending()
                    worker.apply_decisions()
                self.assertEqual(bool(yt.insert_calls), should_write)

    def test_bad_shapes_fail_closed_but_compatible_fences_and_wrappers_work(self):
        good = decision()
        self.assertEqual(cm._parse_ai_json(json.dumps({"decisions":[dict(good,index="a")]})), {"a":good})
        self.assertEqual(cm._parse_ai_json("␣" + json.dumps({"a":good})), {})
        self.assertEqual(cm._parse_ai_json(json.dumps({"a":dict(good,index="b"),"b":good,"c":good})), {"c":good})
        self.assertEqual(cm._parse_ai_json('{"a":' + json.dumps(good)), {})
        self.assertFalse(cm._provider_decision_valid(dict(decision("DELETE"),tone="UNCERTAIN")))
        self.assertFalse(cm._provider_decision_valid({"action":"DELETE","reason":"FAMILY_ABUSE","reply":""}))
        self.assertTrue(cm._provider_decision_valid(decision("DELETE")))
