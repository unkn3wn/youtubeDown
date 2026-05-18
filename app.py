#!/usr/bin/env python3
import json
import mimetypes
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOADS_DIR = BASE_DIR / "downloads"
BUNDLES_DIR = BASE_DIR / "bundles"
DB_PATH = BASE_DIR / "app.db"

HOST = os.environ.get("YOUTUBE_TOOL_HOST", "localhost").strip() or "localhost"
try:
    PORT = int(os.environ.get("YOUTUBE_TOOL_PORT", "8000"))
except Exception:
    PORT = 8000

MAX_CHANNEL_RESULTS = 50
DEFAULT_CMD_TIMEOUT = 45
VIDEO_QUALITY_CHOICES = {"best", "2160", "1440", "1080", "720", "480", "360"}
MAX_DOWNLOAD_JOBS = 120
JOB_LOG_LINES_MAX = 200
BUNDLE_KEEP_LATEST = 2
APP_BOOT_ID = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

DOWNLOAD_JOBS = {}
DOWNLOAD_JOBS_LOCK = threading.Lock()
JOB_PROCS = {}
JOB_CANCEL_REQUESTED = set()

DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
BUNDLES_DIR.mkdir(parents=True, exist_ok=True)


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def _db_conn():
    return sqlite3.connect(DB_PATH, factory=_ClosingConnection)


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _log_warning(message):
    print(f"[warn] {message}", file=sys.stderr, flush=True)


def _security_headers():
    return {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Content-Security-Policy": (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' data: https:; "
            "frame-src https://www.youtube.com https://www.youtube-nocookie.com; "
            "connect-src 'self'; "
            "base-uri 'self'; form-action 'self'"
        ),
    }


def _init_db():
    with _db_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        row = conn.execute("SELECT id FROM queue_state WHERE id = 1").fetchone()
        if not row:
            conn.execute("INSERT INTO queue_state (id, payload, updated_at) VALUES (1, ?, ?)", ("[]", _utc_now_iso()))


def json_response(handler, payload, status=HTTPStatus.OK, headers=None):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in {**_security_headers(), **(headers or {})}.items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


def text_response(handler, text, status=HTTPStatus.OK):
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in _security_headers().items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


def parse_json_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    raw = handler.rfile.read(length) if length > 0 else b"{}"
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return None


def run_cmd(args, timeout=DEFAULT_CMD_TIMEOUT):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def has_yt_dlp():
    return shutil.which("yt-dlp") is not None


def has_ffmpeg():
    return shutil.which("ffmpeg") is not None


def _tool_version(cmd, timeout=15):
    rc, out, err = run_cmd(cmd, timeout=timeout)
    if rc != 0:
        return ""
    return (out or err or "").strip().splitlines()[0].strip()


def normalize_youtube_url(url):
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"}:
        return ""
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
        return ""

    clean_query = {}
    query = parse_qs(parsed.query or "")
    if host == "youtu.be":
        video_id = (parsed.path or "").strip("/").split("/")[0]
        if video_id:
            clean_query["v"] = video_id
        host = "youtube.com"
        path = "/watch"
    else:
        path = parsed.path or "/"
        if "v" in query and query["v"]:
            clean_query["v"] = query["v"][0]
        if "list" in query and query["list"]:
            clean_query["list"] = query["list"][0]

    if host in {"m.youtube.com", "music.youtube.com"}:
        host = "youtube.com"

    rebuilt = f"https://{host}{path}"
    query_str = urlencode(clean_query)
    return f"{rebuilt}?{query_str}" if query_str else rebuilt


def is_youtube_video_url(url):
    normalized = normalize_youtube_url(url)
    if not normalized:
        return False
    parsed = urlparse(normalized)
    query = parse_qs(parsed.query or "")
    if parsed.path == "/watch":
        return bool((query.get("v") or [""])[0].strip())
    parts = [p for p in (parsed.path or "").split("/") if p]
    return len(parts) >= 2 and parts[0] in {"embed", "shorts", "live"}


