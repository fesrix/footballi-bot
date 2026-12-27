import contextlib
import hashlib
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
from telegram_fixtures import owner_card
import large_media


PAYLOAD = bytes(range(256)) * 4096
VIDEO_URL = "https://vod.cdnboks.com/approved.mp4?signature=private-test-value"
SOURCE = "https://footballi.net/video/1079847"
ETAG = '"strong-v1"'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
        probe = end == 0
        record = (start, end, self.headers.get("If-Range"), self.headers["Accept-Encoding"])
        self.server.seen.append(record)
        if not probe:
            self.server.transfers += 1
        number = self.server.transfers
        mode = self.server.mode
        if mode == "stall" and not probe:
            time.sleep(0.28)
        ignored = not probe and number > 1 and mode == "ignored"
        self.send_response(200 if ignored else 206)
        first = start + int(not probe and number > 1 and mode == "invalid_range")
        validator = '"changed-v2"' if not probe and number > 1 and mode == "changed" else ETAG
        if not ignored:
            self.send_header("Content-Range", f"bytes {first}-{end}/{len(PAYLOAD)}")
        self.send_header("ETag", 'W/' + ETAG if mode == "weak" else validator)
        self.send_header("Content-Encoding", "gzip" if mode == "encoded" else "identity")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            body = PAYLOAD[start:end + 1]
            if not probe and number == 1 and mode in {"resume", "ignored", "invalid_range", "changed"}:
                self.wfile.write(body[:300 * 1024])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
            else:
                self.wfile.write(body)
        except OSError:
            pass


@contextlib.contextmanager
def origin(mode):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.mode, server.seen, server.transfers = mode, [], 0
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}/fixture"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@patch.multiple(large_media, MIN_BYTES=1, SPAN_BYTES=768 * 1024, DISK_RESERVE=0)
class LargeMediaTests(unittest.TestCase):
    def test_persian_source_permalink_is_safe_in_range_headers(self):
        referer = "https://footballi.net/video/1080283/گفتگو"
        value = large_media.range_headers(referer, 0, 0)["Referer"]
        self.assertIn("%DA%AF", value)
        value.encode("ascii")

    def download(self, mode, seconds=5):
        with origin(mode) as (server, url), tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "video.mp4"
            identity = large_media.probe(url, SOURCE)
            outcome = large_media.download(url, SOURCE, target, identity, max_seconds=seconds)
            result = target.read_bytes() if target.exists() else None
            self.assertFalse(target.with_suffix(".part").exists())
            return outcome, result, server.seen

    def test_interrupted_range_resumes_at_written_offset_and_matches_bytes(self):
        outcome, content, seen = self.download("resume")
        self.assertEqual(outcome, "complete")
        self.assertEqual(hashlib.sha256(content).digest(), hashlib.sha256(PAYLOAD).digest())
        self.assertEqual(seen[:3], [(0, 0, None, "identity"), (0, 768 * 1024 - 1, ETAG, "identity"),
                                   (256 * 1024, len(PAYLOAD) - 1, ETAG, "identity")])

    def test_invalid_range_changed_validator_and_ignored_range_abort_after_partial(self):
        for mode in ("invalid_range", "changed", "ignored"):
            with self.subTest(mode=mode):
                outcome, content, seen = self.download(mode)
                self.assertEqual(outcome, "range_or_validator_changed")
                self.assertIsNone(content)
                self.assertEqual(len(seen), 3)
                self.assertGreater(seen[-1][0], 0)

    def test_probe_refuses_weak_validator_and_encoded_representation(self):
        for mode in ("weak", "encoded"):
            with origin(mode) as (_, url):
                self.assertIsNone(large_media.probe(url, SOURCE))

    def test_size_disk_request_and_wall_time_limits(self):
        with origin("normal") as (server, url), tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "video.mp4"
            identity = large_media.probe(url, SOURCE)
            with patch.object(large_media, "MAX_BYTES", len(PAYLOAD) - 1):
                self.assertEqual(large_media.download(url, SOURCE, target, identity), "size_limit")
            with patch.object(large_media.shutil, "disk_usage", return_value=Mock(free=len(PAYLOAD) - 1)):
                self.assertEqual(large_media.download(url, SOURCE, target, identity), "disk_limit")
            self.assertEqual(server.transfers, 0)
            with patch.object(large_media, "MAX_REQUESTS", 1):
                self.assertEqual(large_media.download(url, SOURCE, target, identity), "request_limit")
            self.assertFalse(target.exists())
        started = time.monotonic()
        outcome, content, _ = self.download("stall", seconds=0.08)
        self.assertEqual(outcome, "time_limit")
        self.assertIsNone(content)
        self.assertLess(time.monotonic() - started, 0.8)


