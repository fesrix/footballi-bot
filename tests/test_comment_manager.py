import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from googleapiclient.errors import HttpError

import comment_manager as cm


def comment(cid, author="viewer", text="Test comment", published_at=None):
    return {"id": cid, "snippet": {"authorChannelId": {"value": author},
                                   "textDisplay": text,
                                   "publishedAt": published_at or datetime.now(timezone.utc).isoformat()}}


class YouTube:
    def __init__(self, count):
        self.top = {str(i): comment(str(i)) for i in range(count)}
        self.replies = []
        self.insert_calls = 0
        self.lose_response = False
        self.missing_raises = False
        self.lookup_calls = []

    def commentThreads(self):
        def list_threads(pageToken=None, maxResults=100, **kwargs):
            offset = int(pageToken or 0)
            ids = list(self.top)[offset:offset + maxResults]
            items = [{"snippet": {"videoId": "video", "topLevelComment": self.top[cid],
                                  "totalReplyCount": len(self.replies) if cid == "0" else 0}}
                     for cid in ids]
            return SimpleNamespace(execute=lambda: {
                "items": items,
                "nextPageToken": str(offset + maxResults) if offset + maxResults < len(self.top) else None,
            })
        return SimpleNamespace(list=list_threads)

    def comments(self):
        def list_comments(id=None, parentId=None, **kwargs):
            def execute():
                if parentId is not None:
                    return {"items": self.replies}
                by_id = {**self.top, **{r["id"]: r for r in self.replies}}
                ids = id.split(",")
                self.lookup_calls.append(ids)
                if self.missing_raises and any(cid not in by_id for cid in ids):
                    raise HttpError(
                        SimpleNamespace(status=404, reason="Not found"),
                        b'{"error":{"errors":[{"reason":"commentNotFound"}]}}',
                    )
                return {"items": [by_id[cid] for cid in ids if cid in by_id]}
            return SimpleNamespace(execute=execute)

        def insert(**kwargs):
            def execute():
                self.insert_calls += 1
                self.replies.append(comment("from-channel", "owner",
                                            kwargs["body"]["snippet"]["textOriginal"]))
                if self.lose_response:
                    raise TimeoutError("Response dropped after commit")
                return {"id": "from-channel"}
            return SimpleNamespace(execute=execute)

        return SimpleNamespace(list=list_comments, insert=insert)

    def videos(self):
        return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": []}))

    def channels(self):
        return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [{"id": "owner"}]}))