def is_youtube_collection_url(url):
    normalized = normalize_youtube_url(url)
    if not normalized:
        return False
    parsed = urlparse(normalized)
    query = parse_qs(parsed.query or "")
    if (query.get("list") or [""])[0].strip():
        return True
    return (parsed.path or "").startswith(("/@", "/channel/", "/user/", "/c/", "/playlist", "/feed/"))


def _norm_tokens(text):
    return [t for t in re.split(r"[^a-z0-9]+", str(text or "").lower()) if t]


def _score_youtube_candidate(entry, expected_title="", expected_artist=""):
    title = str((entry or {}).get("title") or "").lower()
    uploader = str((entry or {}).get("uploader") or "").lower()
    channel = str((entry or {}).get("channel") or "").lower()
    combined = f"{title} {uploader} {channel}"
    title_tokens = set(_norm_tokens(expected_title))
    artist_tokens = set(_norm_tokens(expected_artist))
    score = 0
    if title_tokens:
        overlap = len(title_tokens.intersection(set(_norm_tokens(title))))
        score += int((overlap / max(1, len(title_tokens))) * 65)
    if artist_tokens:
        overlap = len([t for t in artist_tokens if t in combined])
        score += int((overlap / max(1, len(artist_tokens))) * 30)
    if "official audio" in combined or "audio" in combined:
        score += 8
    if "topic" in combined:
        score += 6
    for marker in ("cover", "karaoke", "instrumental", "live", "remix", "slowed", "reverb", "nightcore"):
        if marker in combined:
            score -= 18
    return score


def _fetch_video_duration_seconds(url):
    rc, out, err = run_cmd(
        ["yt-dlp", "-J", "--skip-download", "--no-playlist", "--no-progress", "--socket-timeout", "15", url],
        timeout=30,
    )
    if rc != 0:
        raise RuntimeError((err or out).strip() or "Unable to fetch metadata.")
    payload = json.loads(out or "{}")
    duration = payload.get("duration")
    return int(duration) if duration is not None else None


def _build_download_cmd(url, format_choice, quality_choice):
    output_template = str(DOWNLOADS_DIR / "%(title).80s [%(id)s].%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--restrict-filenames",
        "--newline",
        "--print",
        "after_move:filepath",
        "--socket-timeout",
        "20",
        "-o",
        output_template,
        url,
    ]
    if format_choice == "mp3":
        cmd[1:1] = ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
        return cmd
    if quality_choice == "best":
        fmt = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/best"
    else:
        try:
            max_h = int(str(quality_choice).strip())
        except Exception:
            max_h = 1080
        fmt = (
            f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={max_h}][ext=mp4]/best[height<={max_h}]"
        )
    cmd[1:1] = ["-f", fmt, "--merge-output-format", "mp4"]
    return cmd


def _parse_progress_line(line):
    percent = eta = speed = None
    p_match = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
    if p_match:
        try:
            percent = max(0.0, min(100.0, float(p_match.group(1))))
        except ValueError:
            percent = None
    eta_match = re.search(r"ETA\s+([0-9:]+)", line)
    if eta_match:
        eta = eta_match.group(1)
    speed_match = re.search(r"\sat\s+([^\s]+)", line)
    if speed_match:
        speed = speed_match.group(1)
    return percent, eta, speed


def _is_transient_download_error(message):
    text = str(message or "").lower()
    return any(
        p in text
        for p in (
            "timed out",
            "timeout",
            "temporar",
            "connection reset",
            "network is unreachable",
            "http error 429",
            "http error 5",
            "service unavailable",
            "remote end closed connection",
            "try again",
        )
    )


