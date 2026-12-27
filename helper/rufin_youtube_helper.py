#!/usr/bin/env python3
"""Local helper for the Rufin YouTube plugin.

The Rufin plugin sandbox cannot run yt-dlp or read tags from arbitrary files, so this small
local server does both:

  POST /tags              read the `video` tag of the given local file URIs
  POST /rescan            read the tags again for every file the helper already knows
  GET  /videos            videos and file URIs discovered by the last tag scan
  GET  /prepare?id=&q=    resolve (or download and merge) a video before playback
  POST /prepare/start     start the same preparation in the background
  GET  /status?id=&q=     whether that preparation is ready, still working, or failed
  GET  /stream?id=&q=     proxy the video with HTTP Range support
  GET  /health            whether the helper and yt-dlp are ready

It listens on 127.0.0.1 only. Run it on the same machine as Rufin:

    python3 helper/rufin_youtube_helper.py

It uses the normal `yt-dlp` configuration (cookies, JS runtime, PO token providers) of the
user running it.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import mutagen
except Exception:  # pragma: no cover - reported at runtime
    mutagen = None

VERSION = "0.2.0"
CACHE_VERSION = 1
QUALITIES = ("best", "single", "1080", "720", "480", "360")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# YouTube links found in a file's `video` tag.
YOUTUBE_PATTERNS = (
    re.compile(r"youtu\.be/([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", re.IGNORECASE),
    re.compile(
        r"(?:[A-Za-z0-9-]+\.)*youtube(?:-nocookie)?\.com/"
        r"(?:watch\?(?:[^\s#]*?&)?v=|shorts/|embed/|live/|v/)"
        r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    ),
    re.compile(r"^([A-Za-z0-9_-]{11})$"),
)


class HelperError(Exception):
    """An error whose message is safe and useful to show to the plugin."""


def log(message: str) -> None:
    print(f"[rufin-youtube-helper] {message}", file=sys.stderr, flush=True)


def extract_youtube_id(value: str) -> str | None:
    seen = set()
    text = value.strip()
    for _ in range(4):
        if not text or text in seen:
            break
        seen.add(text)
        for pattern in YOUTUBE_PATTERNS:
            match = pattern.search(text)
            if match:
                candidate = match.group(1)
                if VIDEO_ID_RE.match(candidate):
                    return candidate
        # Some tags hold a percent-encoded or HTML-escaped URL.
        decoded = urllib.parse.unquote(text.replace("&amp;", "&"))
        if decoded == text:
            break
        text = decoded
    return None


def file_uri_to_path(uri: str) -> str:
    if uri.startswith("file://"):
        parsed = urllib.parse.urlparse(uri)
        return urllib.parse.unquote(parsed.path)
    return uri


def tag_texts(value: Any):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from tag_texts(item)
    elif isinstance(value, (bytes, bytearray, memoryview)):
        yield bytes(value).decode("utf-8", "replace")
    elif hasattr(value, "text"):
        for item in value.text:
            yield str(item)
    else:
        yield str(value)


def read_file_tags(path: str) -> dict[str, Any]:
    """Read the tags Rufin's plugin needs from one audio file."""
    if mutagen is None:
        raise HelperError(
            "Python module 'mutagen' is not installed; run: python3 -m pip install mutagen"
        )
    try:
        audio = mutagen.File(path)
    except Exception as error:
        raise HelperError(f"could not read tags: {error}") from error
    if audio is None:
        return {
            "video": None,
            "title": "",
            "artist": "",
            "album": "",
            "duration": 0.0,
        }

    video = None
    wanted = {
        "title": "",
        "artist": "",
        "album": "",
    }
    tags = getattr(audio, "tags", None)
    if tags is not None:
        for key in tags.keys():
            name = str(key)
            last = name.rsplit(":", 1)[-1].strip().lower()
            try:
                values = list(tag_texts(tags[key]))
            except Exception:
                continue
            if last == "video":
                if video is None:
                    for text in values:
                        found = extract_youtube_id(text)
                        if found:
                            video = found
                            break
            elif last in ("title", "tit2", "©nam") and not wanted["title"]:
                wanted["title"] = next((v.strip() for v in values if v.strip()), "")
            elif last in ("artist", "tpe1", "©art") and not wanted["artist"]:
                wanted["artist"] = next((v.strip() for v in values if v.strip()), "")
            elif last in ("album", "talb", "©alb") and not wanted["album"]:
                wanted["album"] = next((v.strip() for v in values if v.strip()), "")

    duration = 0.0
    info = getattr(audio, "info", None)
    length = getattr(info, "length", None)
    if isinstance(length, (int, float)) and math.isfinite(length) and length > 0:
        duration = round(float(length), 3)

    return {
        "video": video,
        "title": wanted["title"],
        "artist": wanted["artist"],
        "album": wanted["album"],
        "duration": duration,
    }


