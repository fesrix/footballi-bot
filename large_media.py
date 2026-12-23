"""Bounded HTTP range transfers for an exact media representation."""
import multiprocessing
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from multiprocessing.connection import wait
import os
import re
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from ai_seo import sanitize_url
from config import HEADERS


MIB = 1024 ** 2
MIN_BYTES = 48 * MIB
MAX_BYTES = 1024 * MIB
DISK_RESERVE = 256 * MIB
TRANSFER_SECONDS = 28 * 60
SPAN_BYTES = 32 * MIB
MAX_REQUESTS = 48
ADAPTIVE_MIN = 128 * MIB
SAMPLE = 8 * MIB
_CONTENT_RANGE = re.compile(r"bytes ([0-9]{1,15})-([0-9]{1,15})/([0-9]{1,15})", re.ASCII)
_STRONG_ETAG = re.compile(r'"[!\x23-\x7e\x80-\xff]*"')


@dataclass(frozen=True)
class Representation:
    size: int
    etag: str


def response_range(response, start, end, expected=None):
    """Accept exactly the requested bytes of an identity-encoded representation."""
    fields = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
    etag = response.headers.get("ETag", "")
    if (response.status_code != 206 or not fields or not _STRONG_ETAG.fullmatch(etag)
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
        return None
    first, last, size = map(int, fields.groups())
    if (first != start or last != end or not 0 <= first <= last < size
            or (expected and (size != expected.size or etag != expected.etag))):
        return None
    length = response.headers.get("Content-Length")
    if response.headers.get("Transfer-Encoding") or length != str(end - start + 1):
        return None
    return Representation(size, etag)


def range_headers(referer, start, end, etag=None):
    headers = {**HEADERS, "Referer": requests.utils.requote_uri(referer), "Range": f"bytes={start}-{end}",
               "Accept-Encoding": "identity"}
    if etag:
        headers["If-Range"] = etag
    return headers


class SourceUnavailable(Exception):
    """Do not follow a refused or failed probe with a second full request."""


class Throttled(SourceUnavailable):
    def __init__(self, until):
        self.until = until


def throttle_until(response):
    raw = response.headers.get("Retry-After", "").strip()
    if response.status_code != 429 and not (raw and 500 <= response.status_code < 600):
        return None
    now = time.time()
    try:
        until = (now + int(raw) if re.fullmatch(r"[0-9]{1,11}", raw)
                 else parsedate_to_datetime(raw).timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        until = now + 1200
    return max(now + 60, until)


def probe(url, referer, *, review=False):
    try:
        with requests.get(sanitize_url(url), headers=range_headers(referer, 0, 0),
                          timeout=(3, 4), stream=True, allow_redirects=False) as response:
            if until := throttle_until(response):
                raise Throttled(until)
            if review and response.status_code not in {200, 206}:
                raise SourceUnavailable
            return response_range(response, 0, 0)
    except requests.RequestException:
        if review:
            raise SourceUnavailable from None
        return None


class TransferExpired(Exception):
    """Interrupt a stalled transfer at the process wall-clock deadline."""


def expire_transfer(_signum, _frame):
    raise TransferExpired


def download(url, referer, destination, representation, *, max_seconds=TRANSFER_SECONDS, review=False):
    """Resume validated ranges and enforce a hard deadline on the Linux runner."""
    if max_seconds <= 0:
        return "time_limit"
    if not hasattr(signal, "setitimer"):
        return download_ranges(url, referer, destination, representation, max_seconds, review=review)
    handler = signal.signal(signal.SIGALRM, expire_transfer)
    try:
        signal.setitimer(signal.ITIMER_REAL, max_seconds)
        return download_ranges(url, referer, destination, representation, max_seconds, review=review)
    except TransferExpired:
        return "time_limit"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)


def report_progress(last, offset, total, review):
    now = time.monotonic()
    if now - last < 30:
        return last
    stage = "LONG-REVIEW" if review else "LARGE-MEDIA"
    print(f"[{stage}] Downloading: {offset:,}/{total:,} bytes ({100 * offset // total}%).")
    return now


def _read_span(session, url, referer, rep, review, deadline, start, end):
    """One GET only. The coordinator owns all retries and file writes."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        yield "time_limit"
        return
    try:
        with session.get(url, headers=range_headers(referer, start, end, rep.etag),
                         stream=True, allow_redirects=False,
                         timeout=(min(5, remaining), min(30 if review else 8, remaining))) as response:
            if until := throttle_until(response):
                yield float(until)
                return
            if response.status_code in {408, 500, 502, 503, 504}:
                yield "retry"
                return
            if not response_range(response, start, end, rep):
                yield "range_or_validator_changed"
                return
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if chunk:
                    yield chunk
    except requests.RequestException:
        yield "retry"
        return
    yield "done"


def _reader(pipe, args):
    # No API client, state or file handles from the uploader in spawned readers.
    try:
        with pipe, requests.Session() as session:
            pipe.send("ready")
            while True:
                span = pipe.recv()
                for event in _read_span(session, *args, *span):
                    pipe.send(event)
    except (EOFError, OSError):
        pass


@contextmanager
def _readers(args, deadline):
    # Socket/DNS waits in a thread cannot be cancelled by the main SIGALRM.
    # Keep exactly two persistent sessions and reap both on every exit.
    ctx = multiprocessing.get_context("spawn")
    workers = []
    try:
        for _ in range(2):
            parent, child = ctx.Pipe()
            proc = ctx.Process(target=_reader, args=(child, args), daemon=True)
            workers.append((parent, proc))
            try:
                proc.start()
            finally:
                child.close()
        for pipe, _ in workers:
            if not pipe.poll(max(0, deadline - time.monotonic())) or pipe.recv() != "ready":
                raise TransferExpired
        yield [pipe for pipe, _ in workers]
    finally:
        for pipe, proc in workers:
            pipe.close()
            if proc.pid and proc.is_alive():
                proc.kill()
        for _, proc in workers:
            if proc.pid:
                proc.join(timeout=1)
                proc.close()


def _events(readers, spans, deadline):
    active = {}
    for index, span in enumerate(spans):
        pipe = readers[index]
        pipe.send(span)
        active[pipe] = index
    while active:
        ready = wait(active, timeout=max(0, deadline - time.monotonic()))
        if not ready:
            raise TransferExpired
        for pipe in ready:
            event = pipe.recv()
            yield active[pipe], event
            if not isinstance(event, bytes):
                del active[pipe]


def _transfer(output, args, readers, session):
    _, _, rep, review, deadline = args
    last_report = time.monotonic()
    remaining = MAX_REQUESTS - 1  # reserve the initial representation probe
    offset = stalls = 0
    baseline = None
    gaps = []
    adaptive = bool(readers)
    while offset < rep.size:
        start_time = time.monotonic()
        if start_time >= deadline:
            return "time_limit"
        sampling = adaptive and offset in (0, SAMPLE)
        pair = adaptive and offset > 0 and remaining >= 2
        width = SAMPLE if sampling else SPAN_BYTES
        stop = min(rep.size, offset + width * (2 if pair else 1))
        if pair and stop - offset > width:
            # Balance the final pair instead of leaving one connection idle.
            mid = (offset + stop) // 2
            spans = [(offset, mid - 1), (mid, stop - 1)]
        else:
            spans = [(offset, stop - 1)]
        if gaps:
            spans = [gaps.pop(0)]
        if remaining < len(spans):
            return "request_limit"
        remaining -= len(spans)
        positions = [a for a, _ in spans]
        received = 0
        interrupted = False
        events = (_events(readers, spans, deadline) if readers else
                  ((0, event) for event in _read_span(session, *args, *spans[0])))
        for index, event in events:
            if time.monotonic() >= deadline:
                return "time_limit"
            end = spans[index][1] + 1
            if isinstance(event, float):
                raise Throttled(event)
            if isinstance(event, bytes):
                if positions[index] + len(event) > end:
                    return "overlong_response"
                output.seek(positions[index])
                if output.write(event) != len(event):
                    return "local_io"
                positions[index] += len(event)
                received += len(event)
                last_report = report_progress(last_report, offset + received, rep.size, review)
            elif event == "retry":
                if positions[index] >= end:
                    return "ambiguous_eof"
                interrupted = True
            elif event != "done":
                return event
            elif positions[index] != end:
                return "incomplete"
        if interrupted:
            # Never race a retry against the other request. Finish the
            # missing interval(s) serially, retaining all confirmed bytes.
            adaptive = False
            offset += received
            if readers:
                gaps = [(pos, end) for pos, (_, end) in zip(positions, spans) if pos <= end] + gaps
            stalls = stalls + 1 if not received else 0
            if stalls >= 3:
                return "no_progress"
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            continue
        stalls = 0
        elapsed = time.monotonic() - start_time
        if sampling and not offset:
            baseline = elapsed
        elif sampling:
            gain = 2 * baseline / max(elapsed, 1e-6)
            adaptive = gain >= 1.25
            print(f"[LARGE-MEDIA] Two-connection sample {gain:.2f}x; continuing with {2 if adaptive else 1}.")
        offset += received
    return "complete"


def download_ranges(url, referer, destination, representation, max_seconds, *, review=False):
    if representation is None:
        return download_whole(url, referer, destination, max_seconds, review=review)
    target = Path(destination)
    if not MIN_BYTES <= representation.size <= MAX_BYTES:
        return "size_limit"
    if not _STRONG_ETAG.fullmatch(representation.etag or ""):
        return "range_or_validator_changed"
    deadline = time.monotonic() + max_seconds
    args = (sanitize_url(url), referer, representation, review, deadline)
    part = target.with_suffix(".part")
    created = False
    try:
        if shutil.disk_usage(target.parent).free < representation.size + DISK_RESERVE:
            return "disk_limit"
        with part.open("xb") as output:
            created = True
            if representation.size >= ADAPTIVE_MIN and MAX_REQUESTS >= 4:
                with _readers(args, deadline) as readers:
                    result = _transfer(output, args, readers, None)
            else:
                with requests.Session() as session:
                    result = _transfer(output, args, None, session)
        if result != "complete":
            return result
        if part.stat().st_size != representation.size:
            return "incomplete"
        if time.monotonic() >= deadline:
            return "time_limit"
        part.replace(target)
        return "complete"
    except EOFError:
        return "worker_unavailable"
    except OSError:
        return "local_io"
    finally:
        if created:
            part.unlink(missing_ok=True)


def download_whole(url, referer, destination, max_seconds, *, review=False):
    """No strong range identity: one independent, length-checked 200 or nothing."""
    target = Path(destination)
    part = target.with_suffix(".part")
    last_report = time.monotonic()
    deadline = last_report + max_seconds
    created = False
    try:
        headers = {**HEADERS, "Referer": requests.utils.requote_uri(referer), "Accept-Encoding": "identity"}
        with requests.get(sanitize_url(url), headers=headers, stream=True, allow_redirects=False,
                          timeout=(5, 30)) as response:
            if until := throttle_until(response):
                raise Throttled(until)
            length = response.headers.get("Content-Length", "")
            if (response.status_code != 200 or "Content-Range" in response.headers
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or not re.fullmatch(r"[0-9]{1,15}", length)):
                return "unverified_full_response"
            size = int(length)
            if not 3000 < size <= MAX_BYTES:
                return "size_limit"
            if shutil.disk_usage(target.parent).free < size + DISK_RESERVE:
                return "disk_limit"
            with part.open("xb") as output:
                created = True
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    if time.monotonic() >= deadline:
                        return "time_limit"
                    if output.tell() + len(chunk) > size:
                        return "overlong_response"
                    output.write(chunk)
                    last_report = report_progress(last_report, output.tell(), size, review)
                if output.tell() != size:
                    return "incomplete"
        part.replace(target)
        return "complete"
    except requests.RequestException:
        return "transfer_failed"
    except OSError:
        return "local_io"
    finally:
        if created:
            part.unlink(missing_ok=True)
