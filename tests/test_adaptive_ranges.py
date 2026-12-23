"""Loopback only. Simulate ordered and out-of-order deliveries at reduced scale."""
import contextlib
import hashlib
import io
import multiprocessing
import random
import re
import socket
import tempfile
import threading
import time
import unittest
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import large_media as media
from test_large_media import state_with_approval, SOURCE, ETAG

SAMPLE = 512 * 1024
DATA = random.Random(25).randbytes(9 * SAMPLE + 37)
SHA = hashlib.sha256(DATA).hexdigest()


class Feed(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:
            pass  # Deliberate cancellation of the other in-flight request.

    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
        with server.lock:
            server.calls.append((start, end, self.headers.get("If-Range")))
            server.active += 1
            server.peak = max(server.peak, server.active)
        try:
            self.serve_range(start, end)
        except OSError:
            pass  # Expected disconnect on rejected or cancelled requests.
        finally:
            with server.lock:
                server.active -= 1

    def serve_range(self, start, end):
        server = self.server
        mode = server.mode if start == SAMPLE else ""
        if mode in ("429", "503", "busy"):
            self.send_response(429 if mode == "429" else 503)
            if mode != "503":
                self.send_header("Retry-After", "7200")
            else:
                server.mode = "recovered"
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "stall":
            server.stop.wait(10)
            return
        self.send_response(200 if mode == "ignored" else 206)
        self.send_header("ETag", '"different"' if mode == "changed" else ETAG)
        self.send_header("Content-Range", f"bytes {start+int(mode == 'wrong')}-{end}/{len(DATA)}")
        if mode != "no_length":
            self.send_header("Content-Length", str(end-start+1+int(mode == "length")))
        if mode == "encoded":
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if mode == "break":
            self.wfile.write(DATA[start:start+300*1024])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if mode == "reverse":
            server.second.wait(2)
        for pos in range(start, end+1, 64*1024):
            data = DATA[pos:min(end+1,pos+64*1024)]
            if mode == "corrupt" and pos == start:
                data = bytes([data[0] ^ 1]) + data[1:]
            if server.rate:
                with server.lock:
                    lane = 0 if server.mode == "shared" else self.client_address[1]
                    due = max(time.monotonic(), server.slots.get(lane, 0)) + len(data)/server.rate
                    server.slots[lane] = due
                time.sleep(max(0, due-time.monotonic()))
            self.wfile.write(data)
        if start == 2*SAMPLE:
            server.second.set()


@contextlib.contextmanager
def feed(mode, rate=0):
    with ThreadingHTTPServer(("127.0.0.1", 0), Feed) as server:
        server.mode, server.rate = mode, rate
        server.stop, server.second = threading.Event(), threading.Event()
        server.lock, server.calls, server.slots = threading.Lock(), [], {}
        server.active = server.peak = 0
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}/data"
        finally:
            server.stop.set()
            server.shutdown()
            thread.join()


