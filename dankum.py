#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dankum Editor —— 一个现代化、零依赖的代码编辑器。

* 后端：仅使用 Python 标准库（http.server / subprocess / pathlib）
* 前端：原生 HTML + CSS + JavaScript（自研编辑器与语法高亮，不使用 tkinter）
* 窗口：优先用 Edge / Chrome 的 --app 模式打开无地址栏的独立窗口

用法:
    python dankum.py                 # 启动并打开编辑器窗口
    python dankum.py --no-window     # 只启动服务，用浏览器访问
    python dankum.py --port 8765     # 指定端口
    python dankum.py --root D:\\code   # 指定初始打开的文件夹
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

APP_NAME = "Dankum Editor"
APP_VERSION = "2.0.0"

HERE = Path(__file__).resolve().parent
WEB_DIR = HERE / "web"
DANKUM_MAIN = HERE / "main.py"

TOKEN = secrets.token_urlsafe(24)
STARTED_AT = time.time()

MAX_READ_BYTES = 8 * 1024 * 1024      # 单文件读取上限
MAX_JOB_OUTPUT = 1024 * 1024          # 运行输出上限

JOBS = {}
JOBS_LOCK = threading.Lock()

try:  # 保证控制台中文输出正常
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------
def resolve_path(raw):
    """把用户传入的路径规范化成绝对 Path。"""
    if not raw or not str(raw).strip():
        raise ValueError("路径为空")
    p = os.path.expandvars(os.path.expanduser(str(raw).strip()))
    return Path(p).resolve()


def is_text_file(path: Path):
    try:
        with open(path, "rb") as f:
            chunk = f.read(4096)
    except OSError:
        return False
    return b"\x00" not in chunk


def detect_eol(path: Path):
    """读取已有文件的行尾风格，保存时保持一致。"""
    try:
        with open(path, "rb") as f:
            data = f.read(65536)
    except OSError:
        return "\n"
    return "\r\n" if b"\r\n" in data else "\n"


def list_drives():
    if os.name != "nt":
        return ["/"]
    drives = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        if os.path.exists(root):
            drives.append(root)
    return drives


def sort_entries(entries):
    entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
    return entries


def read_dir(path: Path):
    entries = []
    for child in path.iterdir():
        if child.name in ("$RECYCLE.BIN", "System Volume Information"):
            continue
        try:
            st = child.stat()
            is_dir = child.is_dir()
        except OSError:
            continue
        entries.append({
            "name": child.name,
            "path": str(child),
            "isDir": is_dir,
            "size": 0 if is_dir else st.st_size,
            "mtime": st.st_mtime,
        })
    return sort_entries(entries)


# --------------------------------------------------------------------------
# 运行任务
# --------------------------------------------------------------------------
def build_command(path: Path):
    ext = path.suffix.lower()
    if ext == ".dk":
        if not DANKUM_MAIN.is_file():
            raise RuntimeError("找不到 Dankum 运行时 main.py")
        return [sys.executable, "-u", str(DANKUM_MAIN), str(path)]
    if ext == ".py":
        return [sys.executable, "-u", str(path)]
    if ext in (".js", ".mjs", ".cjs"):
        node = shutil.which("node")
        if not node:
            raise RuntimeError("未检测到 Node.js，无法运行 JavaScript 文件")
        return [node, str(path)]
    if ext in (".bat", ".cmd"):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(path)]
    if ext == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
    raise RuntimeError("暂不支持直接运行 %s 文件" % (ext or "该"))


class Job:
    def __init__(self, path: Path, cmd):
        self.id = secrets.token_hex(8)
        self.path = str(path)
        self.cmd = cmd
        self.chunks = []
        self.length = 0
        self.dropped = False
        self.status = "running"
        self.code = None
        self.started = time.time()
        self.ended = None
        self.proc = None
        self.lock = threading.Lock()

    def push(self, text):
        with self.lock:
            self.chunks.append(text)
            self.length += len(text)
            while self.length > MAX_JOB_OUTPUT and len(self.chunks) > 1:
                self.length -= len(self.chunks.pop(0))
                self.dropped = True

    def output(self):
        with self.lock:
            text = "".join(self.chunks)
        if self.dropped:
            text = "…（输出过长，已截断前面的内容）…\n" + text
        return text

    def send_input(self, text):
        """把一段文本写入运行中程序的标准输入；成功返回 True。"""
        proc = self.proc
        if proc is None or proc.stdin is None or self.status != "running":
            return False
        try:
            proc.stdin.write(text.encode("utf-8", "replace"))
            proc.stdin.flush()
            return True
        except Exception:
            return False

    def close_input(self):
        """关闭标准输入（向程序发送 EOF）。"""
        proc = self.proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass

    def snapshot(self):
        return {
            "id": self.id,
            "path": self.path,
            "cmd": subprocess.list2cmdline(self.cmd),
            "status": self.status,
            "code": self.code,
            "output": self.output(),
            "duration": round((self.ended or time.time()) - self.started, 2),
        }


