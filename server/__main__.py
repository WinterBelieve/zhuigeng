"""追庚本機後端（AGENTS.md 第 4、6、7 節）。

python -m server            # 在專案根目錄執行，只聽 127.0.0.1:8765

- GET  /api/health                  面板確認後端有沒有啟動
- GET  /files/<job_id>/<路徑>         讀工作資料夾裡的檔（影片支援 Range，可拖拉）
- POST /api/jobs                    內容是 request.json，立刻回 {"job_id"}；同一則同風格做過就沿用
- GET  /api/jobs/<job_id>?style=…   進度：job_id、style、stage、facts、video_url、report_url、fallbacks、reused、seconds、error

只用 Python 標準函式庫。各段用 subprocess 執行「python -m stages.<段名>」，一次只做一支影片。
進度存在 jobs/<編號>/<風格>/status.json，後端重開後讀回來。
"""
import hashlib
import json
import mimetypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HOST, PORT = "127.0.0.1", 8765
PROJECT = Path(__file__).resolve().parents[1]
JOBS = PROJECT / "jobs"
STYLES = ("formal", "meme")
PYTHON = os.environ.get("ZHUIGENG_PYTHON", sys.executable)
DEFAULT_BROWSER = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# 段名、進度名稱、逾時秒數、是否分風格、失敗是否中止
STAGES = [
    ("read", "read", 120, False, True),
    ("facts", "facts", 240, False, True),
    ("script", "script", 240, True, True),
    ("voice", "voice", 600, True, True),
    ("cards", "cards", 300, True, True),
    ("render", "render", 900, True, True),
    ("transcribe", "verify", 120, True, False),
    ("check", "verify", 120, True, False),
]

lock = threading.Lock()
work = queue.Queue()
pending = set()


def chinese_part(text):
    """Outlook 的中英雙語公告：只留前面的中文，從第一段長英文開始切掉（隊長決定英文先不用）。"""
    lines = text.splitlines()
    cjk_seen = 0
    for index, line in enumerate(lines):
        prose = re.sub(r"https?://\S+", "", line)  # 報名連結這類網址行不算英文段落
        visible = [c for c in prose if not c.isspace()]
        letters = sum(c.isascii() and c.isalpha() for c in visible)
        words = len(re.findall(r"[A-Za-z]{2,}", prose))
        if cjk_seen >= 200 and words >= 8 and letters / max(1, len(visible)) > 0.6:
            return "\n".join(lines[:index]).rstrip()
        cjk_seen += sum("一" <= c <= "鿿" for c in visible)
    return text


def job_id_for(url):
    parts = urlsplit(url.strip())
    canonical = f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}" + (f"?{parts.query}" if parts.query else "")
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


def job_path(job_id):
    if not re.fullmatch(r"[0-9a-f]{12}", job_id or ""):
        raise ValueError("job_id 格式不對")
    return JOBS / job_id


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def status_path(job, style):
    return job / style / "status.json"


def set_status(job, style, **fields):
    with lock:
        path = status_path(job, style)
        data = read_json(path, {}) or {}
        data.update(fields)
        write_json(path, data)
        return data


def log_tail(job, stage, output):
    log = job / "logs" / f"{stage}.log"
    text = ""
    if log.is_file():
        text = log.read_text(encoding="utf-8", errors="replace")
    text = (text.strip() or output.strip())
    return "\n".join(text.splitlines()[-4:])[-600:]


def fallbacks_of(job, style):
    used = []
    facts = read_json(job / "facts.json", {}) or {}
    if any(f.get("origin") == "answer_table" for f in facts.get("facts", [])):
        used.append("facts")
    script = read_json(job / style / "script.json", {}) or {}
    if script.get("origin") == "template":
        used.append("script")
    return used