def extract_download_path(command_output, before_files):
    ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    lines = [ansi_re.sub("", ln).strip() for ln in command_output.splitlines() if ln.strip()]

    def resolve_candidate(raw_value):
        candidate = Path(raw_value.strip().strip('"').strip("'"))
        if candidate.exists():
            return candidate
        guessed = DOWNLOADS_DIR / candidate.name
        return guessed if guessed.exists() else None

    for line in reversed(lines):
        direct = resolve_candidate(line)
        if direct and direct.is_file():
            return direct
        for pattern in (
            r"Destination:\s(.+)$",
            r"Merging formats into \"(.+)\"",
            r"Converting video from .*? to .*?; Destination:\s(.+)$",
            r"\[download\]\s(.+?)\s+has already been downloaded",
        ):
            match = re.search(pattern, line)
            if match:
                resolved = resolve_candidate(match.group(1))
                if resolved and resolved.is_file():
                    return resolved

    new_files = sorted(set(DOWNLOADS_DIR.glob("*")) - before_files, key=lambda p: p.stat().st_mtime)
    return new_files[-1] if new_files else None


def _prune_jobs_locked():
    if len(DOWNLOAD_JOBS) <= MAX_DOWNLOAD_JOBS:
        return
    removable = sorted(
        ((job_id, data.get("updated_at", "")) for job_id, data in DOWNLOAD_JOBS.items() if data.get("status") in {"completed", "error", "canceled"}),
        key=lambda pair: pair[1],
    )
    for job_id, _ in removable:
        if len(DOWNLOAD_JOBS) <= MAX_DOWNLOAD_JOBS:
            break
        DOWNLOAD_JOBS.pop(job_id, None)
        JOB_PROCS.pop(job_id, None)
        JOB_CANCEL_REQUESTED.discard(job_id)


def _create_job(url, format_choice, quality_choice):
    job_id = uuid.uuid4().hex
    now = _utc_now_iso()
    with DOWNLOAD_JOBS_LOCK:
        DOWNLOAD_JOBS[job_id] = {
            "job_id": job_id,
            "url": url,
            "format": format_choice,
            "quality": quality_choice,
            "status": "queued",
            "progress_percent": 0.0,
            "eta": None,
            "speed": None,
            "filename": None,
            "download_url": None,
            "error": None,
            "attempt": 0,
            "command": "",
            "log_tail": [],
            "created_at": now,
            "updated_at": now,
        }
        _prune_jobs_locked()
    return job_id


def _update_job(job_id, **patch):
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        if not job:
            return
        job.update(patch)
        job["updated_at"] = _utc_now_iso()


def _append_job_log(job_id, line):
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        if not job:
            return
        logs = list(job.get("log_tail") or [])
        logs.append(str(line or ""))
        job["log_tail"] = logs[-JOB_LOG_LINES_MAX:]
        job["updated_at"] = _utc_now_iso()


def _get_job(job_id):
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        return dict(job) if job else None


def _set_job_process(job_id, proc):
    with DOWNLOAD_JOBS_LOCK:
        if proc is None:
            JOB_PROCS.pop(job_id, None)
        else:
            JOB_PROCS[job_id] = proc


def _request_cancel_job(job_id):
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        if not job:
            return False, "not_found"
        if job.get("status") in {"completed", "error", "canceled"}:
            return False, "not_running"
        JOB_CANCEL_REQUESTED.add(job_id)
        proc = JOB_PROCS.get(job_id)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception as exc:
            _log_warning(f"Failed to terminate process for job {job_id}: {exc}")
    return True, "cancel_requested"


