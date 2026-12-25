# media_utils.py
import os
import json
import subprocess
import time
import math
import re
import requests
from config import HEADERS
from ai_seo import sanitize_url


def inspect_audio_file(filepath, *, deadline=None):
    """Return an issue code (or None) and measured peak dBFS for decoded audio."""
    def timeout(limit):
        if deadline is None:
            return limit
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            raise ValueError("audio deadline reached")
        return min(limit, remaining)

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name", "-of", "json", filepath],
            capture_output=True, text=True, timeout=timeout(15), check=True,
        )
        data = json.loads(probe.stdout)
        streams = data.get("streams") if isinstance(data, dict) else None
        if not isinstance(streams, list):
            raise ValueError("invalid stream metadata")
        if not streams:
            print("[AUDIO-PROBE] no_audio_stream.")
            return "missing_audio", None
    except (OSError, subprocess.SubprocessError, ValueError):
        print("[AUDIO-PROBE] stream_probe_failed.")
        return "audio_probe_failed", None
    try:
        scan = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-xerror", "-i", filepath,
             "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout(30), check=True,
        )
        match = re.search(r"max_volume:\s+(-?\d+(?:\.\d+)?)\s+dB", scan.stderr)
        samples = re.findall(r"n_samples:\s*(\d+)", scan.stderr)
        if not match or (samples and not any(int(count) > 0 for count in samples)):
            print("[AUDIO-PROBE] decoded_signal_unavailable.")
            return "audio_probe_failed", None
        peak = float(match.group(1))
        if peak < -65:
            print("[AUDIO-PROBE] decoded_audio_silent.")
            return "silent_audio", peak
        return None, peak
    except (OSError, subprocess.SubprocessError, ValueError):
        print("[AUDIO-PROBE] audio_decode_failed.")
        return "audio_probe_failed", None


def inspect_video_file(filepath):
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,duration",
            "-show_entries", "format=duration",
            "-of", "json",
            filepath
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=True)
        data = json.loads(res.stdout)
        streams = data.get("streams", [{}])
        width = int(streams[0].get("width", 0))
        height = int(streams[0].get("height", 0))
        dur_str = streams[0].get("duration") or data.get("format", {}).get("duration") or "0"
        duration = float(dur_str)
        if width <= 0 or height <= 0 or not math.isfinite(duration) or duration <= 0:
            raise ValueError("Missing or invalid video dimensions/duration")
        return width, height, duration
    except Exception as e:
        print(f"[WARN] ffprobe error: {e}")
        return 0, 0, 0.0


def enhance_short_to_1080p(input_path, width, height):
    """Upscales low-res vertical Shorts to crisp 1080x1920 Full HD"""
    if width >= 1080 or height >= 1920:
        print(f"[QUALITY] Short is already Full HD ({width}x{height}).")
        return input_path

    enhanced_path = input_path.replace(".mp4", "_1080p.mp4")
    print(f"[QUALITY] Enhancing Short from {width}x{height} to 1080x1920 Full HD (Lanczos + Unsharp)...")
    vf_filter = (
        "scale=1080:1920:flags=lanczos:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        "unsharp=3:3:0.6:3:3:0.0"
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", input_path,
        "-vf", vf_filter,
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "18",
        "-b:v", "4500k",
        "-maxrate", "5500k",
        "-bufsize", "9000k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-movflags", "+faststart",
        enhanced_path
    ]
    try:
        res = subprocess.run(cmd, timeout=180)
        if res.returncode == 0 and os.path.exists(enhanced_path) and os.path.getsize(enhanced_path) > 50_000:
            os.replace(enhanced_path, input_path)
            print("[QUALITY] Successfully upgraded Short to 1080x1920 Full HD.")
    except Exception as e:
        print(f"[WARN] Enhancement skipped ({e}), using original file.")
        if os.path.exists(enhanced_path):
            os.remove(enhanced_path)
    return input_path


def download_failure_reason(exc):
    """Return a fixed diagnostic and whether a fresh rendition could help."""
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        status = response.status_code if response is not None else None
        retry_after = response is not None and bool(response.headers.get("Retry-After"))
        return (f"HTTP {status}" if isinstance(status, int) else "HTTP error",
                status in {408, 500, 502, 503, 504} and not retry_after)
    if isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
        return "TLS or proxy failure", False
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "connection or transfer timed out", True
    if isinstance(exc, requests.exceptions.ChunkedEncodingError):
        return "transfer interrupted", True
    if isinstance(exc, requests.ConnectionError):
        return "connection failed", True
    return "media download failed", False


class SlowReviewTransfer(Exception):
    """Leave this exact file to the existing long review worker."""


