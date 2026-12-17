"""Recover only a same-Reel, actor-provided original picture/audio pair."""
import json
import math
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import parse_qsl, urlsplit

import requests

from originals_policy import source_key
from media_utils import download_failure_reason, inspect_audio_file

MAX_VIDEO = 150 * 1024 * 1024
MAX_AUDIO = 8 * 1024 * 1024


def safe_cdn(url):
    if not isinstance(url, str) or len(url) > 8000 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (parts.scheme == "https" and parts.netloc == host
                and host.endswith(".cdninstagram.com") and not parts.fragment
                and bool(parts.path)
                and not any(k.casefold() in {"access_token","token","api_key","authorization","password"}
                            for k,v in parse_qsl(parts.query, keep_blank_values=True)))
    except ValueError:
        return False


def _original_audio(music):
    return (isinstance(music, dict) and music.get("uses_original_audio") is True
            and music.get("should_mute_audio") is False
            and str(music.get("artist_name", "")).casefold() == "footballiapp"
            and bool(re.fullmatch(r"[0-9]{1,32}", str(music.get("audio_id", "")))))


def capture(row, reel_url):
    """Bind the exact videoUrl and audioUrl from a single official actor result."""
    key = source_key(reel_url)
    picture, audio = row.get("videoUrl"), row.get("audioUrl")
    music = row.get("musicInfo")
    if (not key.startswith("instagram:") or key != f"instagram:{row.get('shortCode')}"
            or (row.get("url") and source_key(row["url"]) != key)
            or str(row.get("ownerUsername", "")).casefold() != "footballiapp"
            or not _original_audio(music) or not safe_cdn(picture) or not safe_cdn(audio)
            or picture == audio):
        return None
    return {"source_id": key, "video_url": picture, "audio_url": audio,
            "audio_id": str(music["audio_id"])}


def verified(candidate, url=None):
    pair = candidate.get("instagram_audio_pair")
    metadata = candidate.get("source_metadata") or {}
    music = metadata.get("musicInfo") if isinstance(metadata, dict) else None
    key = source_key(candidate.get("source_url") or candidate.get("url"))
    if (not isinstance(pair, dict) or set(pair) != {"source_id","video_url","audio_url","audio_id"}
            or candidate.get("source") != "instagram" or not key.startswith("instagram:")
            or not isinstance(metadata, dict) or str(metadata.get("ownerUsername", "")).casefold() != "footballiapp"
            or pair["source_id"] != key or pair["video_url"] != (url or candidate.get("mp4_url"))
            or not _original_audio(music) or str(music["audio_id"]) != pair["audio_id"]
            or not safe_cdn(pair["video_url"]) or not safe_cdn(pair["audio_url"])
            or pair["video_url"] == pair["audio_url"]):
        return None
    return pair


def download_track(url, destination, deadline, max_bytes, *, failure_report=None):
    if not safe_cdn(url) or deadline - time.monotonic() < 3:
        return False
    temporary = str(destination) + ".track"
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, stream=True, allow_redirects=False, timeout=(4,5),
                             headers={"Accept-Encoding":"identity"}) as response:
                if response.status_code != 200:
                    if failure_report is not None:
                        reason, refreshable = download_failure_reason(requests.HTTPError(response=response))
                        print(f"[WARN] Reel picture download: {reason}.")
                        failure_report.append(refreshable)
                    return False
                if response.headers.get("Content-Encoding","identity") != "identity":
                    return False
                declared = response.headers.get("Content-Length")
                if declared is not None and not 0 < int(declared) <= max_bytes:
                    return False
                count = 0
                with open(temporary, "wb") as dst:
                    for chunk in response.iter_content(chunk_size=128 * 1024):
                        if time.monotonic() >= deadline or count + len(chunk) > max_bytes:
                            return False
                        dst.write(chunk)
                        count += len(chunk)
                if count < 1024 or (declared is not None and count != int(declared)):
                    return False
        os.replace(temporary, destination)
        return True
    except (OSError, ValueError, requests.RequestException) as exc:
        if failure_report is not None:
            reason, refreshable = download_failure_reason(exc)
            print(f"[WARN] Reel picture download: {reason}.")
            failure_report.append(refreshable)
        return False
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def probe(path, deadline):
    remaining = deadline - time.monotonic()
    if remaining < 2:
        raise ValueError("probe budget")
    result = subprocess.run(["ffprobe","-v","error","-show_entries",
        "stream=codec_type,codec_name,width,height,duration,start_time:format=format_name,duration",
        "-of","json",path],capture_output=True,text=True,check=True,timeout=min(10,remaining))
    data = json.loads(result.stdout)
    if not isinstance(data.get("streams"),list) or not data["streams"]:
        raise ValueError("no streams")
    return data