def _download_worker(job_id, url, format_choice, quality_choice):
    _update_job(job_id, status="running", progress_percent=0.0, error=None)
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        before_files = set(DOWNLOADS_DIR.glob("*"))
        cmd = _build_download_cmd(url, format_choice, quality_choice)
        _update_job(job_id, attempt=attempt, command=" ".join(cmd))
        output_lines = []
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except Exception as exc:
            _update_job(job_id, status="error", error=f"Failed to start download: {exc}")
            return

        _set_job_process(job_id, proc)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                output_lines.append(line)
                _append_job_log(job_id, line.rstrip())
                with DOWNLOAD_JOBS_LOCK:
                    cancel_requested = job_id in JOB_CANCEL_REQUESTED
                if cancel_requested and proc.poll() is None:
                    proc.terminate()
                percent, eta, speed = _parse_progress_line(line)
                patch = {}
                if percent is not None:
                    patch["progress_percent"] = percent
                if eta is not None:
                    patch["eta"] = eta
                if speed is not None:
                    patch["speed"] = speed
                if patch:
                    _update_job(job_id, **patch)
            rc = proc.wait()
        except Exception as exc:
            proc.kill()
            _set_job_process(job_id, None)
            _update_job(job_id, status="error", error=f"Download failed: {exc}")
            return

        combined = "".join(output_lines)
        with DOWNLOAD_JOBS_LOCK:
            cancel_requested = job_id in JOB_CANCEL_REQUESTED
            JOB_CANCEL_REQUESTED.discard(job_id)
        _set_job_process(job_id, None)
        if cancel_requested:
            _update_job(job_id, status="canceled", error="Download canceled by user.", eta=None, speed=None)
            return
        if rc != 0:
            err_msg = combined.strip() or "Download failed."
            if attempt < max_attempts and _is_transient_download_error(err_msg):
                _update_job(job_id, error=f"Transient error, retrying ({attempt}/{max_attempts - 1})")
                time.sleep(1.5)
                continue
            _update_job(job_id, status="error", error=err_msg)
            return

        downloaded_path = extract_download_path(combined, before_files)
        if not downloaded_path:
            _update_job(job_id, status="error", error="Download completed, but file path was not detected.")
            return

        _update_job(
            job_id,
            status="completed",
            progress_percent=100.0,
            eta=None,
            speed=None,
            filename=downloaded_path.name,
            download_url=f"/downloads/{downloaded_path.name}",
        )
        return