def run_pipeline(job_id, style, force):
    job = job_path(job_id)
    started = time.time()
    set_status(job, style, stage="read", error="", reused=False, started_at=started, seconds=None, warnings=[])
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("HYPERFRAMES_BROWSER_PATH", DEFAULT_BROWSER)
    warnings = []
    for name, stage, timeout, per_style, fatal in STAGES:
        if not per_style and not force and (
            (name == "read" and (job / "document.json").is_file()) or (name == "facts" and (job / "facts.json").is_file())
        ):
            continue  # 同一則公告的讀取與找重點，兩種風格共用
        set_status(job, style, stage=stage)
        command = [PYTHON, "-m", f"stages.{name}", str(job)]
        if per_style or name in ("facts",):
            command += ["--style", style]
        if name == "facts":
            command += ["--mode", "air-with-fallback"]
        try:
            result = subprocess.run(command, cwd=PROJECT, env=env, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout)
            ok, output = result.returncode == 0, (result.stdout or "") + (result.stderr or "")
        except subprocess.TimeoutExpired:
            ok, output = False, f"{name} 超過 {timeout} 秒沒有完成"
        if not ok:
            message = f"{name} 段失敗：{log_tail(job, name, output)}"
            if fatal:
                set_status(job, style, stage="error", error=message, seconds=round(time.time() - started, 1),
                           warnings=warnings)
                return
            warnings.append(message)
    seconds = round(time.time() - started, 1)
    set_status(job, style, stage="done", error="", seconds=seconds, finished_at=time.time(), warnings=warnings)
    write_json(job / style / "seconds.json", {"seconds": seconds})


def worker():
    while True:
        job_id, style, force = work.get()
        try:
            run_pipeline(job_id, style, force)
        except Exception as exc:  # 不讓背景執行緒死掉
            set_status(job_path(job_id), style, stage="error", error=f"後端錯誤：{type(exc).__name__}: {exc}")
        finally:
            with lock:
                pending.discard((job_id, style))
            work.task_done()


def progress(job_id, style):
    job = job_path(job_id)
    status = read_json(status_path(job, style), None)
    video = job / style / "video.mp4"
    if status is None:
        if not job.is_dir():
            return None
        status = {"stage": "done" if video.is_file() else "queued"}
    facts = (read_json(job / "facts.json", {}) or {}).get("facts", [])
    request = read_json(job / "request.json", {}) or {}
    done = status.get("stage") == "done" and video.is_file()
    report = job / style / "report.html"
    seconds = status.get("seconds")
    if seconds is None:
        seconds = (read_json(job / style / "seconds.json", {}) or {}).get("seconds")
    return {
        "job_id": job_id, "style": style, "stage": status.get("stage", "queued"),
        "title": request.get("title", ""), "source_url": request.get("url", ""),
        "facts": facts,
        "video_url": f"/files/{job_id}/{style}/video.mp4" if done else "",
        "report_url": f"/files/{job_id}/{style}/report.html" if done and report.is_file() else "",
        "fallbacks": fallbacks_of(job, style), "reused": bool(status.get("reused")),
        "seconds": seconds, "error": status.get("error", ""), "warnings": status.get("warnings", []),
    }


def recover_after_restart():
    """後端重開：做到一半的工作標成中斷；已經有影片的視為完成。"""
    if not JOBS.is_dir():
        return
    for path in JOBS.glob("*/*/status.json"):
        data = read_json(path, {}) or {}
        if data.get("stage") not in ("done", "error"):
            if (path.parent / "video.mp4").is_file():
                data.update(stage="done", error="")
            else:
                data.update(stage="error", error="後端重新啟動，這次工作被中斷，請再按一次產生")
            write_json(path, data)