def start_job(path: Path):
    cmd = build_command(path)
    job = Job(path, cmd)
    with JOBS_LOCK:
        JOBS[job.id] = job
        # 清理过旧任务，避免无限增长
        if len(JOBS) > 20:
            for key in sorted(JOBS, key=lambda k: JOBS[k].started)[:-10]:
                JOBS.pop(key, None)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["DANKUM_EDITOR"] = "1"
    env["PYTHONUTF8"] = "1"

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(path.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=env,
            **kwargs
        )
    except Exception as exc:
        job.status = "error"
        job.code = -1
        job.ended = time.time()
        job.push("[启动失败] %s\n" % exc)
        return job

    job.proc = proc

    def pump():
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                job.push(chunk.decode("utf-8", "replace"))
        except Exception as exc:
            job.push("\n[读取输出失败] %s\n" % exc)
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            job.close_input()
            code = proc.wait()
            job.code = code
            job.status = "done" if code == 0 else "failed"
            job.ended = time.time()

    threading.Thread(target=pump, daemon=True).start()
    return job


# --------------------------------------------------------------------------
# HTTP 处理
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "Dankum/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        if VERBOSE:
            sys.stderr.write("[dankum] " + (fmt % args) + "\n")

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _error(self, message, code=400):
        self._json({"error": str(message)}, code)

    def _payload(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _authorized(self):
        return self.headers.get("X-Dankum-Token") == TOKEN

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path

        if route in ("/", "/index.html"):
            try:
                html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            except OSError:
                self._send(500, "缺少 web/index.html", "text/plain; charset=utf-8")
                return
            html = html.replace("__TOKEN__", TOKEN).replace("__APP_VERSION__", APP_VERSION)
            self._send(200, html, "text/html; charset=utf-8")
            return

        if route.startswith("/static/"):
            rel = unquote(route[len("/static/"):])
            target = (WEB_DIR / rel).resolve()
            try:
                inside = WEB_DIR.resolve() in target.parents or target.parent == WEB_DIR.resolve()
            except Exception:
                inside = False
            if not inside or not target.is_file():
                self._send(404, "未找到资源", "text/plain; charset=utf-8")
                return
            self._send(200, target.read_bytes(), MIME.get(target.suffix.lower(), "application/octet-stream"))
            return

        if route == "/favicon.ico":
            icon = WEB_DIR / "favicon.svg"
            if icon.is_file():
                self._send(200, icon.read_bytes(), "image/svg+xml")
            else:
                self._send(204, b"", "image/x-icon")
            return

        if route == "/api/run/state":
            if not self._authorized():
                self._error("未授权", 403)
                return
            job_id = (parse_qs(parsed.query).get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self._error("任务不存在", 404)
                return
            self._json(job.snapshot())
            return

        self._send(404, "未找到", "text/plain; charset=utf-8")

    # ---------- POST ----------
    def do_POST(self):
        route = urlparse(self.path).path
        if not route.startswith("/api/"):
            self._error("未知接口", 404)
            return
        if not self._authorized():
            self._error("未授权请求", 403)
            return

        data = self._payload()
        try:
            if route == "/api/info":
                self._json({
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "python": sys.executable,
                    "pythonVersion": sys.version.split()[0],
                    "home": str(Path.home()),
                    "cwd": str(Path.cwd()),
                    "root": INITIAL_ROOT,
                    "drives": list_drives(),
                    "node": bool(shutil.which("node")),
                    "uptime": round(time.time() - STARTED_AT, 1),
                })
                return

            if route == "/api/fs/list":
                target = resolve_path(data.get("path"))
                if not target.is_dir():
                    self._error("不是文件夹：%s" % target)
                    return
                parent = str(target.parent) if target.parent != target else None
                self._json({
                    "path": str(target),
                    "name": target.name or str(target),
                    "parent": parent,
                    "entries": read_dir(target),
                })
                return

            if route == "/api/fs/read":
                target = resolve_path(data.get("path"))
                if not target.is_file():
                    self._error("文件不存在：%s" % target)
                    return
                if not is_text_file(target):
                    self._error("这是二进制文件，无法以文本方式打开")
                    return
                size = target.stat().st_size
                if size > MAX_READ_BYTES:
                    self._error("文件过大（%.1f MB），已超出编辑器上限" % (size / 1048576))
                    return
                text = target.read_text(encoding="utf-8-sig", errors="replace")
                self._json({
                    "path": str(target),
                    "content": text,
                    "size": size,
                    "mtime": target.stat().st_mtime,
                })
                return

            if route == "/api/fs/write":
                target = resolve_path(data.get("path"))
                content = data.get("content")
                if not isinstance(content, str):
                    self._error("内容格式错误")
                    return
                target.parent.mkdir(parents=True, exist_ok=True)
                eol = detect_eol(target) if target.is_file() else "\n"
                text = content.replace("\r\n", "\n")
                if eol == "\r\n":
                    text = text.replace("\n", "\r\n")
                with open(target, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                self._json({"ok": True, "path": str(target), "mtime": target.stat().st_mtime})
                return

            if route == "/api/fs/create":
                base = resolve_path(data.get("path"))
                name = (data.get("name") or "").strip()
                if not name or any(ch in name for ch in '<>:"/\\|?*'):
                    self._error("名称不合法")
                    return
                target = base / name
                if target.exists():
                    self._error("已存在同名文件或文件夹")
                    return
                if data.get("isDir"):
                    target.mkdir(parents=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch()
                self._json({"ok": True, "path": str(target)})
                return

            if route == "/api/fs/rename":
                target = resolve_path(data.get("path"))
                name = (data.get("name") or "").strip()
                if not name or any(ch in name for ch in '<>:"/\\|?*'):
                    self._error("名称不合法")
                    return
                dest = target.parent / name
                if dest.exists() and dest != target:
                    self._error("已存在同名文件或文件夹")
                    return
                target.rename(dest)
                self._json({"ok": True, "path": str(dest), "old": str(target)})
                return

            if route == "/api/fs/delete":
                target = resolve_path(data.get("path"))
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                self._json({"ok": True})
                return

            if route == "/api/open-external":
                target = resolve_path(data.get("path"))
                if os.name == "nt":
                    os.startfile(str(target))
                else:
                    webbrowser.open(target.as_uri())
                self._json({"ok": True})
                return

            if route == "/api/run":
                target = resolve_path(data.get("path"))
                if not target.is_file():
                    self._error("文件不存在，无法运行")
                    return
                job = start_job(target)
                self._json(job.snapshot())
                return

            if route == "/api/run/stop":
                job_id = data.get("id") or ""
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                if not job:
                    self._error("任务不存在", 404)
                    return
                if job.proc and job.status == "running":
                    try:
                        job.proc.kill()
                    except Exception:
                        pass
                    job.status = "stopped"
                    job.ended = time.time()
                self._json(job.snapshot())
                return

            if route == "/api/run/input":
                job_id = data.get("id") or ""
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                if not job:
                    self._error("任务不存在", 404)
                    return
                text = data.get("text")
                if not isinstance(text, str):
                    self._error("text 必须是字符串")
                    return
                ok = job.send_input(text)
                self._json({"ok": ok, "status": job.status})
                return

            if route == "/api/run/eof":
                job_id = data.get("id") or ""
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                if not job:
                    self._error("任务不存在", 404)
                    return
                job.close_input()
                self._json({"ok": True, "status": job.status})
                return

            self._error("未知接口", 404)
        except ValueError as exc:
            self._error(exc)
        except PermissionError:
            self._error("没有访问权限")
        except FileNotFoundError:
            self._error("路径不存在")
        except Exception as exc:  # noqa: BLE001
            self._error("%s: %s" % (type(exc).__name__, exc), 500)


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
class DankumServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return  # 浏览器关闭连接属于正常现象
        super().handle_error(request, client_address)


def find_browser():
    candidates = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        candidates += [
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                         r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                         r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                         r"Google\Chrome\Application\chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                         r"Google\Chrome\Application\chrome.exe"),
            os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
        ]
    elif sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def open_app_window(url):
    browser = find_browser()
    if not browser:
        webbrowser.open(url)
        return None

    profile = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
        "DankumEditor", "window-profile",
    )
    os.makedirs(profile, exist_ok=True)
    args = [
        browser,
        "--app=" + url,
        "--window-size=1440,920",
        "--user-data-dir=" + profile,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate,MediaRouter",
        "--disable-background-networking",
        "--disable-sync",
    ]
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.Popen(args, creationflags=creation)
    except Exception:
        webbrowser.open(url)
        return None


def main():
    global INITIAL_ROOT, VERBOSE

    args = sys.argv[1:]
    host = "127.0.0.1"
    port = 0
    no_window = False
    verbose = False
    root = None

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--no-window":
            no_window = True
        elif arg == "--verbose":
            verbose = True
        elif arg == "--port" and i + 1 < len(args):
            port = int(args[i + 1]); i += 1
        elif arg == "--root" and i + 1 < len(args):
            root = args[i + 1]; i += 1
        elif arg in ("-h", "--help"):
            print(__doc__)
            return
        i += 1

    VERBOSE = verbose
    INITIAL_ROOT = str(Path(root).resolve()) if root else str(Path.cwd())

    if not (WEB_DIR / "index.html").is_file():
        print("缺少前端文件：%s" % (WEB_DIR / "index.html"))
        return 1

    ThreadingHTTPServer.allow_reuse_address = True
    server = DankumServer((host, port), Handler)
    port = server.server_address[1]
    url = "http://%s:%d/" % (host, port)

    print("=" * 56)
    print(" %s v%s" % (APP_NAME, APP_VERSION))
    print(" 地址   : %s" % url)
    print(" 运行 : %s" % sys.executable)
    print(" 根目录 : %s" % INITIAL_ROOT)
    print("=" * 56)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    if no_window:
        print("服务已启动（--no-window），在浏览器中打开上面的地址。Ctrl+C 退出。")
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0

    proc = open_app_window(url)
    print("窗口已打开，关闭窗口即退出编辑器。")
    try:
        if proc is not None:
            proc.wait()
        else:
            while True:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("已退出。")
    return 0


INITIAL_ROOT = str(Path.cwd())
VERBOSE = False

if __name__ == "__main__":
    sys.exit(main())