@patch.multiple(media, MIN_BYTES=1, ADAPTIVE_MIN=1, SAMPLE=SAMPLE, SPAN_BYTES=2*SAMPLE, DISK_RESERVE=0)
class AdaptiveTests(unittest.TestCase):
    def transfer(self, mode, *, seconds=12, review=False, rate=0):
        children = set(multiprocessing.active_children())
        with tempfile.TemporaryDirectory() as folder, feed(mode, rate) as (server, url):
            target = Path(folder)/"data.mp4"
            rep = media.probe(url, SOURCE)
            item = {}
            log = io.StringIO()
            with contextlib.redirect_stdout(log):
                result = uploader.transfer_media(item, url, SOURCE, target, rep, max_seconds=seconds, review=review)
            self.assertEqual(set(multiprocessing.active_children()), children)
            self.assertFalse(target.with_suffix(".part").exists())
            self.assertLessEqual(server.peak, 2)
            self.assertLessEqual(len(server.calls), media.MAX_REQUESTS)
            self.assertTrue(all(call[2] == ETAG for call in server.calls[1:]))
            if result == "complete":
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), SHA)
            else:
                self.assertFalse(target.exists())
            return result, item, server.calls, log.getvalue()

    def test_exact_threshold_and_order_without_refetch(self):
        for duration, expected in ((1.60, 2), (1.61, 1), (2, 1), (1, 2)):
            clock = [0.]
            batches = []
            def events(readers, spans, deadline):
                batches.append(len(spans))
                clock[0] += duration if len(spans) == 2 else 1
                for index in reversed(range(len(spans))):
                    a,b = spans[index]
                    yield index, DATA[a:b+1]
                    yield index, "done"
            args = ("", SOURCE, media.Representation(len(DATA), ETAG), False, 90)
            output = io.BytesIO()
            with patch.object(media, "_events", events), patch.object(time, "monotonic", side_effect=lambda: clock[0]):
                self.assertEqual(media._transfer(output, args, [1,2], None), "complete")
            self.assertEqual(batches[:3], [1, 2, expected])
            self.assertEqual(output.getvalue(), DATA)

    def test_out_of_order_and_resume_only_missing_bytes(self):
        for mode in ("reverse", "break", "503"):
            result, _, calls, log = self.transfer(mode, review=True)
            self.assertEqual(result, "complete")
            self.assertIn((2*SAMPLE, 3*SAMPLE-1, ETAG), calls)
            if mode == "break":
                self.assertIn((SAMPLE+256*1024, 2*SAMPLE-1, ETAG), calls)
            if mode == "reverse":
                self.assertEqual(sum(b-a+1 for a,b,_ in calls[1:]), len(DATA))
            else:
                self.assertEqual(sum(a == 2*SAMPLE for a,_,_ in calls), 1)

    def test_identity_and_length_are_mandatory(self):
        for mode in ("changed", "wrong", "ignored", "encoded", "length", "no_length"):
            with self.subTest(mode=mode):
                result, _, calls, _ = self.transfer(mode)
                self.assertEqual(result, "range_or_validator_changed")
                self.assertLessEqual(len(calls), 4)

    def test_throttle_stops_both_readers_and_preserves_backoff(self):
        for mode in ("429", "busy"):
            now = time.time()
            result, item, calls, _ = self.transfer(mode, review=mode == "busy")
            self.assertEqual(result, "rate_limited")
            self.assertLessEqual(len(calls), 4)
            self.assertGreaterEqual(item["next_media_attempt"], now+7200)
            self.assertTrue(uploader.media_throttled(item))
        when = int(time.time())+3600
        response = Mock(status_code=429, headers={"Retry-After":formatdate(when, usegmt=True)})
        self.assertEqual(media.throttle_until(response), when)

    def test_budget_and_abort(self):
        with patch.object(media, "MAX_REQUESTS", 4):
            result, _, calls, _ = self.transfer("normal")
            self.assertEqual((result,len(calls)), ("request_limit",4))
        start = time.monotonic()
        self.assertEqual(self.transfer("stall", seconds=2)[0], "time_limit")
        self.assertLess(time.monotonic()-start, 4)

    def test_approved_worker_exact_digest_and_corruption(self):
        for mode in ("reverse", "corrupt"):
            item, card, state = state_with_approval(SHA)
            youtube = Mock()
            insert = youtube.videos.return_value.insert
            insert.return_value.next_chunk.return_value = None, {"id": "mock-upload"}
            with feed(mode) as (server, local), \
                 patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY":"true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                                           "FOOTBALLI_TELEGRAM_CHECKPOINT":"false","FOOTBALLI_LARGE_MEDIA_STAGE":"true"}), \
                 patch.object(media, "sanitize_url", return_value=local), \
                 patch.object(uploader, "load_state", return_value=state), patch.object(uploader, "save_state"), \
                 patch.object(uploader, "get_youtube_client", return_value=youtube), \
                 patch.object(uploader, "fetch_channel_existing_videos", return_value=[]), \
                 patch.object(uploader, "MediaFileUpload", side_effect=lambda path, **kw: Path(path).read_bytes()), \
                 patch.object(uploader, "get_exact_video_dimensions", return_value=(1920,1080,240)), \
                 patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None,-5)), \
                 patch.object(uploader, "call_generate_seo", return_value={"title": item["title"]}), \
                 patch.object(uploader, "call_prepare_thumbnail", return_value=None), \
                 patch.object(uploader, "add_video_to_playlists"):
                uploader.process_large_media()
                self.assertGreaterEqual(len(server.calls), 4)
            if mode == "reverse":
                insert.assert_called_once()
                self.assertTrue(insert.call_args.kwargs["media_body"] == DATA)
            else:
                insert.assert_not_called()
                self.assertEqual(card["status"], "file_changed")

    @patch.dict("os.environ", {"FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false"})
    def test_priority_cannot_override_probe_throttle(self):
        item, card, state = state_with_approval(SHA)
        until = time.time() + 7200
        with patch.object(uploader, "load_state", return_value=state), \
             patch.object(uploader, "save_state") as save, \
             patch.object(uploader, "is_priority_item", return_value=True), \
             patch.object(uploader, "publication_block", return_value=""), \
             patch.object(uploader, "process_long_review"), \
             patch.object(uploader, "get_youtube_client", side_effect=AssertionError), \
             patch.object(media, "probe", side_effect=media.Throttled(until)) as probe:
            uploader.process_large_media()
            uploader.process_large_media()
            probe.assert_called_once()
            save.assert_called_once_with(state)
            self.assertEqual(item["next_media_attempt"], until)
            self.assertEqual(card["status"], "approved")

    @patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY": "true", "FOOTBALLI_TELEGRAM_PREVIEW_ONLY": "false",
                              "FOOTBALLI_TELEGRAM_CHECKPOINT": "false", "FOOTBALLI_LARGE_MEDIA_STAGE": "true"})
    def test_recovered_review_creates_one_digest_bound_card_only(self):
        import test_large_media
        state, item = test_large_media.LargeMediaQueueTests().review_state()
        reviewer = uploader.telegram.TelegramReview("fixture", 91)
        with feed("reverse") as (server, local), \
             patch.object(uploader, "load_state", return_value=state), patch.object(uploader, "save_state"), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=reviewer), \
             patch.object(reviewer, "call", return_value={"message_id": 123}) as send, \
             patch.object(reviewer, "refresh_keyboard"), patch.object(reviewer, "send_preview_probe"), \
             patch.object(uploader, "get_youtube_client", side_effect=AssertionError), \
             patch.object(uploader, "extract_video_page_details", return_value=item.copy()), \
             patch.object(media, "sanitize_url", return_value=local), \
             patch.object(uploader.originals, "audit_with_ai", return_value="approved"), \
             patch.object(uploader.media_utils, "inspect_audio_file", return_value=(None, -1)), \
             patch.object(uploader, "get_exact_video_dimensions", return_value=(1280, 720, 120)):
            uploader.process_large_media()
            uploader.process_large_media()
            send.assert_called_once()
            self.assertGreaterEqual(len(server.calls), 4)
            record = state["telegram_review"]["items"][uploader.telegram.source_id(item)]
            self.assertEqual((record["status"], record["sha256"]), ("waiting", SHA))
            self.assertFalse(state["pending_queue"])