def stream_seconds(stream):
    duration, start = float(stream["duration"]), float(stream["start_time"])
    if not math.isfinite(duration) or not math.isfinite(start) or duration <= 0:
        raise ValueError("invalid timing")
    return duration,start


def recover_picture(path, pair, deadline):
    """Preserve the picture bytes/streams and copy only the matching source audio.
    The original downloaded file stays untouched if any check fails.
    """
    try:
        picture = probe(path,deadline)
        streams = picture["streams"]
        if any(s.get("codec_type")=="audio" for s in streams):
            return "existing_audio"
        if len(streams)!=1 or streams[0].get("codec_type")!="video":
            return "invalid_picture"
        video = streams[0]
        duration,start = stream_seconds(video)
        if (not 0 < duration <= 180 or not video.get("height",0) >= video.get("width",0) > 0
                or not ("mp4" in picture.get("format",{}).get("format_name","")) or abs(start) > .25):
            return "unsupported_picture"
        if deadline - time.monotonic() < 30:
            return "audio_budget_deferred"
        with tempfile.TemporaryDirectory(prefix="ig-audio-",dir=os.path.dirname(os.path.abspath(path))) as tmp:
            audio = os.path.join(tmp,"audio.m4a")
            output = os.path.join(tmp,"mux.mp4")
            if not download_track(pair["audio_url"],audio,deadline-20,MAX_AUDIO):
                return "audio_download_failed"
            sound = probe(audio,deadline)
            audio_streams = sound["streams"]
            if len(audio_streams)!=1 or audio_streams[0].get("codec_type")!="audio" or audio_streams[0].get("codec_name")!="aac":
                return "unsupported_audio"
            aduration,astart=stream_seconds(audio_streams[0])
            tolerance=max(.20,min(1.0,.02*duration))
            if abs(aduration-duration)>tolerance or abs(astart-start)>.25:
                return "audio_timing_mismatch"
            remaining=deadline-time.monotonic()
            if remaining < 15:
                return "audio_budget_deferred"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-xerror","-i",path,"-i",audio,
                "-map","0:v:0","-map","1:a:0","-map_metadata","-1","-map_chapters","-1",
                "-c","copy","-fflags","+bitexact","-flags","+bitexact","-movflags","+faststart",
                "-f","mp4",output],capture_output=True,check=True,timeout=min(12,remaining-8))
            result=probe(output,deadline)
            videos=[s for s in result["streams"] if s.get("codec_type")=="video"]
            sounds=[s for s in result["streams"] if s.get("codec_type")=="audio"]
            if (len(videos)!=1 or len(sounds)!=1 or videos[0].get("width")!=video.get("width")
                    or videos[0].get("height")!=video.get("height") or abs(stream_seconds(videos[0])[0]-duration)>tolerance
                    or abs(stream_seconds(sounds[0])[0]-aduration)>tolerance):
                return "mux_validation_failed"
            if deadline-time.monotonic() < 12:
                return "audio_budget_deferred"
            issue,_=inspect_audio_file(output,deadline=deadline)
            if issue:
                return "mux_audio_unverified"
            # No generated input, transcoding, trim or substitution; exact
            # approval hashing happens after this deterministic stream copy.
            os.replace(output,path)
            return "muxed"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return "audio_recovery_failed"