class Handler(BaseHTTPRequestHandler):
    server_version = "zhuigeng/1.0"

    def log_message(self, fmt, *args):
        sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}\n")

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")

    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        try:
            if path == "/api/health":
                return self.send_json(200, {"ok": True, "port": PORT, "queue": work.qsize()})
            if path == "/api/lookup":
                # 面板打開公告頁時，用網址查這則做過沒有；做過就直接回進度（重點與影片）
                query = parse_qs(parts.query)
                url = (query.get("url") or [""])[0]
                style = (query.get("style") or ["formal"])[0]
                if not url or style not in STYLES:
                    return self.send_json(400, {"error": "需要 url 和 style"})
                job_id = job_id_for(url)
                result = progress(job_id, style) if job_path(job_id).is_dir() else None
                return self.send_json(200, result) if result else self.send_json(404, {"found": False, "job_id": job_id})
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path)
            if match:
                style = (parse_qs(parts.query).get("style") or ["formal"])[0]
                if style not in STYLES:
                    return self.send_json(400, {"error": "style 必須是 formal 或 meme"})
                result = progress(match[1], style)
                return self.send_json(200, result) if result else self.send_json(404, {"error": "找不到這個工作"})
            match = re.fullmatch(r"/files/([0-9a-f]{12})/(.+)", path)
            if match:
                return self.send_file(match[1], match[2])
            self.send_json(404, {"error": "沒有這個網址"})
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})

    def send_file(self, job_id, relative):
        base = job_path(job_id).resolve()
        target = (base / relative).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return self.send_json(404, {"error": "找不到檔案"})
        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/json":
            ctype += "; charset=utf-8"
        start, end, status = 0, size - 1, 200
        header = self.headers.get("Range", "")
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
        if match and size:
            if match[1]:
                start = int(match[1])
                end = int(match[2]) if match[2] else size - 1
            elif match[2]:
                start = max(0, size - int(match[2]))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.cors()
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with target.open("rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    return  # 播放器拖拉時會中斷舊的連線，正常
                remaining -= len(chunk)

    def do_POST(self):
        if urlsplit(self.path).path != "/api/jobs":
            return self.send_json(404, {"error": "沒有這個網址"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 5_000_000:
                raise ValueError("請求內容大小不對")
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            missing = [k for k in ("url", "title", "body_text", "attachments", "style") if k not in request]
            if missing:
                raise ValueError("request 缺少欄位：" + "、".join(missing))
            if request["style"] not in STYLES:
                raise ValueError("style 必須是 formal 或 meme")
            # 公告頁是 http(s) 網址；Outlook 信件沒有公開網址，面板送 outlook:<雜湊>
            if not re.match(r"(https?://|outlook:[0-9a-f]{8,}$)", str(request["url"])):
                raise ValueError("url 必須是 http(s) 網址或 outlook:<編號>")
            request["force"] = bool(request.get("force", False))
            if str(request["url"]).startswith("outlook:"):
                trimmed = chinese_part(str(request["body_text"]))
                if trimmed != request["body_text"]:
                    request["body_text_full"] = request["body_text"]
                    request["body_text"] = trimmed
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"error": str(exc)})

        job_id = job_id_for(request["url"])
        job = job_path(job_id)
        style, force = request["style"], request["force"]
        with lock:
            job.mkdir(parents=True, exist_ok=True)
            old = read_json(job / "request.json", {}) or {}
            if force or not old:
                write_json(job / "request.json", request)
            if force:
                for name in ("document.json", "facts.json"):
                    (job / name).unlink(missing_ok=True)
            busy = (job_id, style) in pending
        video = job / style / "video.mp4"
        if not force and video.is_file() and not busy:
            seconds = (read_json(job / style / "seconds.json", {}) or {}).get("seconds")
            set_status(job, style, stage="done", error="", reused=True, seconds=seconds)
            return self.send_json(200, {"job_id": job_id, "reused": True})
        if not busy:
            with lock:
                pending.add((job_id, style))
            set_status(job, style, stage="queued", error="", reused=False, seconds=None)
            work.put((job_id, style, force))
        self.send_json(200, {"job_id": job_id, "reused": False})


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    JOBS.mkdir(exist_ok=True)
    recover_after_restart()
    threading.Thread(target=worker, daemon=True).start()
    print(f"追庚後端：http://{HOST}:{PORT}（工作資料夾 {JOBS}）", flush=True)
    if not os.environ.get("MERCURY_API_KEY"):
        print("注意：沒有設定 MERCURY_API_KEY，找重點與台詞會改用答案表與固定句型", flush=True)
    with ThreadingHTTPServer((HOST, PORT), Handler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