def state_with_approval(digest):
    item = {"url": SOURCE, "mp4_url": VIDEO_URL, "title": "گفتگو با سرمربی تیم",
            "description": "مصاحبه فوتبالی", "source": "footballi_web", "category": "VIDEO",
            "is_short": False, "learning_factor": 1, "download_failures": 2}
    card = owner_card(item, digest)
    state = {"pending_queue": [item], "telegram_review": {"items": {"footballi:1079847": card}},
             "uploaded_urls": [], "uploaded_titles": [], "seen_raw_titles": [], "seen_mp4s": [],
             "rejected_urls": [], "daily_uploads": {}, "learning": {"revision": "test"},
             "last_run": {"uploads": {}, "learning": {}, "media_retries": {}, "rejected_by_reason": {}}}
    return item, card, state


@patch.dict(os.environ, {"FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
                         "FOOTBALLI_TELEGRAM_CHECKPOINT": "false", "FOOTBALLI_LARGE_MEDIA_STAGE": "true",
                         "FOOTBALLI_PACKAGING_PILOT": "false", "FOOTBALLI_TITLE_PILOT": "false",
                         "FOOTBALLI_DESCRIPTION_PILOT": "false"})
@patch.multiple(large_media, MIN_BYTES=1, SPAN_BYTES=768 * 1024, DISK_RESERVE=0)
class LargeMediaQueueTests(unittest.TestCase):
    def test_approved_origin_batch_continues_after_one_failed_file(self):
        item, card, state = state_with_approval(hashlib.sha256(PAYLOAD).hexdigest())
        items = [item]
        for n in range(1,4):
            row = dict(item, url=f"https://footballi.net/video/{1079847+n}",
                       mp4_url=f"https://vod.cdnboks.com/source{n}.mp4", title=f"مصاحبه مربی {n}")
            items.append(row)
            state["telegram_review"]["items"][uploader.telegram.source_id(row)] = owner_card(row, hashlib.sha256(PAYLOAD).hexdigest())
        state["pending_queue"] = items
        def publish(state, item, identity, *args, **kwargs):
            state["telegram_review"]["items"][identity[0]]["status"] = "published"
        with patch.object(uploader, "load_state", return_value=state), patch.object(uploader,"save_state"), \
             patch.object(large_media,"probe",return_value=large_media.Representation(len(PAYLOAD), ETAG)) as probe, \
             patch.object(uploader,"transfer_media",side_effect=["time_limit","complete","complete"]) as transfer, \
             patch.object(uploader,"publish_large_file",side_effect=publish) as published:
            uploader.process_large_media()
        self.assertEqual((probe.call_count, transfer.call_count, published.call_count),(3,3,2))
        self.assertEqual(card["status"],"approved")
        self.assertGreater(item["next_media_attempt"],time.time())
        self.assertEqual([state["telegram_review"]["items"][uploader.telegram.source_id(row)]["status"] for row in items],
                         ["approved","published","published","approved"])

    def test_late_telegram_confirmation_moves_file_into_approved_queue(self):
        item, card, state = state_with_approval(hashlib.sha256(PAYLOAD).hexdigest())
        card.update(status="waiting", message_id=123)
        card.pop("approval")
        state["pending_queue"] = []
        state["originals_waiting"] = [item]
        state["telegram_review"].update(offset=0, updated_at=time.time())
        reviewer = uploader.telegram.TelegramReview("fixture",91)
        update = {"update_id":1,"message":{"message_id":999,"from":{"id":91},"chat":{"id":91,"type":"private"},
                                                   "text":"تأیید " + card["button_id"][:12].upper()}}
        with patch.object(reviewer,"call",return_value=[update]), patch.object(reviewer,"flush_receipts"), patch.object(uploader,"save_state"):
            ready = uploader.poll_late_review_decisions(state, reviewer, time.monotonic()+300)
        self.assertEqual(ready,{"footballi:1079847"})
        self.assertEqual(card["status"],"approved")
        self.assertEqual(len(state["pending_queue"]),1)
        self.assertEqual(card["approval"]["sha256"],hashlib.sha256(PAYLOAD).hexdigest())

    def test_late_ordinary_approvals_without_learning_factor_save_receipt_and_continue(self):
        # Reproduce the actual late-review path: waiting rows have never gone
        # through ranking, and both are approved during the same worker run.
        _, _, state = state_with_approval("0" * 64)
        state["pending_queue"] = []
        state["originals_waiting"] = []
        state["telegram_review"] = {"items": {}}
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        bodies, cards = {}, {}
        for n in range(2):
            item = dict(url=f"https://footballi.net/video/{1079847+n}",
                        mp4_url=f"https://vod.cdnboks.com/late{n}.mp4", source="footballi_web",
                        title=f"گفتگو با مربی درباره مسابقه {n}", description="مصاحبه فوتبالی",
                        exact_mp4=True, category="VIDEO", is_short=False,
                        source_published_at=time.time()-60)
            body = PAYLOAD+bytes([n])
            key = uploader.telegram.source_id(item)
            card = owner_card(item, hashlib.sha256(body).hexdigest(), approved=False)
            state["originals_waiting"].append(item)
            cards[key] = card
            bodies[key] = body
        state["telegram_review"]["items"] = cards
        def poll(state, persist, **kwargs):
            for card in cards.values():
                reviewer.record_decision(card, "a")
            persist()
        def download(item, path, *args, **kwargs):
            Path(path).write_bytes(bodies[uploader.telegram.source_id(item)])
            return item["mp4_url"]
        snapshots = []
        def persist(state):
            snapshots.append(json.loads(json.dumps(state, allow_nan=False)))
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.side_effect = [(None, {"id": "mock-late-1"}),
                                                       (None, {"id": "mock-late-2"})]
        with patch.dict(os.environ, {"FOOTBALLI_LATE_REVIEW_POLL": "true", "GEMINI_API_KEY": "", "ARVAN_API_KEY": ""}), \
             patch.object(reviewer, "poll", side_effect=poll), patch.object(reviewer, "flush_receipts"), \
             patch.object(uploader, "save_state", side_effect=persist), \
             patch.object(uploader, "get_youtube_client", return_value=youtube), \
             patch.object(uploader, "fetch_channel_existing_videos", return_value=[]), \
             patch.object(uploader, "download_candidate", side_effect=download), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1920,1080,240)), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None,-1)), \
             patch.object(uploader, "MediaFileUpload", side_effect=lambda path, **kwargs: Path(path).read_bytes()), \
             patch.object(uploader, "call_prepare_thumbnail", return_value=None), \
             patch.object(uploader, "add_video_to_playlists") as playlists:
            ready = uploader.poll_late_review_decisions(state, reviewer, time.monotonic()+300)
            self.assertEqual(ready, set(cards))
            self.assertTrue(all("learning_factor" not in item for item in state["pending_queue"]))
            uploader.publish_late_regular_approvals(state, ready, time.monotonic()+300)
            uploader.publish_late_regular_approvals(state, ready, time.monotonic()+300)
        self.assertEqual(insert.call_count, 2)
        self.assertEqual(playlists.call_count, 2)
        self.assertEqual(state["pending_queue"], [])
        self.assertEqual(state["last_run"]["learning"]["selected_factor"], 1.0)
        self.assertTrue(all(card["status"] == "published" for card in cards.values()))
        self.assertEqual(set(state["published_metadata"]), {"mock-late-1", "mock-late-2"})
        self.assertTrue(any("mock-late-1" in row.get("published_metadata", {}) for row in snapshots))
        self.assertEqual(set(snapshots[-1]["published_metadata"]), {"mock-late-1", "mock-late-2"})

    def test_routine_maintenance_cooldown_does_not_block_manual_or_quota_reset(self):
        state = {}
        now = 100000.0
        self.assertTrue(uploader.routine_maintenance_due(state,"analytics",routine=True,now=now))
        self.assertFalse(uploader.routine_maintenance_due(state,"analytics",routine=True,now=now+120))
        self.assertTrue(uploader.routine_maintenance_due(state,"analytics",routine=False,now=now+120))
        state["routine_maintenance"]["analytics"]["complete"] = True
        self.assertFalse(uploader.routine_maintenance_due(state,"analytics",routine=True,now=now+3*3600))
        self.assertTrue(uploader.routine_maintenance_due(state,"analytics",routine=True,now=now+4*3600))
        state["quota_exhausted_date"] = uploader.get_quota_reset_key()
        self.assertFalse(uploader.routine_maintenance_due(state,"dynamic_playlists",routine=False,now=now+4*3600))
        state["quota_exhausted_date"] = "previous-day"
        self.assertTrue(uploader.routine_maintenance_due(state,"dynamic_playlists",routine=True,now=now+4*3600))

    def test_sparse_interview_description_ignores_page_promotion_in_both_packaging_paths(self):
        source = "https://footballi.net/video/123451"
        key = "footballi:123451"
        title = "گفت و گو با نوید نمونه پیشکسوت سپیدار"
        plain = "گفت‌وگویی با نوید نمونه پیشکسوت سپیدار انجام شده است."
        promo = "نزدیک‌تر از نیمکت تیم‌ها به زمین مسابقه، با سایت و ویدیوهای فوتبالی | اختصاصی,سپیدار,نوید نمونه"
        official = "نوید نمونه درباره برنامه تمرین تیم پایه توضیح داد."
        authored = official.replace("توضیح داد", "توضیحاتی ارائه کرد")
        attributed = "نوید نمونه: به مرور زمان بازیکنان سپیدار باتجربه‌تر می‌شوند"
        verified = "به گفتهٔ نوید نمونه، به مرور زمان بازیکنان سپیدار باتجربه‌تر می‌شوند."
        safe_fallback = "نوید نمونه می‌گوید به مرور زمان بازیکنان سپیدار باتجربه‌تر می‌شوند."
        for source_title, arm, context, selection, expected, basis in (
            (title, "treatment", "", {"title": 0, "context": []}, plain, "source_headline"),
            (title, "treatment", "", None, plain, "source_headline"),
            (title, None, "", {"title": 0, "context": [], "prose": promo + "."}, plain, "source_headline"),
            (title, None, official, {"title": 0, "context": [], "prose": authored}, official, "website_source_copy"),
            (title, "treatment", official, {"title": 0, "context": [], "prose": authored}, official, "website_source_copy"),
            (attributed, "treatment", "", {"title": 0, "context": [], "prose": verified},
             verified, "ai_verified"),
            (attributed, "treatment", "", {"title": 0, "context": [],
                                          "prose": verified.replace("به مرور زمان", "هفته آینده")},
             safe_fallback, "source_headline"),
            (attributed, None, "", {"title": 0, "context": [], "prose": verified}, verified, "ai_verified"),
        ):
            with self.subTest(arm=arm, official=bool(context), provider=selection is not None, basis=basis):
                digest = hashlib.sha256(PAYLOAD).hexdigest()
                item, _, state = state_with_approval(digest)
                item.update(url=source, title=source_title, description=promo, exact_mp4=True,
                            source_editorial_description=context)
                card = owner_card(item, digest)
                state["telegram_review"]["items"] = {key: card}
                youtube = Mock()
                insert = youtube.videos.return_value.insert
                insert.return_value.next_chunk.return_value = (None, {"id": "mock-interview"})
                response = Mock(status_code=200)
                response.json.return_value = {"candidates": [{"content": {
                    "parts": [{"text": json.dumps(selection, ensure_ascii=False)}],
                }}]}

                def receive(_url, _ref, path, _representation, **_kwargs):
                    Path(path).write_bytes(PAYLOAD)
                    return "complete"

                keys = {"GEMINI_API_KEY": "fixture" if selection is not None else "", "ARVAN_API_KEY": ""}
                log = io.StringIO()
                with patch.dict(os.environ, keys), contextlib.redirect_stdout(log), \
                     patch.object(uploader.ai_seo.requests, "post", return_value=response) as post, \
                     patch.object(uploader.packaging_pilot, "assignment", return_value=arm), \
                     patch.object(large_media, "probe", return_value=large_media.Representation(len(PAYLOAD), ETAG)), \
                     patch.object(large_media, "download", side_effect=receive), \
                     patch.object(uploader, "load_state", return_value=state), patch.object(uploader, "save_state"), \
                     patch.object(uploader, "get_youtube_client", return_value=youtube), \
                     patch.object(uploader, "fetch_channel_existing_videos", return_value=[]), \
                     patch.object(uploader, "MediaFileUpload"), patch.object(uploader, "download_candidate") as ordinary, \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 421)), \
                     patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -5)), \
                     patch.object(uploader, "call_prepare_thumbnail", return_value=None), \
                     patch.object(uploader, "add_video_to_playlists"):
                    uploader.process_large_media()
                ordinary.assert_not_called()
                insert.assert_called_once()
                self.assertEqual(post.call_count, int(selection is not None and not context))
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], source_title)
                self.assertEqual(snippet["description"].splitlines()[0], expected.replace("توضیحاتی ارائه کرد", "توضیح داد"))
                self.assertIn("#فوتبالی", snippet["description"])
                self.assertNotIn("نیمکت", snippet["description"])
                self.assertNotIn("Footballi ID:", snippet["description"])
                self.assertIn(uploader.instagram_reconciliation_tag(card), snippet["tags"])
                self.assertEqual(snippet["description"].splitlines()[-1], "در سایت فوتبالی ببینید: " + source)
                self.assertEqual(card["status"], "published")
                lines = [line for line in log.getvalue().splitlines() if line.startswith("[DESCRIPTION]")]
                self.assertEqual(lines, [f"[DESCRIPTION] basis={basis} contract=grounded-prose-v9"])
                if selection is not None and not context:
                    request = post.call_args.kwargs["json"]
                    payload = json.loads(request["contents"][0]["parts"][0]["text"])
                    prompt = request["systemInstruction"]["parts"][0]["text"]
                    self.assertIn("opening of the YouTube description", prompt)
                    self.assertEqual(payload["description_facts"], [official] if context else [])
                    self.assertEqual(bool(payload["description_headline"]), not bool(context))
                    self.assertNotIn(promo, json.dumps(payload, ensure_ascii=False))

    def test_entry_point_checks_approval_hash_and_hands_exact_file_to_normal_upload(self):
        verify_probe, receive_file = large_media.probe, large_media.download
        for digest_matches in (True, False):
            with self.subTest(digest_matches=digest_matches), origin("resume") as (server, local_url):
                digest = hashlib.sha256(PAYLOAD if digest_matches else b"changed").hexdigest()
                item, card, state = state_with_approval(digest)
                item.pop("download_failures")
                item.update(originals_decision="excluded_content", verified_is_short=False, duration_seconds=460.343)
                youtube = Mock()
                insert = youtube.videos.return_value.insert
                insert.return_value.next_chunk.return_value = None, {"id": "mock-upload"}
                captured = []

                def media(path, **_kwargs):
                    captured.append(Path(path).read_bytes())
                    return Mock()

                output = io.StringIO()
                with contextlib.redirect_stdout(output), \
                     patch.object(large_media, "probe", side_effect=lambda _, ref: verify_probe(local_url, ref)), \
                     patch.object(large_media, "download",
                                  side_effect=lambda _, *args, **kw: receive_file(local_url, *args, **kw)), \
                     patch.object(uploader, "load_state", return_value=state), \
                     patch.object(uploader, "save_state"), patch.object(uploader, "get_youtube_client", return_value=youtube), \
                     patch.object(uploader, "fetch_channel_existing_videos", return_value=[]), \
                     patch.object(uploader, "MediaFileUpload", side_effect=media), \
                     patch.object(uploader, "download_candidate") as ordinary, \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=(1920, 1080, 240)), \
                     patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -5)) as audio, \
                     patch.object(uploader, "call_generate_seo", return_value={"title": "گفتگو با سرمربی تیم"}), \
                     patch.object(uploader, "call_prepare_thumbnail", return_value=None), \
                     patch.object(uploader, "add_video_to_playlists"):
                    uploader.process_large_media()
                ordinary.assert_not_called()
                self.assertNotIn("private-test-value", output.getvalue())
                self.assertGreater(server.seen[-1][0], 0)
                if digest_matches:
                    audio.assert_called_once()
                    insert.assert_called_once()
                    self.assertEqual(captured, [PAYLOAD])
                    self.assertEqual(card["status"], "published")
                else:
                    audio.assert_not_called()
                    insert.assert_not_called()
                    self.assertEqual(card["status"], "file_changed")

    def test_ordinary_queue_defers_large_retry_and_keeps_processing(self):
        digest = hashlib.sha256(PAYLOAD).hexdigest()
        item, _, state = state_with_approval(digest)
        other = {**item, "url": SOURCE.replace("1079847", "1079848"),
                 "mp4_url": VIDEO_URL.replace("approved", "other"), "download_failures": 0}
        state["pending_queue"].append(other)
        state["telegram_review"]["items"]["footballi:1079848"] = owner_card(other, digest)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(large_media, "probe", return_value=large_media.Representation(len(PAYLOAD), ETAG)), \
             patch.object(uploader, "download_candidate", return_value="") as regular, \
             patch.object(uploader, "save_state"):
            uploader.process_queue(Mock(), state, state["learning"], "today", set(), set(), set(),
                                   directory, time.monotonic() + 200, priority_only=True)
        regular.assert_called_once()
        self.assertIs(regular.call_args.args[0], other)
        self.assertEqual(item["download_failures"], 2)

    def test_only_matching_approved_retry_on_trusted_media_host_can_use_late_stage(self):
        item, card, state = state_with_approval(hashlib.sha256(PAYLOAD).hexdigest())
        self.assertIsNotNone(uploader.approved_large_media_retry(item, state))
        self.assertIsNone(uploader.approved_large_media_retry({**item, "is_short": True}, state))
        self.assertIsNone(uploader.approved_large_media_retry({**item, "mp4_url": "https://unknown.test/video"}, state))
        card["sha256"] = "f" * 64
        self.assertIsNone(uploader.approved_large_media_retry(item, state))

    def review_state(self):
        _, _, state = state_with_approval("0" * 64)
        item = dict(url="https://footballi.net/video/123456", source="footballi_web", exact_mp4=True,
                    mp4_url=VIDEO_URL, title="ورق زدن روزنامه‌های ورزشی ایران", description="",
                    originals_decision="editorial_approval_missing", source_published_at=time.time()-300,
                    is_short=False, video_id="123456", download_failures=2)
        state.update(pending_queue=[], telegram_review={"items": {}}, originals_waiting=[item])
        return state, item

    def test_review_restart_range_recovery_and_no_publication(self):
        state, item = self.review_state()
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        with tempfile.TemporaryDirectory() as folder, origin("resume") as (server, local), \
             patch.object(uploader, "STATE_FILE", str(Path(folder)/"state.json")), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(reviewer, "call", return_value={"message_id": 123}) as send, \
             patch.object(reviewer, "refresh_keyboard"), patch.object(reviewer, "send_preview_probe"), \
             patch.object(uploader, "get_youtube_client", side_effect=AssertionError), \
             patch.object(uploader, "extract_video_page_details", return_value=item.copy()) as refresh, \
             patch.object(large_media, "sanitize_url", return_value=local), \
             patch.object(uploader.originals, "audit_with_ai", return_value="approved") as audit, \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -1)), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 120)), \
             patch.object(uploader, "download_candidate") as ordinary:
            self.assertFalse(uploader.originals.editorial_review_topic(item))
            uploader.propose_telegram_reviews(reviewer, state, folder, time.monotonic()+400)
            ordinary.assert_not_called()
            uploader.save_state(state)
            with patch.object(large_media, "download", return_value="time_limit") as slow:
                uploader.process_large_media()
                self.assertGreater(slow.call_args.kwargs["max_seconds"], 1500)
            uploader.process_large_media()
            refresh.assert_called_once()
            send.assert_not_called()
            saved = uploader.load_state()
            self.assertGreater(saved["originals_waiting"][0]["next_media_attempt"], time.time())
            saved["originals_waiting"][0]["next_media_attempt"] = 0
            uploader.save_state(saved)
            uploader.process_large_media()
            uploader.process_large_media()
            saved = uploader.load_state()
            uploader.propose_telegram_reviews(reviewer, saved, folder, time.monotonic()+400)
            self.assertGreater(server.transfers, 1)
            send.assert_called_once()
            audit.assert_called_once()
            record = saved["telegram_review"]["items"]["footballi:123456"]
            self.assertEqual(record["sha256"], hashlib.sha256(PAYLOAD).hexdigest())
            self.assertEqual(record["status"], "waiting")
            self.assertEqual(record["message_id"], 123)
            self.assertFalse(saved["pending_queue"])

    def test_review_rotation_identity_and_screening(self):
        for case in ("wrong_source", "short_duration", "silent", "cap", "rejected", "expired"):
            with self.subTest(case=case):
                state, item = self.review_state()
                state["originals_waiting"].insert(0, dict(item, url=SOURCE, long_review_attempt_at=time.time()-500))
                fresh = item.copy()
                if case == "wrong_source":
                    fresh["url"] = SOURCE
                if case == "cap":
                    state["last_run"]["telegram_proposals"] = {"sent": uploader.MAX_TELEGRAM_PROPOSALS_PER_RUN}
                if case == "rejected":
                    state["rejected_urls"].append(item["url"])
                if case == "expired":
                    item["source_published_at"] = time.time()-50*3600
                if case in {"cap", "rejected", "expired"}:
                    state["originals_waiting"].pop(0)
                reviewer = Mock()
                with patch.object(uploader, "load_state", return_value=state), patch.object(uploader, "save_state"), \
                     patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
                     patch.object(uploader, "extract_video_page_details", return_value=fresh) as refresh, \
                     patch.object(large_media, "probe", return_value=None), \
                     patch.object(large_media, "download", return_value="complete") as transfer, \
                     patch.object(uploader, "get_exact_video_dimensions", return_value=(1280,720,119 if case=="short_duration" else 200)), \
                     patch.object(uploader.media_utils, "inspect_audio_file", return_value=("silent_audio", None)), \
                     patch.object(uploader.originals, "audit_with_ai") as audit:
                    uploader.process_one_long_review(state, time.monotonic()+1680)
                    if case in {"cap", "rejected", "expired"}:
                        refresh.assert_not_called()
                    else:
                        refresh.assert_called_once_with(item["url"], allow_existing=True)
                    self.assertEqual(transfer.call_count, int(case in {"short_duration", "silent"}))
                    reviewer.send_card.assert_not_called()
                    audit.assert_not_called()

    def test_full_transfer_requires_complete_identity_body(self):
        for status, length in ((200, len(PAYLOAD)), (200, len(PAYLOAD)+1), (206, len(PAYLOAD)), (200, 0)):
            with tempfile.TemporaryDirectory() as folder, patch.object(large_media.requests, "get") as get:
                response = get.return_value.__enter__.return_value
                response.status_code = status
                response.headers = {"Content-Length": str(length)}
                response.iter_content.return_value = [PAYLOAD]
                path = Path(folder)/"review.mp4"
                result = large_media.download(VIDEO_URL, SOURCE, path, None)
                expected = status == 200 and length == len(PAYLOAD)
                self.assertEqual(result == "complete", expected)
                self.assertEqual(path.exists(), expected)
                self.assertFalse(path.with_suffix(".part").exists())

    def test_refused_probe_and_stalled_ranges_are_bounded(self):
        with patch.object(large_media.requests, "get") as get:
            get.return_value.__enter__.return_value.status_code = 429
            with self.assertRaises(large_media.SourceUnavailable):
                large_media.probe(VIDEO_URL, SOURCE, review=True)
            get.assert_called_once()
        with tempfile.TemporaryDirectory() as folder, patch.object(large_media.requests, "Session") as session, \
             patch.object(large_media.time, "sleep"):
            request = session.return_value.__enter__.return_value.get
            request.side_effect = large_media.requests.Timeout
            path = Path(folder) / "review.mp4"
            identity = large_media.Representation(len(PAYLOAD), ETAG)
            self.assertEqual(large_media.download(VIDEO_URL, SOURCE, path, identity, review=True), "no_progress")
            self.assertEqual(request.call_count, 3)
            self.assertFalse(path.exists())

    def test_slow_first_attempt_yields_to_short_then_resumes_for_review_only(self):
        state, item = self.review_state()
        item.pop("download_failures")
        item["alternate_mp4_url"] = "https://vod.cdnboks.com/other.mp4"
        other = dict(item, url=SOURCE, mp4_url="https://vod.cdnboks.com/short.mp4", is_short=True)
        state["originals_waiting"].append(other)
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        clock = [100.]
        def chunks():
            clock[0] += 21
            yield PAYLOAD * 12
            self.fail("slow review should have yielded before the next chunk")
        slow = Mock(status_code=200, headers={"Content-Length": "279352796"}, history=[])
        slow.iter_content.return_value = chunks()
        quick = Mock(status_code=200, headers={"Content-Length": "4096"}, history=[])
        quick.iter_content.return_value = [b"x" * 4096]
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(uploader, "STATE_FILE", str(Path(folder)/"state.json")), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(reviewer, "call", side_effect=[{"message_id": 22}, {"message_id": 23}]) as send, \
             patch.object(reviewer, "refresh_keyboard"), patch.object(reviewer, "send_preview_probe"), \
             patch.object(uploader, "get_youtube_client", side_effect=AssertionError), \
             patch.object(uploader, "extract_video_page_details", return_value=item.copy()), \
             patch.object(uploader.originals, "audit_with_ai", return_value="approved"), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -1)), \
             patch.object(uploader, "get_exact_video_dimensions", side_effect=[(1080,1920,115),(1280,720,450)]):
            with patch.object(time, "monotonic", side_effect=lambda: clock[0]), \
                 patch.object(uploader.media_utils.requests, "get") as get:
                get.return_value.__enter__.side_effect = [slow, quick]
                uploader.propose_telegram_reviews(reviewer, state, folder, 500)
                self.assertEqual(get.call_count, 2)
                self.assertFalse(Path(folder, "review.mp4.part").exists())
            self.assertTrue(item["slow_review_transfer"])
            self.assertNotIn("download_failures", item)
            self.assertEqual(list(state["telegram_review"]["items"]), ["footballi:1079847"])
            uploader.save_state(state)
            with origin("resume") as (server, local), patch.object(large_media, "sanitize_url", return_value=local):
                uploader.process_large_media()
                uploader.process_large_media()
                self.assertGreater(server.transfers, 1)
            self.assertEqual(send.call_count, 2)
            saved = uploader.load_state()
            card = saved["telegram_review"]["items"]["footballi:123456"]
            self.assertEqual(card["status"], "waiting")
            self.assertEqual(card["sha256"], hashlib.sha256(PAYLOAD).hexdigest())
            self.assertFalse(saved["pending_queue"])
            reviewed = next(row for row in saved["originals_waiting"] if row["url"] == item["url"])
            self.assertIsNone(uploader.approved_large_media_retry(reviewed, saved))
            reviewer.record_decision(card, "a")
            self.assertTrue(uploader.approved_large_media_retry(reviewed, saved))
            card["approval"]["sha256"] = "e" * 64
            self.assertIsNone(uploader.approved_large_media_retry(reviewed, saved))

    def test_multiple_slow_sources_defer_in_same_ordinary_run(self):
        state, base = self.review_state()
        base.pop("download_failures")
        candidates = [dict(base, url=f"https://footballi.net/video/{123456+i}",
                           video_id=str(123456+i),
                           mp4_url=f"https://vod.cdnboks.com/source{i}.mp4")
                      for i in range(4)]
        state["originals_waiting"] = candidates
        # Both sub-128 MiB slow files and large slow files must get the hint,
        # even after a previous candidate has yielded.
        clock = [100.]
        responses = []
        for size in (32, 96, 160, 240):
            def chunks():
                clock[0] += 21
                yield b"x" * 256 * 1024
                self.fail("source should have yielded before its next chunk")
            r = Mock(status_code=200, headers={"Content-Length": str(size*large_media.MIB)}, history=[])
            r.iter_content.return_value = chunks()
            responses.append(r)
        reviewer = Mock()
        with tempfile.TemporaryDirectory() as folder, patch.object(uploader, "save_state"), \
             patch.object(time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(uploader.media_utils.requests, "get") as get:
            get.return_value.__enter__.side_effect = responses
            uploader.propose_telegram_reviews(reviewer, state, folder, 600)
            self.assertEqual(get.call_count, 4)
            self.assertFalse(Path(folder, "review.mp4.part").exists())
            self.assertFalse(Path(folder, "review.mp4").exists())
        self.assertTrue(all(c.get("slow_review_transfer") for c in candidates))
        self.assertTrue(all("download_failures" not in c for c in candidates))
        reviewer.send_card.assert_not_called()

    def test_partial_read_timeout_immediately_defers_only_exact_review(self):
        for size_hint in (None, (3001, large_media.MAX_BYTES)):
            with self.subTest(size_hint=size_hint), tempfile.TemporaryDirectory() as folder, \
                 patch.object(uploader.media_utils.requests, "get") as get:
                response = get.return_value.__enter__.return_value
                response.status_code = 200
                response.history = []
                response.headers = {"Content-Length": str(32*large_media.MIB)}
                def chunks():
                    yield b"x" * 4096
                    raise uploader.media_utils.requests.Timeout
                response.iter_content.return_value = chunks()
                path = Path(folder, "review.mp4")
                if size_hint:
                    with self.assertRaises(uploader.media_utils.SlowReviewTransfer):
                        uploader.media_utils.download_file(VIDEO_URL, str(path), review_size_range=size_hint)
                else:
                    self.assertFalse(uploader.media_utils.download_file(VIDEO_URL, str(path)))
                self.assertFalse(path.exists())
                self.assertFalse(Path(str(path)+".part").exists())

    def test_bounded_long_worker_reviews_three_distinct_files_then_next_run(self):
        state, base = self.review_state()
        candidates = [dict(base, url=f"https://footballi.net/video/{123456+i}",
                           video_id=str(123456+i), mp4_url=f"https://vod.cdnboks.com/source{i}.mp4",
                           next_media_attempt=time.time()-100+i)
                      for i in range(4)]
        state["originals_waiting"] = candidates
        fresh = {row["url"]:row for row in candidates}
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        def download(url, referer, path, *args, **kwargs):
            Path(path).write_bytes((url.encode()*4096)[:65536])
            return "complete"
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(uploader, "STATE_FILE", str(Path(folder)/"state.json")), \
             patch.object(uploader, "load_state", return_value=state), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(reviewer, "call", side_effect=[{"message_id":i} for i in range(50,54)]) as send, \
             patch.object(reviewer, "refresh_keyboard"), \
             patch.object(uploader, "get_youtube_client", side_effect=AssertionError), \
             patch.object(uploader, "extract_video_page_details", side_effect=lambda url, **kw: fresh[url].copy()), \
             patch.object(large_media, "probe", return_value=None), \
             patch.object(large_media, "download", side_effect=download) as transfer, \
             patch.object(uploader.originals, "audit_with_ai", return_value="approved"), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -1)), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280,720,240)):
            uploader.process_large_media()
            self.assertEqual(transfer.call_count, 3)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(len(state["telegram_review"]["items"]), 3)
            uploader.process_large_media()
            self.assertEqual(transfer.call_count, 4)
            self.assertEqual(send.call_count, 4)
            self.assertEqual(len(state["telegram_review"]["items"]), 4)
            self.assertTrue(all(c["status"]=="waiting" for c in state["telegram_review"]["items"].values()))
            self.assertFalse(state["pending_queue"])

    def test_long_worker_stops_at_source_throttle(self):
        state, base = self.review_state()
        second = dict(base, url="https://footballi.net/video/123457", video_id="123457",
                      mp4_url="https://vod.cdnboks.com/second.mp4")
        state["originals_waiting"].append(second)
        until = time.time() + 1800
        with patch.object(uploader.telegram.TelegramReview, "from_env", return_value=Mock()), \
             patch.object(uploader, "save_state"), \
             patch.object(uploader, "extract_video_page_details", return_value=base.copy()), \
             patch.object(large_media, "probe", side_effect=large_media.Throttled(until)) as probe, \
             patch.object(large_media, "download") as transfer:
            uploader.process_long_review(state, time.monotonic()+1680)
        probe.assert_called_once()
        transfer.assert_not_called()
        self.assertGreaterEqual(base["next_media_attempt"], until)
        self.assertNotIn("long_review_attempt_at", second)

    def test_shared_review_deadline_prevents_second_start(self):
        clock = [100.]
        state = {}
        deadline = 1780.
        def one(*args):
            clock[0] = 1700.
            return True
        with patch.object(time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(uploader, "process_one_long_review", side_effect=one) as worker:
            uploader.process_long_review(state, deadline)
        worker.assert_called_once_with(state, deadline, None)

    def test_progress_is_bounded_and_has_no_urls(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log), patch.object(time, "monotonic", side_effect=[1, 30, 45, 61]):
            last = 0
            for n in range(4):
                last = large_media.report_progress(last, n, 4, n < 2)
        self.assertEqual(log.getvalue().splitlines(), [
            "[LONG-REVIEW] Downloading: 1/4 bytes (25%).",
            "[LARGE-MEDIA] Downloading: 3/4 bytes (75%)."])

    def test_slow_hint_only_for_explicit_large_identity_response(self):
        for size, enabled, elapsed in ((4096, True, 22), (4096, False, 22), (4096, True, 4)):
            with self.subTest(enabled=enabled, elapsed=elapsed), tempfile.TemporaryDirectory() as folder, \
                 patch.object(uploader.media_utils.requests, "get") as get, \
                 patch.object(time, "monotonic", side_effect=[0, elapsed, elapsed, elapsed, elapsed]):
                response = get.return_value.__enter__.return_value
                response.status_code = 200
                response.history = []
                response.headers = {"Content-Length": str(size)}
                response.iter_content.return_value = [b"a"*256, b"x"*(size-256)]
                window = (8192 if elapsed == 22 else 4096, 16384) if enabled else None
                self.assertTrue(uploader.media_utils.download_file(
                    VIDEO_URL, str(Path(folder)/"test.mp4"), max_seconds=105, review_size_range=window))