def download_file(url, dest_path, min_bytes=3_000, *, referer=None, max_seconds=180,
                  max_bytes=None, failure_report=None, review_size_range=None):
    clean_u = sanitize_url(url)
    if not clean_u:
        return False
    partial_path = dest_path + ".part"
    size = received = 0
    try:
        started = time.monotonic()
        headers = {**HEADERS, "Referer": requests.utils.requote_uri(referer)} if referer else HEADERS
        with requests.get(clean_u, headers=headers, stream=True,
                          timeout=(min(10, max_seconds), min(30, max_seconds))) as r:
            r.raise_for_status()
            if review_size_range and r.status_code == 200 and not r.history and not r.headers.get("Content-Range"):
                length = r.headers.get("Content-Length", "")
                if (r.headers.get("Content-Encoding", "identity").lower() == "identity"
                        and re.fullmatch(r"[0-9]{1,15}", length)
                        and review_size_range[0] <= int(length) <= review_size_range[1]):
                    size = int(length)
            with open(partial_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if time.monotonic() - started > max_seconds:
                        raise TimeoutError("Download time budget exceeded")
                    if chunk:
                        if max_bytes is not None and f.tell() + len(chunk) > max_bytes:
                            print("[WARN] Media download exceeded the byte limit.")
                            return False
                        f.write(chunk)
                        received = f.tell()
                        # Scheduling hint only. No partial bytes survive this transfer.
                        if size:
                            elapsed = time.monotonic() - started
                            if (elapsed >= 20 and received < size / 3
                                    and size * elapsed > 1.2 * max_seconds * received):
                                raise SlowReviewTransfer
        if os.path.getsize(partial_path) <= min_bytes:
            return False
        os.replace(partial_path, dest_path)
        return True
    except SlowReviewTransfer:
        raise
    except Exception as exc:
        reason, refreshable = download_failure_reason(exc)
        # A verified identity response with actual progress need not waste another
        # short attempt. Header failures, redirects, refusal and throttling retain
        # ordinary backoff; the independent long worker verifies the full bytes.
        if size and 0 < received < size and refreshable:
            raise SlowReviewTransfer from exc
        print(f"[WARN] Media download: {reason}.")
        if failure_report is not None:
            failure_report.append(refreshable)
        return False
    finally:
        if os.path.exists(partial_path):
            os.remove(partial_path)


def prepare_clean_thumbnail(video_path, thumb_url, output_thumb_path, duration=120.0, *, measurement=None):
    """
    1. Downloads the official Footballi match poster.
    2. Upscales to 1280x720 HD using Lanczos, polishes colors and sharpens edges cleanly.
    3. ZERO artificial text, ZERO duplicate watermarks. 100% Free.
    """
    raw_thumb = output_thumb_path.replace(".jpg", "_raw.jpg")
    # Never reuse a previous candidate's poster after an FFmpeg failure.
    for stale in (raw_thumb, output_thumb_path):
        if os.path.exists(stale):
            os.remove(stale)

    vf_enhance = (
        "scale=1280:720:flags=lanczos:force_original_aspect_ratio=increase,"
        "crop=1280:720,"
        "eq=contrast=1.07:saturation=1.12:brightness=0.01,"
        "unsharp=5:5:0.85:3:3:0.0"
    )

    if thumb_url and download_file(thumb_url, raw_thumb, min_bytes=3_000):
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", raw_thumb, "-vf", vf_enhance, "-frames:v", "1", "-q:v", "2", output_thumb_path]
        result = subprocess.run(cmd, timeout=30)
        if os.path.exists(raw_thumb):
            os.remove(raw_thumb)
        if result.returncode == 0 and os.path.exists(output_thumb_path) and 8_000 < os.path.getsize(output_thumb_path) < 2_000_000:
            if measurement is not None:
                measurement["attempted_source"] = "official_poster"
            print("[THUMBNAIL] Official Footballi poster polished to 1280x720 HD.")
            return output_thumb_path

    if os.path.exists(raw_thumb):
        os.remove(raw_thumb)

    # Fall back to a video frame when the official poster cannot be prepared.
    if video_path and os.path.exists(video_path):
        seek_sec = max(5.0, min(duration * 0.25, 45.0))
        cmd_frame = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", str(seek_sec),
            "-i", video_path,
            "-vf", f"thumbnail=25,{vf_enhance}",
            "-frames:v", "1",
            "-q:v", "2",
            output_thumb_path
        ]
        result = subprocess.run(cmd_frame, timeout=35)
        if result.returncode == 0 and os.path.exists(output_thumb_path) and 8_000 < os.path.getsize(output_thumb_path) < 2_000_000:
            if measurement is not None:
                measurement["attempted_source"] = "video_frame"
            print("[THUMBNAIL] Frame extracted from the uploaded video.")
            return output_thumb_path

    return None