def _shutdown_download_jobs():
    with DOWNLOAD_JOBS_LOCK:
        active = [(job_id, proc) for job_id, proc in JOB_PROCS.items() if proc and proc.poll() is None]
        for job_id, _ in active:
            JOB_CANCEL_REQUESTED.add(job_id)
    for job_id, proc in active:
        try:
            proc.terminate()
        except Exception as exc:
            _log_warning(f"Failed to terminate job {job_id} during shutdown: {exc}")
    deadline = time.time() + 3.0
    while active and time.time() < deadline:
        if all(proc.poll() is not None for _, proc in active):
            break
        time.sleep(0.1)
    for job_id, proc in active:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception as exc:
                _log_warning(f"Failed to kill job {job_id} during shutdown: {exc}")
        _update_job(job_id, status="canceled", error="Canceled during server shutdown.", eta=None, speed=None)
        _set_job_process(job_id, None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._serve_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if parsed.path.startswith("/static/"):
            self._serve_file(STATIC_DIR / parsed.path.replace("/static/", "", 1))
            return
        if parsed.path.startswith("/downloads/"):
            self._serve_download(DOWNLOADS_DIR, parsed.path.replace("/downloads/", "", 1))
            return
        if parsed.path.startswith("/bundles/"):
            self._serve_download(BUNDLES_DIR, parsed.path.replace("/bundles/", "", 1))
            return
        if parsed.path == "/api/dependencies":
            json_response(self, {"yt_dlp": has_yt_dlp(), "ffmpeg": has_ffmpeg()})
            return
        if parsed.path == "/api/health":
            json_response(self, {"ok": True, "time": _utc_now_iso(), "boot_id": APP_BOOT_ID})
            return
        if parsed.path == "/api/tool-versions":
            json_response(
                self,
                {
                    "python": sys.version.split()[0],
                    "yt_dlp": _tool_version(["yt-dlp", "--version"]) if has_yt_dlp() else "",
                    "ffmpeg": _tool_version(["ffmpeg", "-version"]) if has_ffmpeg() else "",
                },
            )
            return
        if parsed.path == "/api/download-status":
            self._download_status(parsed)
            return
        if parsed.path == "/api/jobs-list":
            with DOWNLOAD_JOBS_LOCK:
                jobs = [dict(v) for v in DOWNLOAD_JOBS.values()]
            jobs.sort(key=lambda j: str(j.get("updated_at") or ""), reverse=True)
            json_response(self, {"jobs": jobs, "count": len(jobs)})
            return
        if parsed.path == "/api/queue-state":
            self._queue_state_get()
            return
        if parsed.path == "/api/storage-stats":
            self._storage_stats()
            return
        if parsed.path == "/api/downloads-list":
            self._downloads_list()
            return
        text_response(self, "Not found", status=HTTPStatus.NOT_FOUND)

    def do_POST(self):
        routes = {
            "/api/video-info": self._video_info,
            "/api/channel-videos": self._channel_videos,
            "/api/youtube-search-first": self._youtube_search_first,
            "/api/download-start": self._download_start,
            "/api/download-cancel": self._download_cancel,
            "/api/queue-state": self._queue_state_set,
            "/api/downloads-delete": self._downloads_delete,
            "/api/downloads-cleanup": self._downloads_cleanup,
            "/api/queue-export-mp4": self._queue_export_mp4,
            "/api/bundles-cleanup": self._bundles_cleanup,
        }
        handler = routes.get(self.path)
        if not handler:
            text_response(self, "Not found", status=HTTPStatus.NOT_FOUND)
            return
        handler()

    def _video_info(self):
        if not has_yt_dlp():
            json_response(self, {"error": "yt-dlp is not installed."}, status=HTTPStatus.BAD_REQUEST)
            return
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        url = normalize_youtube_url(body.get("url"))
        if not url or not is_youtube_video_url(url):
            json_response(self, {"error": "Provide a valid YouTube URL."}, status=HTTPStatus.BAD_REQUEST)
            return
        rc, out, err = run_cmd(
            ["yt-dlp", "-J", "--skip-download", "--no-playlist", "--no-progress", "--socket-timeout", "15", url],
            timeout=35,
        )
        if rc != 0:
            json_response(self, {"error": (err or out).strip() or "Unable to fetch metadata."}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            info = json.loads(out)
        except json.JSONDecodeError:
            json_response(self, {"error": "Failed to parse metadata."}, status=HTTPStatus.BAD_REQUEST)
            return
        json_response(
            self,
            {
                "title": info.get("title"),
                "channel": info.get("uploader") or info.get("channel"),
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail"),
                "webpage_url": info.get("webpage_url") or url,
                "id": info.get("id"),
            },
        )

    def _channel_videos(self):
        if not has_yt_dlp():
            json_response(self, {"error": "yt-dlp is not installed."}, status=HTTPStatus.BAD_REQUEST)
            return
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        url = normalize_youtube_url(body.get("url"))
        if not url or not is_youtube_collection_url(url):
            json_response(self, {"error": "Provide a valid YouTube channel or playlist URL."}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            max_results = max(1, min(MAX_CHANNEL_RESULTS, int(body.get("max_results", 20))))
        except Exception:
            max_results = 20
        rc, out, err = run_cmd(
            ["yt-dlp", "-J", "--flat-playlist", "--playlist-end", str(max_results), "--no-progress", "--socket-timeout", "15", url],
            timeout=40,
        )
        if rc != 0:
            json_response(self, {"error": (err or out).strip() or "Unable to fetch channel metadata."}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            json_response(self, {"error": "Failed to parse channel metadata."}, status=HTTPStatus.BAD_REQUEST)
            return
        entries = []
        for item in payload.get("entries", []):
            vid = item.get("id")
            if vid:
                entries.append(
                    {
                        "id": vid,
                        "title": item.get("title") or f"Video {vid}",
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "channel": payload.get("uploader") or payload.get("channel"),
                    }
                )
        json_response(self, {"count": len(entries), "source": payload.get("title") or url, "videos": entries})

    def _youtube_search_first(self):
        if not has_yt_dlp():
            json_response(self, {"error": "yt-dlp is not installed."}, status=HTTPStatus.BAD_REQUEST)
            return
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        query = str(body.get("query") or "").strip()
        if not query:
            json_response(self, {"error": "query is required."}, status=HTTPStatus.BAD_REQUEST)
            return
        rc, out, err = run_cmd(
            ["yt-dlp", "-J", "--flat-playlist", "--playlist-end", "10", "--no-progress", "--socket-timeout", "15", f"ytsearch10:{query}"],
            timeout=35,
        )
        if rc != 0:
            json_response(self, {"error": (err or out).strip() or "Unable to search YouTube."}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(out or "{}")
        except json.JSONDecodeError:
            json_response(self, {"error": "Failed to parse YouTube search response."}, status=HTTPStatus.BAD_REQUEST)
            return
        excluded = {str(v).strip() for v in (body.get("exclude_ids") or []) if str(v).strip()}
        ranked = sorted(
            ((_score_youtube_candidate(item, body.get("expected_title", ""), body.get("expected_artist", "")), item) for item in payload.get("entries") or [] if item),
            key=lambda x: x[0],
            reverse=True,
        )
        checked = 0
        for _, item in ranked:
            vid = str((item or {}).get("id") or "").strip()
            if not vid or vid in excluded:
                continue
            url = f"https://www.youtube.com/watch?v={vid}"
            checked += 1
            try:
                _fetch_video_duration_seconds(url)
            except Exception:
                continue
            json_response(
                self,
                {
                    "id": vid,
                    "title": (item or {}).get("title") or f"Video {vid}",
                    "url": url,
                    "thumbnail": (item or {}).get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    "checked": checked,
                },
            )
            return
        json_response(self, {"error": "No playable YouTube match found."}, status=HTTPStatus.NOT_FOUND)

    def _download_start(self):
        if not has_yt_dlp():
            json_response(self, {"error": "yt-dlp is not installed."}, status=HTTPStatus.BAD_REQUEST)
            return
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        url = normalize_youtube_url(body.get("url"))
        format_choice = str(body.get("format") or "mp4").strip().lower()
        quality_choice = str(body.get("quality", "best")).strip().lower()
        if not url or not is_youtube_video_url(url):
            json_response(self, {"error": "Provide a valid YouTube URL."}, status=HTTPStatus.BAD_REQUEST)
            return
        if format_choice not in {"mp3", "mp4"}:
            json_response(self, {"error": "format must be mp3 or mp4."}, status=HTTPStatus.BAD_REQUEST)
            return
        if quality_choice not in VIDEO_QUALITY_CHOICES:
            quality_choice = "best"
        if format_choice == "mp3" and not has_ffmpeg():
            json_response(self, {"error": "ffmpeg is required for MP3 extraction."}, status=HTTPStatus.BAD_REQUEST)
            return
        job_id = _create_job(url, format_choice, quality_choice)
        threading.Thread(target=_download_worker, args=(job_id, url, format_choice, quality_choice), daemon=True).start()
        json_response(self, {"job_id": job_id, "status": "queued"})

    def _download_status(self, parsed):
        job_id = (parse_qs(parsed.query or "").get("job_id") or [""])[0].strip()
        if not job_id:
            json_response(self, {"error": "Missing job_id query parameter."}, status=HTTPStatus.BAD_REQUEST)
            return
        job = _get_job(job_id)
        if not job:
            json_response(self, {"error": "Download job not found."}, status=HTTPStatus.NOT_FOUND)
            return
        json_response(self, job)

    def _download_cancel(self):
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        job_id = str(body.get("job_id") or "").strip()
        ok, reason = _request_cancel_job(job_id)
        if not ok and reason == "not_found":
            json_response(self, {"error": "Download job not found."}, status=HTTPStatus.NOT_FOUND)
            return
        if not ok:
            job = _get_job(job_id)
            json_response(self, {"status": (job or {}).get("status") or "unknown", "message": "Job is not running."})
            return
        _update_job(job_id, status="canceling")
        json_response(self, {"status": "canceling", "message": "Cancel requested."})

    def _queue_state_get(self):
        with _db_conn() as conn:
            row = conn.execute("SELECT payload, updated_at FROM queue_state WHERE id = 1").fetchone()
        try:
            queue_items = json.loads((row or ["[]"])[0] or "[]")
            if not isinstance(queue_items, list):
                queue_items = []
        except json.JSONDecodeError:
            queue_items = []
        json_response(self, {"queue": queue_items, "updated_at": (row or [None, None])[1]})

    def _queue_state_set(self):
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        queue_items = body.get("queue", [])
        if not isinstance(queue_items, list):
            json_response(self, {"error": "queue must be an array."}, status=HTTPStatus.BAD_REQUEST)
            return
        payload = json.dumps(queue_items)
        updated_at = _utc_now_iso()
        with _db_conn() as conn:
            conn.execute(
                """
                INSERT INTO queue_state (id, payload, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at
                """,
                (payload, updated_at),
            )
        json_response(self, {"ok": True, "updated_at": updated_at, "count": len(queue_items)})

    def _storage_stats(self):
        def stats(folder):
            files = [p for p in folder.glob("*") if p.is_file() and not p.name.startswith(".")]
            return {"count": len(files), "bytes": sum(p.stat().st_size for p in files)}
        downloads = stats(DOWNLOADS_DIR)
        bundles = stats(BUNDLES_DIR)
        json_response(self, {"downloads": downloads, "bundles": bundles, "total_bytes": downloads["bytes"] + bundles["bytes"]})

    def _downloads_list(self):
        temp_suffixes = (".part", ".ytdl", ".tmp", ".temp")
        files = sorted(
            [p for p in DOWNLOADS_DIR.glob("*") if p.is_file() and not p.name.startswith(".") and not p.name.lower().endswith(temp_suffixes)],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        rows = []
        for path in files:
            st = path.stat()
            rows.append({"filename": path.name, "size_bytes": st.st_size, "updated_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(), "download_url": f"/downloads/{path.name}"})
        json_response(self, {"count": len(rows), "files": rows})

    def _downloads_delete(self):
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        filename = Path(str(body.get("filename") or "")).name
        target = (DOWNLOADS_DIR / filename).resolve()
        if not filename or DOWNLOADS_DIR.resolve() not in target.parents or not target.exists() or not target.is_file():
            json_response(self, {"error": "File not found."}, status=HTTPStatus.NOT_FOUND)
            return
        target.unlink()
        json_response(self, {"ok": True, "deleted": filename})

    def _downloads_cleanup(self):
        body = parse_json_body(self) or {}
        try:
            keep_latest = max(0, int(body.get("keep_latest", 200)))
        except Exception:
            keep_latest = 200
        files = sorted([p for p in DOWNLOADS_DIR.glob("*") if p.is_file() and not p.name.startswith(".")], key=lambda p: p.stat().st_mtime, reverse=True)
        keep = files[:keep_latest]
        deleted = []
        failed = []
        for path in files[keep_latest:]:
            try:
                path.unlink()
                deleted.append(path.name)
            except Exception as exc:
                failed.append({"filename": path.name, "error": str(exc)})
        json_response(self, {"ok": True, "kept": [p.name for p in keep if p.exists()], "deleted": deleted, "failed": failed, "keep_latest": keep_latest}, status=HTTPStatus.OK if not failed else HTTPStatus.MULTI_STATUS)

    def _queue_export_mp4(self):
        body = parse_json_body(self)
        if body is None:
            json_response(self, {"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return
        filenames = body.get("filenames", [])
        if not isinstance(filenames, list) or not filenames:
            json_response(self, {"error": "filenames must be a non-empty list."}, status=HTTPStatus.BAD_REQUEST)
            return
        safe_files = []
        skipped = []
        for raw_name in filenames:
            name = Path(str(raw_name or "")).name
            candidate = (DOWNLOADS_DIR / name).resolve()
            if not name or DOWNLOADS_DIR.resolve() not in candidate.parents:
                skipped.append({"filename": name, "reason": "invalid_path"})
            elif candidate.suffix.lower() != ".mp4":
                skipped.append({"filename": name, "reason": "not_mp4"})
            elif not candidate.exists() or not candidate.is_file():
                skipped.append({"filename": name, "reason": "missing"})
            else:
                safe_files.append(candidate)
        unique_files = []
        seen = set()
        for file_path in safe_files:
            if file_path.name not in seen:
                seen.add(file_path.name)
                unique_files.append(file_path)
        if not unique_files:
            json_response(self, {"error": "No valid MP4 files were provided.", "skipped": skipped}, status=HTTPStatus.BAD_REQUEST)
            return
        bundle_name = f"queue_bundle_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.tar.gz"
        bundle_path = BUNDLES_DIR / bundle_name
        try:
            with tarfile.open(bundle_path, "w:gz") as tf:
                for file_path in unique_files:
                    tf.add(file_path, arcname=file_path.name)
        except Exception as exc:
            json_response(self, {"error": f"Failed to build bundle: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        json_response(self, {"message": "MP4 bundle created.", "filename": bundle_name, "download_url": f"/bundles/{bundle_name}", "included_count": len(unique_files), "skipped": skipped})

    def _bundles_cleanup(self):
        files = sorted([p for p in BUNDLES_DIR.glob("*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
        keep = files[:BUNDLE_KEEP_LATEST]
        deleted = []
        failed = []
        for path in files[BUNDLE_KEEP_LATEST:]:
            try:
                path.unlink()
                deleted.append(path.name)
            except Exception as exc:
                failed.append({"filename": path.name, "error": str(exc)})
        json_response(self, {"message": "Bundle cleanup completed.", "kept": [p.name for p in keep if p.exists()], "deleted": deleted, "failed": failed}, status=HTTPStatus.OK if not failed else HTTPStatus.MULTI_STATUS)

    def _serve_download(self, root, rel):
        name = unquote(rel)
        file_path = (root / name).resolve()
        if root.resolve() not in file_path.parents:
            text_response(self, "Invalid path", status=HTTPStatus.BAD_REQUEST)
            return
        self._serve_file(file_path, "application/octet-stream", attachment=True)

    def _serve_file(self, file_path, content_type=None, attachment=False):
        try:
            resolved = file_path.resolve()
        except FileNotFoundError:
            text_response(self, "Not found", status=HTTPStatus.NOT_FOUND)
            return
        allowed_roots = [STATIC_DIR.resolve(), DOWNLOADS_DIR.resolve(), BUNDLES_DIR.resolve()]
        if not any(root == resolved or root in resolved.parents for root in allowed_roots):
            text_response(self, "Invalid path", status=HTTPStatus.BAD_REQUEST)
            return
        if not resolved.exists() or not resolved.is_file():
            text_response(self, "Not found", status=HTTPStatus.NOT_FOUND)
            return
        if content_type is None:
            if resolved.suffix == ".js":
                content_type = "application/javascript; charset=utf-8"
            elif resolved.suffix == ".css":
                content_type = "text/css; charset=utf-8"
            elif resolved.suffix == ".html":
                content_type = "text/html; charset=utf-8"
            elif resolved.name.endswith(".tar.gz"):
                content_type = "application/gzip"
            else:
                content_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        data = resolved.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in _security_headers().items():
            self.send_header(key, value)
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{resolved.name}"')
        self.end_headers()
        self.wfile.write(data)


def main():
    _init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    shutting_down = {"value": False}

    def _shutdown_signal_handler(signum, _frame):
        if shutting_down["value"]:
            return
        shutting_down["value"] = True
        print(f"Received signal {signum}, shutting down...", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, _shutdown_signal_handler)

    print(f"Server running at http://{HOST}:{PORT}", flush=True)
    print("Use only content you own or are authorized to download.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Keyboard interrupt received, stopping server...", flush=True)
    finally:
        _shutdown_download_jobs()
        server.server_close()
        print("Server stopped.", flush=True)


if __name__ == "__main__":
    main()