def parse_expiry(url: str) -> float:
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        for key in ("expire", "expires"):
            values = query.get(key)
            if values:
                return max(time.time() + 30.0, float(values[0]))
    except Exception:
        pass
    return time.time() + 1800.0


def video_index(files: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per YouTube video ID, in a stable order."""
    videos: dict[str, dict[str, Any]] = {}
    for uri in sorted(files.keys()):
        entry = files[uri]
        video_id = entry.get("video")
        if not isinstance(video_id, str) or not VIDEO_ID_RE.match(video_id):
            continue
        existing = videos.get(video_id)
        if existing is None:
            videos[video_id] = {
                "id": video_id,
                "title": entry.get("title") or "",
                "artist": entry.get("artist") or "",
                "album": entry.get("album") or "",
                "duration": entry.get("duration") or 0.0,
            }
            continue
        # Prefer a file that filled in metadata the first one lacked.
        for field in ("title", "artist", "album"):
            if not existing[field] and entry.get(field):
                existing[field] = entry[field]
        if not existing["duration"] and entry.get("duration"):
            existing["duration"] = entry["duration"]
    return [videos[key] for key in sorted(videos.keys())]


class State:
    def __init__(self, cache_dir: Path, yt_dlp: str, yt_dlp_timeout: float) -> None:
        self.cache_dir = cache_dir
        self.merged_dir = cache_dir / "merged"
        self.tags_file = cache_dir / "tags.json"
        self.yt_dlp = yt_dlp
        self.yt_dlp_timeout = yt_dlp_timeout
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.merged_dir.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()
        self.files: dict[str, dict[str, Any]] = {}
        self.videos: list[dict[str, Any]] = []
        self.prepared: dict[tuple[str, str], dict[str, Any]] = {}
        self.prepare_locks: dict[tuple[str, str], threading.Lock] = {}
        self.pending: set[tuple[str, str]] = set()
        self.errors: dict[tuple[str, str], str] = {}
        self.load_cache()

    def load_cache(self) -> None:
        try:
            data = json.loads(self.tags_file.read_text(encoding="utf-8"))
            files = data.get("files")
            if isinstance(files, dict):
                self.files = {
                    str(uri): entry
                    for uri, entry in files.items()
                    if isinstance(entry, dict)
                }
        except FileNotFoundError:
            pass
        except Exception as error:
            log(f"could not read tag cache: {error}")
        self.videos = video_index(self.files)

    def save_cache(self, files: dict[str, dict[str, Any]]) -> None:
        payload = {"version": CACHE_VERSION, "files": files}
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(
                prefix="tags-", suffix=".json", dir=str(self.cache_dir)
            )
            with os.fdopen(handle, "w", encoding="utf-8") as output:
                json.dump(payload, output, ensure_ascii=False, separators=(",", ":"))
            os.replace(temporary, self.tags_file)
        except Exception as error:
            log(f"could not save tag cache: {error}")

    def scan_tags(self, uris: list[str]) -> dict[str, Any]:
        if mutagen is None:
            raise HelperError(
                "Python module 'mutagen' is not installed; run: python3 -m pip install mutagen"
            )
        unique: list[str] = []
        seen = set()
        for uri in uris:
            if isinstance(uri, str) and uri and uri not in seen:
                seen.add(uri)
                unique.append(uri)

        with self.lock:
            previous = self.files
            old_videos_json = json.dumps(self.videos, sort_keys=True)
            scanned: dict[str, dict[str, Any]] = {}
            parsed = 0
            for uri in unique:
                path = file_uri_to_path(uri)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                cached = previous.get(uri)
                if (
                    cached is not None
                    and cached.get("version") == CACHE_VERSION
                    and cached.get("mtime_ns") == stat.st_mtime_ns
                    and cached.get("size") == stat.st_size
                ):
                    scanned[uri] = cached
                    continue
                try:
                    entry = read_file_tags(path)
                except Exception as error:
                    log(f"tag read failed for {path}: {error}")
                    entry = {
                        "video": None,
                        "title": "",
                        "artist": "",
                        "album": "",
                        "duration": 0.0,
                    }
                entry["mtime_ns"] = stat.st_mtime_ns
                entry["size"] = stat.st_size
                entry["version"] = CACHE_VERSION
                scanned[uri] = entry
                parsed += 1

            videos = video_index(scanned)
            files_with_video = {
                uri: entry["video"]
                for uri, entry in scanned.items()
                if isinstance(entry.get("video"), str) and entry["video"]
            }
            changed = json.dumps(videos, sort_keys=True) != old_videos_json
            self.files = scanned
            self.videos = videos
            self.save_cache(scanned)
            log(
                f"scanned {len(scanned)} files ({parsed} parsed), "
                f"{len(files_with_video)} tagged, {len(videos)} videos"
            )
            return {
                "ok": True,
                "changed": changed,
                "files": files_with_video,
                "videos": videos,
                "scanned": len(scanned),
            }

    def list_videos(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.videos)

    def tagged_files(self) -> dict[str, str]:
        """The cached file URI -> YouTube video ID map for every file with a video tag."""
        with self.lock:
            return {
                uri: entry["video"]
                for uri, entry in self.files.items()
                if isinstance(entry.get("video"), str) and entry["video"]
            }

    def rescan_known(self) -> dict[str, Any]:
        """Reads the tags again for every file the helper read before."""
        with self.lock:
            uris = list(self.files.keys())
        return self.scan_tags(uris)

    def run_yt_dlp(self, arguments: list[str], timeout: float) -> str:
        command = [self.yt_dlp, *arguments]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as error:
            raise HelperError(
                f"yt-dlp was not found at '{self.yt_dlp}'; install it or pass --yt-dlp"
            ) from error
        except subprocess.TimeoutExpired as error:
            raise HelperError("yt-dlp took too long") from error
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            detail = " / ".join(detail.splitlines()[-3:])[:500]
            raise HelperError(f"yt-dlp failed: {detail or 'unknown error'}")
        return completed.stdout

    def resolve_best(self, video_id: str) -> dict[str, Any] | None:
        stdout = self.run_yt_dlp(
            [
                "--no-playlist",
                "--no-warnings",
                "-J",
                f"https://www.youtube.com/watch?v={video_id}",
            ],
            self.yt_dlp_timeout,
        )
        try:
            info = json.loads(stdout)
        except json.JSONDecodeError:
            start = stdout.find("{")
            if start < 0:
                raise HelperError("yt-dlp did not return video information")
            try:
                info = json.loads(stdout[start:])
            except json.JSONDecodeError as error:
                raise HelperError("yt-dlp returned unreadable information") from error

        formats = info.get("formats") or []
        candidates: list[tuple[tuple[float, float, float, int], dict[str, Any]]] = []
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            url = fmt.get("url")
            if not isinstance(url, str) or not url:
                continue
            if fmt.get("vcodec") in (None, "none") or fmt.get("acodec") in (None, "none"):
                continue
            protocol = str(fmt.get("protocol") or "")
            if not protocol.startswith("http"):
                continue
            height = float(fmt.get("height") or 0)
            fps = float(fmt.get("fps") or 0)
            tbr = float(fmt.get("tbr") or fmt.get("bitrate") or 0)
            mp4 = 1 if fmt.get("ext") == "mp4" else 0
            candidates.append(((height, fps, tbr, mp4), fmt))
        if not candidates:
            return None
        _, chosen = max(candidates, key=lambda item: item[0])
        url = str(chosen["url"])
        headers = info.get("http_headers")
        if not isinstance(headers, dict):
            headers = {}
        headers = {str(key): str(value) for key, value in headers.items()}
        return {
            "kind": "muxed",
            "url": url,
            "headers": headers,
            "expires_at": parse_expiry(url),
        }

    def prepare_merge(self, video_id: str, quality: str) -> dict[str, Any]:
        existing = self.find_merged(video_id, quality)
        if existing is not None:
            return {"kind": "file", "path": str(existing)}

        if quality == "best":
            height_clause = ""
            description = "best available"
        else:
            height = int(quality)
            height_clause = f"[height<={height}]"
            description = f"up to {quality}p"
        output_template = str(self.merged_dir / f"{video_id}-{quality}.%(ext)s")
        # bestvideo picks the highest resolution/fps/quality video YouTube offers at all;
        # bestaudio picks its best audio. mp4 is preferred when the codecs fit, else mkv.
        selector = f"bestvideo{height_clause}+bestaudio/best{height_clause}/best"
        log(f"downloading {video_id} ({description}; first play, cached afterwards)")
        self.run_yt_dlp(
            [
                "--no-playlist",
                "--no-warnings",
                "--no-progress",
                "--merge-output-format",
                "mp4/mkv",
                "-f",
                selector,
                "-o",
                output_template,
                f"https://www.youtube.com/watch?v={video_id}",
            ],
            max(self.yt_dlp_timeout, 1800.0),
        )
        path = self.find_merged(video_id, quality)
        if path is None:
            raise HelperError("yt-dlp finished without writing the merged video")
        return {"kind": "file", "path": str(path)}

    def find_merged(self, video_id: str, quality: str) -> Path | None:
        candidates: list[Path] = []
        try:
            for path in self.merged_dir.glob(f"{video_id}-{quality}.*"):
                if path.suffix in (".part", ".ytdl"):
                    continue
                try:
                    if path.is_file() and path.stat().st_size > 0:
                        candidates.append(path)
                except OSError:
                    continue
        except OSError:
            return None
        if not candidates:
            return None
        candidates.sort(key=lambda path: (0 if path.suffix == ".mp4" else 1, path.name))
        return candidates[0]

    def ensure(self, video_id: str, quality: str, force: bool = False) -> dict[str, Any]:
        key = (video_id, quality)
        with self.lock:
            lock = self.prepare_locks.setdefault(key, threading.Lock())
        with lock:
            record = self.prepared.get(key)
            if not force and record is not None and self.usable(record):
                return record
            log(f"preparing {video_id} ({quality})")
            if quality == "single":
                record = self.resolve_best(video_id)
                if record is None:
                    log(f"{video_id} has no single-file format; downloading and merging")
                    record = self.prepare_merge(video_id, "best")
            else:
                record = self.prepare_merge(video_id, quality)
            with self.lock:
                self.prepared[key] = record
                self.errors.pop(key, None)
            return record

    def start_prepare(self, video_id: str, quality: str) -> dict[str, Any]:
        """Starts preparing a video in the background, or says it is already ready."""
        key = (video_id, quality)
        with self.lock:
            record = self.prepared.get(key)
            if record is not None and self.usable(record):
                self.errors.pop(key, None)
                return {"ok": True, "ready": True}
            self.errors.pop(key, None)
            if key in self.pending:
                return {"ok": True, "ready": False}
            self.pending.add(key)

        def work() -> None:
            try:
                self.ensure(video_id, quality)
                with self.lock:
                    self.errors.pop(key, None)
            except Exception as error:
                with self.lock:
                    self.errors[key] = str(error)
                log(f"preparing {video_id} ({quality}) failed: {error}")
            finally:
                with self.lock:
                    self.pending.discard(key)

        threading.Thread(
            target=work,
            name=f"prepare-{video_id}-{quality}",
            daemon=True,
        ).start()
        return {"ok": True, "ready": False}

    def prepare_status(self, video_id: str, quality: str) -> dict[str, Any]:
        key = (video_id, quality)
        with self.lock:
            record = self.prepared.get(key)
            if record is not None and self.usable(record):
                self.errors.pop(key, None)
                return {"ok": True, "ready": True}
            error = self.errors.get(key)
            if error:
                return {"ok": False, "ready": False, "error": error}
            return {"ok": True, "ready": False, "pending": key in self.pending}

    def usable(self, record: dict[str, Any]) -> bool:
        if record.get("kind") == "muxed":
            return float(record.get("expires_at") or 0) > time.time() + 20.0
        if record.get("kind") == "file":
            path = record.get("path")
            try:
                return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0
            except OSError:
                return False
        return False

    def invalidate(self, video_id: str, quality: str) -> None:
        with self.lock:
            self.prepared.pop((video_id, quality), None)


def json_response(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if handler.command != "HEAD":
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def content_type_for(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return {
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".webm": "video/webm",
        ".mkv": "video/x-matroska",
        ".mov": "video/quicktime",
    }.get(suffix, "application/octet-stream")


def parse_range(header: str | None, size: int) -> tuple[int, int] | None | str:
    if not header:
        return None
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_text, end_text = spec.split("-", 1)
    try:
        if start_text == "":
            if not end_text:
                return None
            suffix = int(end_text)
            if suffix <= 0:
                return "invalid"
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or start > end:
        return "invalid"
    return start, min(end, size - 1)


def serve_file(handler: BaseHTTPRequestHandler, record: dict[str, Any]) -> None:
    path = str(record.get("path") or "")
    try:
        size = os.path.getsize(path)
        file_handle = open(path, "rb")
    except OSError:
        json_response(handler, 502, {"error": "the cached video is gone; press play again"})
        return
    with file_handle:
        requested = parse_range(handler.headers.get("Range"), size)
        if requested == "invalid":
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return
        if isinstance(requested, tuple):
            start, end = requested
            status = 206
        else:
            start, end = 0, size - 1
            status = 200
        length = end - start + 1
        handler.send_response(status)
        handler.send_header("Content-Type", content_type_for(path))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        if status == 206:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        try:
            file_handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = file_handle.read(min(65536, remaining))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def open_upstream(
    url: str, headers: dict[str, str], range_header: str | None
) -> Any:
    forwarded: dict[str, str] = {}
    skipped = {
        "host",
        "accept-encoding",
        "connection",
        "content-length",
        "transfer-encoding",
        "range",
    }
    for key, value in headers.items():
        if key.lower() not in skipped:
            forwarded[key] = value
    if range_header:
        forwarded["Range"] = range_header
    request = urllib.request.Request(url, headers=forwarded, method="GET")
    return urllib.request.urlopen(request, timeout=60)


def proxy_muxed(
    handler: BaseHTTPRequestHandler,
    state: State,
    video_id: str,
    quality: str,
    record: dict[str, Any],
) -> None:
    url = str(record.get("url") or "")
    headers = record.get("headers")
    if not isinstance(headers, dict):
        headers = {}
    range_header = handler.headers.get("Range")
    try:
        upstream = open_upstream(url, headers, range_header)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403, 410):
            # Expired or rejected URL: resolve once more and retry.
            state.invalidate(video_id, quality)
            try:
                record = state.ensure(video_id, quality, force=True)
            except HelperError as again:
                json_response(handler, 502, {"error": str(again)})
                return
            if record.get("kind") == "file":
                serve_file(handler, record)
                return
            try:
                upstream = open_upstream(
                    str(record.get("url") or ""),
                    record.get("headers") if isinstance(record.get("headers"), dict) else {},
                    range_header,
                )
            except Exception as again:
                json_response(handler, 502, {"error": f"YouTube refused the stream: {again}"})
                return
        else:
            json_response(handler, 502, {"error": f"YouTube answered HTTP {error.code}"})
            return
    except Exception as error:
        json_response(handler, 502, {"error": f"could not reach YouTube: {error}"})
        return

    with upstream:
        status = getattr(upstream, "status", 200) or 200
        handler.send_response(status)
        passed = (
            "Content-Type",
            "Content-Length",
            "Content-Range",
            "Accept-Ranges",
            "Last-Modified",
            "ETag",
        )
        for name in passed:
            value = upstream.headers.get(name)
            if value:
                handler.send_header(name, value)
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"rufin-youtube-helper/{VERSION}"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        # Streaming makes many Range requests; only log the notable ones.
        if self.path.startswith("/stream"):
            return
        log(f"{self.address_string()} {format % args}")

    @property
    def state(self) -> State:
        return self.server.state  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        self.route()

    def do_HEAD(self) -> None:
        self.route()

    def do_POST(self) -> None:
        self.route()

    def route(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/health" and self.command in ("GET", "HEAD"):
                videos = self.state.list_videos()
                json_response(
                    self,
                    200,
                    {
                        "ok": True,
                        "version": VERSION,
                        "yt_dlp": self.state.yt_dlp,
                        "mutagen": mutagen is not None,
                        "videos": len(videos),
                    },
                )
                return
            if path == "/videos" and self.command in ("GET", "HEAD"):
                json_response(
                    self,
                    200,
                    {
                        "videos": self.state.list_videos(),
                        "files": self.state.tagged_files(),
                    },
                )
                return
            if path == "/tags" and self.command == "POST":
                body = self.read_json()
                files = body.get("files") if isinstance(body, dict) else None
                if not isinstance(files, list):
                    json_response(self, 400, {"error": "expected { \"files\": [...] }"})
                    return
                json_response(self, 200, self.state.scan_tags(files))
                return
            if path == "/rescan" and self.command == "POST":
                # The body is empty or ignored: the helper rescans the files it already knows.
                json_response(self, 200, self.state.rescan_known())
                return
            if path == "/prepare" and self.command in ("GET", "HEAD"):
                video_id, quality = self.video_params(params)
                record = self.state.ensure(video_id, quality)
                json_response(
                    self,
                    200,
                    {
                        "ok": True,
                        "kind": record.get("kind"),
                        "stream": "/stream?"
                        + urllib.parse.urlencode({"id": video_id, "q": quality}),
                    },
                )
                return
            if path == "/prepare/start" and self.command == "POST":
                video_id, quality = self.video_params(params)
                json_response(self, 200, self.state.start_prepare(video_id, quality))
                return
            if path == "/status" and self.command in ("GET", "HEAD"):
                video_id, quality = self.video_params(params)
                json_response(self, 200, self.state.prepare_status(video_id, quality))
                return
            if path == "/stream" and self.command in ("GET", "HEAD"):
                video_id, quality = self.video_params(params)
                record = self.state.ensure(video_id, quality)
                if record.get("kind") == "file":
                    serve_file(self, record)
                else:
                    proxy_muxed(self, self.state, video_id, quality, record)
                return
            json_response(self, 404, {"error": "there is no such endpoint"})
        except HelperError as error:
            json_response(self, 502, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:  # keep the helper alive on unexpected failures
            log(f"request failed: {error}")
            try:
                json_response(self, 500, {"error": str(error)})
            except Exception:
                pass

    def read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise HelperError("invalid Content-Length")
        if length < 0 or length > 20 * 1024 * 1024:
            raise HelperError("request body is too large")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as error:
            raise HelperError(f"invalid JSON body: {error}") from error

    def video_params(self, params: dict[str, list[str]]) -> tuple[str, str]:
        video_id = (params.get("id") or [""])[0]
        if not VIDEO_ID_RE.match(video_id):
            raise HelperError("id is not a YouTube video ID")
        quality = (params.get("q") or ["best"])[0]
        if quality not in QUALITIES:
            raise HelperError(f"quality must be one of {', '.join(QUALITIES)}")
        return video_id, quality


def default_yt_dlp() -> str:
    found = shutil.which("yt-dlp")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "yt-dlp"
    if local.is_file():
        return str(local)
    return "yt-dlp"


def main() -> int:
    cache_default = (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "rufin-youtube-helper"
    )
    parser = argparse.ArgumentParser(
        description="Local tag reader and yt-dlp stream resolver for the Rufin YouTube plugin."
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    parser.add_argument("--cache-dir", default=str(cache_default), help="where tags and merged videos are kept")
    parser.add_argument("--yt-dlp", default=os.environ.get("RUFIN_YT_DLP") or default_yt_dlp(), help="yt-dlp executable")
    parser.add_argument("--yt-dlp-timeout", type=float, default=180.0, help="seconds to wait for metadata extraction")
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log("warning: the helper is meant to listen on localhost only")

    state = State(Path(args.cache_dir), args.yt_dlp, args.yt_dlp_timeout)
    if mutagen is None:
        log("warning: Python module 'mutagen' is missing; the plugin cannot read video tags until it is installed")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.state = state  # type: ignore[attr-defined]
    try:
        log(f"listening on http://{args.host}:{args.port} (cache: {args.cache_dir})")
        log(f"using yt-dlp: {args.yt_dlp}; {len(state.videos)} videos in the tag cache")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