class CommentReviewTests(unittest.TestCase):
    def setUp(self):
        self.state = {"processed_comments": ["0"], "ignored_comments": ["0"],
                      "pending_queue": [{"title": "video"}]}
        self.addCleanup(patch.stopall)
        patch.object(cm, "save_history").start()

    def review(self, youtube):
        worker = cm.CommentReview(self.state, youtube, time.monotonic() + 210)
        worker.channel_id = "owner"
        return worker

    def test_archive_continues_until_older_than_first_thousand(self):
        youtube = YouTube(1101)
        seen = set()
        for _ in range(4):
            worker = self.review(youtube)
            worker.scan("archive_token", 3)
            seen.update(worker.queue)
            for cid in list(worker.queue):
                worker.terminal(cid, "reviewed_no_reply", "NO_REPLY_NEEDED")
        self.assertEqual(len(seen), 1101)
        self.assertIsNone(worker.data["archive_token"])
        self.assertEqual(self.state["pending_queue"], [{"title": "video"}])
        self.assertEqual(self.state["processed_comments"], ["0"])

    def test_queue_limit_preserves_page_for_resume(self):
        youtube = YouTube(600)
        worker = self.review(youtube)
        worker.scan("archive_token", 10)
        self.assertEqual(len(worker.queue), 500)
        self.assertEqual(worker.data["archive_token"], "500")
        for cid in list(worker.queue)[:100]:
            worker.terminal(cid, "reviewed_no_reply", "NO_REPLY_NEEDED")
        worker.scan("archive_token", 1)
        self.assertIn("599", worker.queue)
        self.assertIsNone(worker.data["archive_token"])

    def test_hidden_replies_and_edited_comments(self):
        youtube = YouTube(1)
        youtube.replies = [comment("owner-comment", "owner"), comment("viewer-reply")]
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.scan_replies()
        self.assertIn("viewer-reply", worker.queue)
        self.assertNotIn("owner-comment", worker.queue)
        worker.terminal("0", "reviewed_no_reply", "NO_REPLY_NEEDED")
        youtube.top["0"]["snippet"]["textDisplay"] = "Edited"
        worker.scan(None, 1)
        self.assertEqual(worker.queue["0"]["status"], "pending")

    def test_lost_reply_response_is_reconciled_after_restart(self):
        youtube = YouTube(1)
        youtube.lose_response = True
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.queue["0"].update(action="REPLY", reason="ENGAGE", reply="درست می‌گی",
                                 reply_quality_version=cm.GROUNDED_REPLY_VERSION, reply_checked_at=time.time())
        worker.apply_decisions()
        self.assertEqual(worker.queue["0"]["status"], "retry")
        self.assertEqual(worker.quota["write"], 50)
        worker = self.review(youtube)
        worker.queue["0"]["retry_at"] = 0
        worker.apply_decisions()
        self.assertEqual(youtube.insert_calls, 1)
        self.assertEqual(worker.records["0"]["status"], "replied")
        self.assertEqual(worker.records["0"]["reply_id"], "from-channel")

    def test_missing_comment_cannot_block_the_batch(self):
        youtube = YouTube(4)
        youtube.missing_raises = True
        worker = self.review(youtube)
        worker.scan(None, 1)
        del youtube.top["1"]
        youtube.top["2"]["snippet"]["textDisplay"] = "پنالتی واقعاً بحث داشت"
        with patch.object(cm, "ai_evaluate_comments", return_value={
            "0": {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""},
            "1": {"action": "REPLY", "reason": "ENGAGE", "reply": "سر پنالتی می‌شه دو برداشت داشت.",
                  "anchor": "پنالتی", "tone": "LITERAL"},
            "2": {"action": "IGNORE", "reason": "BANTER_KEEP", "reply": ""},
        }) as evaluator:
            worker.review_pending()
        self.assertEqual(youtube.lookup_calls, [["0", "1", "2", "3"], ["0", "1"], ["0"], ["1"], ["2", "3"]])
        self.assertEqual([item["comment_id"] for item in evaluator.call_args.args[0]], ["0", "2", "3"])
        self.assertEqual(worker.records["1"]["reason"], "no_longer_available")
        self.assertEqual(worker.queue["2"]["action"], "REPLY")
        self.assertEqual(worker.stats["reviewed"], 3)

    def test_provider_fallback_only_receives_unresolved_indices(self):
        valid = {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""}
        reply = {"action": "REPLY", "reason": "ENGAGE", "reply": "درست می‌گی",
                 "anchor": "", "fact_id": "", "tone": "LITERAL"}
        batch = [{"video_title": "Footballi", "author": "Viewer", "text": "Test"}] * 4
        seen = []
        def fake_post(url, **kwargs):
            from test_comment_recovery import payload, response
            ids = [item["index"] for item in payload(kwargs)]
            seen.append(ids)
            if len(seen) == 1:
                return response(json.dumps({ids[0]: valid, ids[1]: {"action":"REPLY","reason":"ENGAGE","reply":None},
                                            "9": valid}), gemini=True)
            if len(seen) == 2:
                return response(json.dumps({seen[0][0]: reply, seen[0][2]: reply, "0":reply}))
            return response(json.dumps({seen[0][1]:valid}))
        with patch.dict(cm.os.environ, {"GEMINI_API_KEY": "test", "ARVAN_API_KEY": "test"}):
            with patch.object(cm.requests, "post", side_effect=fake_post):
                actual = cm.ai_evaluate_comments(batch, time.monotonic() + 210)
        self.assertEqual(actual, {"0": valid, "1": valid, "2": reply})
        self.assertEqual(seen[1:], [seen[0][1:], [seen[0][1], seen[0][3]]])

    def test_gemini_35_valid_response_does_not_call_fallback(self):
        batch = [{"video_title": "Footballi", "text": "Great report"}]
        decision = {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""}
        from test_comment_recovery import payload, response
        def fake_post(url, **kwargs):
            return response(json.dumps({payload(kwargs)[0]["index"]: decision}), gemini=True)
        with patch.dict(cm.os.environ, {"GEMINI_API_KEY": "fake-gemini", "ARVAN_API_KEY": "fake-arvan"}):
            with patch.object(cm.requests, "post", side_effect=fake_post) as post:
                self.assertEqual(cm.ai_evaluate_comments(batch, time.monotonic() + 210), {"0": decision})
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0],
                         "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_unavailable_providers_use_arvan_economy_models_at_the_configured_url(self):
        batch = [{"video_title": "Footballi", "author": "Viewer", "text": "Test"}]
        valid = {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""}
        from test_comment_recovery import payload, response
        calls = []
        def fake_post(url, **kwargs):
            calls.append(url)
            if len(calls) <= 2:
                return SimpleNamespace(status_code=404 if len(calls) == 1 else 429)
            return response(json.dumps({payload(kwargs)[0]["index"]: valid}))
        unavailable = set()
        with patch.dict(cm.os.environ, {
            "GEMINI_API_KEY": "fake-gemini", "ARVAN_API_KEY": "fake-arvan", "ARVAN_BASE_URL": "https://arvan.example/v1/",
        }):
            with patch.object(cm.requests, "post", side_effect=fake_post) as post:
                for _ in range(2):
                    self.assertEqual(
                        cm.ai_evaluate_comments(batch, time.monotonic() + 210, unavailable), {"0": valid},
                    )
        direct, *fallbacks = post.call_args_list
        self.assertEqual(direct.kwargs["headers"], {"x-goog-api-key": "fake-gemini"})
        self.assertNotIn("fake-gemini", direct.args[0])
        self.assertEqual([call.args[0] for call in fallbacks], ["https://arvan.example/v1/chat/completions"] * 3)
        self.assertEqual([call.kwargs["json"]["model"] for call in fallbacks],
                         ["GPT-4o-mini", "GPT-4.1-Nano", "GPT-4.1-Nano"])
        self.assertTrue(all(call.kwargs["headers"]["Authorization"] == "Bearer fake-arvan" for call in fallbacks))

    def test_rollout_rechecks_recent_skips_once_without_retroactive_deletion(self):
        youtube = YouTube(5)
        youtube.top["2"]["snippet"]["textDisplay"] = "پنالتی واقعاً بحث داشت"
        worker = self.review(youtube)
        started = int(time.time())
        cutoff = started - cm.RECHECK_WINDOW_SECONDS
        for cid, date in zip(youtube.top, (cutoff - 1, cutoff, cutoff + 1, started - 1, started - 1)):
            youtube.top[cid]["snippet"]["publishedAt"] = datetime.fromtimestamp(date, timezone.utc).isoformat()
        worker.scan(None, 1)
        for cid in ("0", "1", "2", "3"):
            worker.terminal(cid, "replied" if cid == "3" else "reviewed_no_reply", "ENGAGE")
        worker.queue.pop("4")
        worker.data["archive_token"] = "100"
        with patch.object(cm.time, "time", return_value=started):
            worker.start_reply_recheck()
        self.assertNotIn("archive_token", worker.data)
        worker.scan("archive_token", 1)
        self.assertEqual(list(worker.queue), ["1", "2", "4"])
        self.assertTrue(worker.queue["1"]["reply_only"])
        self.assertFalse(worker.queue["4"].get("reply_only"))

        with patch.object(cm, "ai_evaluate_comments", return_value={
            "0": {"action": "DELETE", "reason": "SPAM_SCAM", "reply": ""},
            "1": {"action": "REPLY", "reason": "ENGAGE", "reply": "سر پنالتی می‌شه دو برداشت داشت.", "anchor": "پنالتی", "tone": "LITERAL"},
            "2": {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""},
        }):
            worker.review_pending()
        self.assertEqual(worker.stats["rechecked"], 2)
        self.assertEqual(worker.records["1"]["reason"], "ENGAGE")
        worker.apply_decisions()
        self.assertEqual(youtube.insert_calls, 1)
        self.assertEqual(worker.records["2"]["policy_version"], cm.REPLY_POLICY_VERSION)
        worker = self.review(youtube)
        worker.data["archive_token"] = "10"
        worker.start_reply_recheck()
        self.assertEqual(worker.data["reply_recheck_started_at"], started)
        self.assertEqual(worker.data["archive_token"], "10")
        worker.scan(None, 1)
        self.assertFalse(worker.queue)

    def test_ready_reply_runs_before_discovery(self):
        youtube = YouTube(1)
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.queue["0"].update(action="REPLY", reason="ENGAGE", reply="درست می‌گی",
                                 reply_quality_version=cm.GROUNDED_REPLY_VERSION, reply_checked_at=time.time())
        with patch.object(worker, "scan", side_effect=lambda *_: self.assertEqual(youtube.insert_calls, 1)):
            worker.run()
        self.assertEqual(worker.records["0"]["status"], "replied")

    def test_audit_counts_youtube_coverage_without_writing_state_or_comments(self):
        youtube = YouTube(2)
        youtube.replies = [comment("from-channel", "owner"), comment("viewer-reply")]
        worker = self.review(youtube)
        worker.records["0"] = {"reply_id": "from-channel", "video": "video"}
        fifteen_days_ago = datetime.fromtimestamp(time.time() - 15 * 24 * 60 * 60, timezone.utc)
        self.state["analytics"] = {"videos": {"video": {"published_at": fifteen_days_ago.isoformat()}}}
        before = json.dumps(self.state, sort_keys=True)
        with patch("builtins.print") as log:
            cm.audit_comments(self.state, youtube)
        result = json.loads(log.call_args_list[1].args[1])
        self.assertEqual(result, {"age": "older", "videos": 1, "viewer_comments": 3,
                                  "known_to_bot": 1, "confirmed_replies": 1, "incomplete": 0})
        self.assertEqual(json.dumps(self.state, sort_keys=True), before)
        self.assertEqual(youtube.insert_calls, 0)

    def test_ai_outage_finishes_without_failing_and_preserves_comments(self):
        for count in (1, 24):
            with self.subTest(count=count):
                state = {}
                youtube = YouTube(count)
                youtube._http = SimpleNamespace(timeout=None)
                with patch.object(cm, "load_history", return_value=state), \
                     patch.object(cm, "get_authenticated_service", return_value=youtube), \
                     patch.object(cm, "ai_evaluate_comments", return_value={}) as ai:
                    self.assertEqual(cm.main(), 0)
                data = state["comment_manager"]
                retried = min(count, 2 * cm.BATCH_SIZE)
                self.assertEqual(data["last_run"]["ai_retries"], retried)
                self.assertEqual(data["last_run"]["errors"], 0)
                self.assertIn("ai_unavailable", data["last_run"]["deferred"])
                self.assertEqual(len(data["queue"]), count)
                self.assertEqual(sum(v.get("status") == "retry" for v in data["queue"].values()), retried)
                self.assertEqual(ai.call_count, min(2, count))
                self.assertEqual(youtube.insert_calls, 0)
                self.assertEqual(data["records"], {})

    def test_congested_queue_does_not_restart_failed_model_pass(self):
        youtube = YouTube(30)
        worker = self.review(youtube)
        worker.scan(None, 1)
        with patch.object(cm, "QUEUE_LIMIT", 24), patch.object(cm, "COMMENT_PAGE_SIZE", 8), \
             patch.object(cm, "ai_evaluate_comments", return_value={}) as ai:
            worker.run()
        self.assertEqual(ai.call_count, 2)
        self.assertEqual(len(worker.queue), 30)

    def test_unexpected_api_failure_still_fails_the_job(self):
        with patch.object(cm, "load_history", return_value={}), \
             patch.object(cm, "get_authenticated_service", side_effect=RuntimeError("broken client")):
            self.assertEqual(cm.main(), 1)

    def test_partial_ai_reply_is_preserved_even_at_write_cap(self):
        youtube = YouTube(2)
        worker = self.review(youtube)
        worker.scan(None, 1)
        youtube.top["0"]["snippet"]["textDisplay"] = "پنالتی واقعاً بحث داشت"
        worker.reply_attempts = cm.MAX_REPLIES_PER_RUN
        with patch.object(cm, "ai_evaluate_comments",
                          return_value={"0": {"action": "REPLY", "reason": "ENGAGE", "reply": "سر پنالتی می‌شه دو برداشت داشت.",
                                              "anchor": "پنالتی", "tone": "LITERAL"}}):
            worker.review_pending()
        worker.apply_decisions()
        self.assertEqual(worker.queue["0"]["action"], "REPLY")
        self.assertEqual(worker.queue["1"]["status"], "retry")
        self.assertEqual(youtube.insert_calls, 0)

    def test_result_reply_uses_exact_score_through_youtube_write_path(self):
        youtube = YouTube(1)
        now = datetime.now(timezone.utc)
        youtube.top["0"]["snippet"]["textDisplay"] = "نتیجه بازی امروز پرسپولیس چند شد؟"
        worker = self.review(youtube)
        worker.scan(None, 1)
        evidence = {"id": "match-17", "kind": "result", "home": "پرسپولیس", "away": "سپاهان",
                    "score": (3, 1), "penalties": None, "at": now,
                    "source": "https://footballi.net/match/17"}
        with patch.object(cm.context, "fetch_facts", return_value=[evidence]) as fetch, \
             patch.object(cm, "ai_evaluate_comments", return_value={
                 "0": {"action": "REPLY", "reason": "ENGAGE", "reply": "", "fact_id": "match-17",
                       "tone": "LITERAL"},
             }) as evaluator:
            worker.review_pending()
        fetch.assert_called_once()
        self.assertEqual(evaluator.call_args.args[0][0]["evidence"][0]["id"], "match-17")
        worker.apply_decisions()
        self.assertEqual(youtube.insert_calls, 1)
        self.assertEqual(youtube.replies[-1]["snippet"]["textDisplay"],
                         "بازی با این نتیجه تموم شد: پرسپولیس ۳، سپاهان ۱.")
        self.assertEqual(worker.records["0"]["reply_basis"], "result")

    def test_reporting_feedback_gets_a_grounded_local_draft_through_the_write_path(self):
        cases = (
            ("به نظرم گزارشگر باید بی‌طرف باشه، حتی وقتی طرفدار یه تیمه. به نظرم از باخت ناراحت شد.",
             "ممنون از نظرت", "طرف"),
            ("چرا از این سبک گزارش انتقاد می‌کنین؟ گزارش پرانرژی برای من تماشای بازی رو جذاب‌تر می‌کنه.",
             "فوتبالی از این سبک انتقاد می‌کنه چون مدیر کانال ازش خوشش نمیاد.", "سبک"),
        )
        for text, draft, subject in cases:
            with self.subTest(subject=subject):
                self.state = {}
                youtube = YouTube(1)
                youtube.top["0"]["snippet"]["textDisplay"] = text
                worker = self.review(youtube)
                worker.scan(None, 1)
                with patch.object(cm.context, "fetch_facts") as fetch, \
                     patch.object(cm, "ai_evaluate_comments", return_value={
                         "0": {"action": "REPLY", "reason": "ENGAGE", "reply": draft,
                               "anchor": subject, "tone": "LITERAL"},
                     }) as evaluate:
                    worker.review_pending()
                    worker.apply_decisions()
                evaluate.assert_called_once()
                fetch.assert_not_called()
                self.assertEqual(youtube.insert_calls, 1)
                written = youtube.replies[0]["snippet"]["textDisplay"]
                self.assertIn(subject, cm.context.tokens(written))
                self.assertNotIn("ناراحت", written)
                self.assertNotIn("مدیر کانال", written)
                self.assertEqual(worker.records["0"]["reply_basis"], "reporting_feedback")

    def test_reporting_refinement_keeps_other_decisions_and_fact_questions_unanswered(self):
        cases = (
            ("گزارشگر باید بی‌طرف باشه حتی اگه هوادار یه تیمه.", "IGNORE", "NO_REPLY_NEEDED"),
            ("گزارشگر عالی بود، دمت گرم.", "REPLY", "insufficient_reply_quality"),
            ("گزارشگر پول گرفت تا طرفداری کنه.", "REPLY", "insufficient_reply_quality"),
            ("چرا سبک گزارش این دلقک این طوریه؟", "REPLY", "insufficient_reply_quality"),
            ("چه سبک عالی‌ای، ولی گزارشگر بازی رو خراب کرد 😂", "REPLY", "insufficient_reply_quality"),
            ("گزارشگر بازی کی بود؟", "REPLY", "no_matching_evidence"),
        )
        youtube = YouTube(len(cases))
        for index, (text, _, _) in enumerate(cases):
            youtube.top[str(index)]["snippet"]["textDisplay"] = text
        worker = self.review(youtube)
        worker.scan(None, 1)
        decisions = {str(index): {
            "action": action, "reason": "ENGAGE" if action == "REPLY" else "NO_REPLY_NEEDED",
            "reply": "ممنون از نظرت" if action == "REPLY" else "", "anchor": "گزارشگر", "tone": "LITERAL",
        } for index, (_, action, _) in enumerate(cases)}
        with patch.object(cm.context, "fetch_facts") as fetch, \
             patch.object(cm, "ai_evaluate_comments", return_value=decisions):
            worker.review_pending()
        fetch.assert_not_called()
        worker.apply_decisions()
        self.assertEqual(youtube.insert_calls, 0)
        for index, (_, _, reason) in enumerate(cases):
            self.assertEqual(worker.records[str(index)]["reason"], reason)

    def test_reporting_redraft_is_bounded_deduplicated_and_stays_at_reply_cap(self):
        youtube = YouTube(3)
        for item in youtube.top.values():
            item["snippet"]["textDisplay"] = "گزارشگر باید بی‌طرف باشه و از هوادارای هر دو تیم یاد کنه."
        worker = self.review(youtube)
        worker.scan(None, 1)
        decision = {"action": "REPLY", "reason": "ENGAGE", "reply": "",
                    "anchor": "", "tone": "LITERAL"}
        with patch.object(cm, "ai_evaluate_comments", return_value=dict.fromkeys(youtube.top, decision)) as evaluate:
            worker.review_pending()
        evaluate.assert_called_once()
        self.assertNotEqual(worker.queue["0"]["reply"], worker.queue["1"]["reply"])
        self.assertEqual(worker.records["2"]["reason"], "insufficient_reply_quality")
        worker.reply_attempts = cm.MAX_REPLIES_PER_RUN
        worker.apply_decisions()
        self.assertIn("reply_limit", worker.deferred)
        self.assertEqual(youtube.insert_calls, 0)

    def test_legacy_unsent_reply_is_rechecked_not_posted(self):
        youtube = YouTube(1)
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.queue["0"].update(action="REPLY", reason="ENGAGE", reply="متن قدیمی")
        worker.apply_decisions()
        self.assertNotIn("action", worker.queue["0"])
        self.assertEqual(youtube.insert_calls, 0)

    def test_nested_reply_is_kept_without_misaddressing_top_level(self):
        youtube = YouTube(1)
        youtube.replies = [comment("viewer-reply", text="کامنتا رو هوش مصنوعی جواب میده؟")]
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.scan_replies()
        with patch.object(cm, "ai_evaluate_comments", return_value={
            "0": {"action": "IGNORE", "reason": "NO_REPLY_NEEDED", "reply": ""},
            "1": {"action": "REPLY", "reason": "ENGAGE", "reply": "", "tone": "LITERAL"},
        }):
            worker.review_pending()
        worker.apply_decisions()
        self.assertEqual(worker.records["viewer-reply"]["reason"], "thread_reply_not_addressable")
        self.assertEqual(youtube.insert_calls, 0)

    def test_reply_reserve_does_not_get_blocked_by_earlier_moderation_item(self):
        youtube = YouTube(2)
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.quota.update(write=cm.MODERATION_BUDGET, moderation_write=cm.MODERATION_BUDGET)
        worker.queue["0"].update(action="DELETE", reason="SPAM_SCAM", reply="")
        worker.queue["1"].update(action="REPLY", reason="ENGAGE", reply="سر پنالتی جای بحث هست.",
                                 reply_quality_version=cm.GROUNDED_REPLY_VERSION, reply_checked_at=time.time())
        worker.apply_decisions()
        self.assertIn("0", worker.queue)
        self.assertIn("daily_moderation_budget", worker.deferred)
        self.assertEqual(youtube.insert_calls, 1)
        self.assertEqual(worker.quota["write"], cm.MODERATION_BUDGET + cm.COMMENT_WRITE_COST)
        self.assertEqual(worker.quota["moderation_write"], cm.MODERATION_BUDGET)

    def test_moderation_uses_both_counters_and_cannot_take_reserved_slots(self):
        worker = self.review(YouTube(0))
        action = SimpleNamespace(execute=lambda: {"ok": True})
        worker.quota.update(write=2000, moderation_write=1950)
        self.assertEqual(worker.api(action, cost=50, kind="write", moderation=True), {"ok": True})
        self.assertEqual(worker.quota["moderation_write"], 2000)
        self.assertEqual(worker.quota["write"], 2050)
        with self.assertRaisesRegex(cm.ReviewDeferred, "daily_moderation_budget"):
            worker.api(action, cost=50, kind="write", moderation=True)
        self.assertEqual(worker.quota["write"], 2050)

    def test_no_model_drafting_when_daily_write_cap_is_exhausted(self):
        youtube = YouTube(1)
        worker = self.review(youtube)
        worker.scan(None, 1)
        worker.quota["write"] = cm.WRITE_BUDGET
        with patch.object(cm, "ai_evaluate_comments") as evaluate:
            worker.review_pending()
        evaluate.assert_not_called()
        self.assertIn("0", worker.queue)
        self.assertEqual(youtube.lookup_calls, [])
        self.assertIn("daily_write_budget", worker.deferred)

    def test_legacy_midday_budget_preserves_writes_and_resets_next_day(self):
        self.state["comment_manager"] = {"quota": {"date": "day-one", "read": 100, "write": 2000}}
        with patch.object(cm, "get_quota_reset_key", return_value="day-one"):
            worker = self.review(YouTube(0))
        self.assertEqual(worker.quota["write"], 2000)
        self.assertEqual(worker.quota["moderation_write"], 2000)
        with patch.object(cm, "get_quota_reset_key", return_value="day-two"):
            worker = self.review(YouTube(0))
        self.assertEqual(worker.quota, {"date": "day-two", "read": 0, "write": 0, "moderation_write": 0})

    def test_quota_and_deadline_prevent_extra_calls(self):
        worker = self.review(YouTube(1))
        worker.quota["read"] = cm.READ_BUDGET
        request = SimpleNamespace(execute=lambda: self.fail("Quota exhausted"))
        with self.assertRaises(cm.ReviewDeferred):
            worker.api(request)
        worker.deadline = time.monotonic()
        with self.assertRaises(cm.ReviewDeferred):
            worker.api(request, cost=50, kind="write")

    def test_invalid_model_output_cannot_mark_a_comment_complete(self):
        self.assertIsNone(cm.validated_decision({"action": "REPLY", "reason": "ENGAGE", "reply": None}))
        self.assertIsNone(cm.validated_decision({"action": "IGNORE", "reason": "SPAM_SCAM", "reply": ""}))
        self.assertEqual(cm._parse_ai_json('{"decisions":[{"action":"DELETE"}]}'), {})
