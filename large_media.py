"""Bounded HTTP range transfers for an exact media representation."""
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
    if length is not None and length != str(end - start + 1):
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


def probe(url, referer, *, review=False):
    try:
        with requests.get(sanitize_url(url), headers=range_headers(referer, 0, 0),
                          timeout=(3, 4), stream=True, allow_redirects=False) as response:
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


def download_ranges(url, referer, destination, representation, max_seconds, *, review=False):
    if representation is None:
        return download_whole(url, referer, destination, max_seconds, review=review)
    target = Path(destination)
    if not MIN_BYTES <= representation.size <= MAX_BYTES:
        return "size_limit"
    last_report = time.monotonic()
    deadline = last_report + max_seconds
    part = target.with_suffix(".part")
    offset = 0
    created = False
    try:
        if shutil.disk_usage(target.parent).free < representation.size + DISK_RESERVE:
            return "disk_limit"
        with requests.Session() as session, part.open("xb") as output:
            created = True
            previous = -1
            stalls = 0
            for _ in range(MAX_REQUESTS):
                if review:
                    stalls = stalls + 1 if previous == offset else 0
                    if stalls >= 3:
                        return "no_progress"
                    previous = offset
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "time_limit"
                start = offset
                end = min(start + SPAN_BYTES, representation.size) - 1
                try:
                    headers = range_headers(referer, offset, end, representation.etag)
                    with session.get(sanitize_url(url), headers=headers, stream=True, allow_redirects=False,
                                     timeout=(min(5, remaining), min(30 if review else 8, remaining))) as response:
                        if review and response.status_code == 429:
                            return "rate_limited"
                        if response.status_code in {408, 429, 500, 502, 503, 504}:
                            time.sleep(min(1, max(0, deadline - time.monotonic())))
                            continue
                        if not response_range(response, offset, end, representation):
                            return "range_or_validator_changed"
                        for chunk in response.iter_content(chunk_size=256 * 1024):
                            if time.monotonic() >= deadline:
                                return "time_limit"
                            if not chunk:
                                continue
                            if offset + len(chunk) > end + 1:
                                return "overlong_response"
                            output.write(chunk)
                            offset += len(chunk)
                            last_report = report_progress(last_report, offset, representation.size, review)
                except requests.RequestException:
                    # Incomplete ranges can resume. Recheck the final span if framing failed at EOF.
                    if offset == representation.size:
                        offset = start
                        output.seek(offset)
                        output.truncate()
                    time.sleep(min(1, max(0, deadline - time.monotonic())))
                    continue
                if offset == representation.size:
                    break
        if offset != representation.size:
            return "request_limit"
        part.replace(target)
        return "complete"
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
