"""GrandeBanana: a small local image server on top of the Gemini web app (Google AI Pro / Ultra subscription).

One Google account, one Chrome profile, one queue. Programs (or you) send a prompt and get back the path of a
full-size picture (1536x2752 for 9:16, about 2752x1536 for 16:9).

How it works
- `grandebanana.py serve` runs under launchd in the GUI session, listening on 127.0.0.1:PORT. It must not be started
  from an SSH shell: on macOS a Chrome started there cannot open the login keychain and writes empty cookies over
  the profile's own.
- Drawing is browserless: gemini_web_api.py (the gemini-webapi library) with the account's cookie jar, a fresh
  temporary chat each time, full-size download. Requests are drawn one at a time.
- Chrome is only where the cookies come from: when the jar's session has turned into a guest one, headless Chrome
  opens the account's profile for a few seconds, the Google cookies are copied, and the drawing is asked again.
- Every 30 minutes the server checks the session and rotates the cookie (KEEPALIVE).
- `grandebanana draw "<prompt>" [--ref FILE] [--out PATH] [--ratio 9:16]` asks the server and prints one JSON line.
  Works over SSH too, since the server does the work.
Cookie values are never printed or logged.

Settings come from environment variables, or from <state>/config.json with the same names (environment wins; an
empty value counts as not set). A config.json that cannot be read, or a value that makes no sense, stops the
program with a message instead of running on defaults.
  GRANDEBANANA_STATE        state folder (default: ./state next to this file; environment only)
  GRANDEBANANA_ACCOUNT      a label for the account; names the cookie jar folder (default: "default")
  GRANDEBANANA_PORT         server port (default 18820)
  GRANDEBANANA_CHROME_PORT  headless Chrome debugging port (default 18821)
  GRANDEBANANA_CHROME       Chrome binary (default: /Applications/Google Chrome.app/...)
  GRANDEBANANA_KEEPALIVE_MINUTES   minutes between session checks (default 30)
  GRANDEBANANA_LIMIT_REST_MINUTES  minutes of rest after the image limit is hit (default 60)
  GRANDEBANANA_NOTICE_GAP_HOURS    one notice per kind at most this often (default 6)
  GRANDEBANANA_NOTIFY_URL   optional: POST {"title", "body", "tag", "urgent"} here for each notice (the limit is
                            hit, the sign-in drops, Chrome does not answer, the session cannot be checked)
  GRANDEBANANA_NOTIFY_KEY_FILE, GRANDEBANANA_NOTIFY_KEY_HEADER
                            optional: send the file's content in that header (default "Authorization: Bearer ...")
  GRANDEBANANA_NOTIFY_COMMAND
                            optional: a command run for each notice (a string split like a shell line; in
                            config.json also a list). It gets the notice as JSON on stdin and in
                            GRANDEBANANA_NOTICE_KIND / _TITLE / _BODY
Notices are written to the log whether or not a hook is set.
  GRANDEBANANA_API_SCRIPT, GRANDEBANANA_API_PYTHON
                            for tests: another script, or another interpreter, in place of gemini_web_api.py and
                            the Python that runs this file
"""
import argparse
import base64
import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# ---------------------------------------------------------------- settings

DEFAULTS = {
    "GRANDEBANANA_ACCOUNT": "default",
    "GRANDEBANANA_PORT": 18820,
    "GRANDEBANANA_CHROME_PORT": 18821,
    "GRANDEBANANA_CHROME": DEFAULT_CHROME,
    "GRANDEBANANA_KEEPALIVE_MINUTES": 30,
    "GRANDEBANANA_LIMIT_REST_MINUTES": 60,
    "GRANDEBANANA_NOTICE_GAP_HOURS": 6,
    "GRANDEBANANA_NOTIFY_URL": "",
    "GRANDEBANANA_NOTIFY_KEY_FILE": "",
    "GRANDEBANANA_NOTIFY_KEY_HEADER": "Authorization",
    "GRANDEBANANA_NOTIFY_COMMAND": "",
    "GRANDEBANANA_API_SCRIPT": "",
    "GRANDEBANANA_API_PYTHON": "",
}
LOWEST = {"GRANDEBANANA_PORT": 1, "GRANDEBANANA_CHROME_PORT": 1, "GRANDEBANANA_KEEPALIVE_MINUTES": 1}


def _coerce(name, value):
    """A setting's value in the type of its default; ValueError when it makes no sense."""
    default = DEFAULTS[name]
    if isinstance(default, bool):
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(f"{name} must be a whole number")
        number = int(value)
        if number < LOWEST.get(name, 0) or (name.endswith("PORT") and number > 65535):
            raise ValueError(f"{name} out of range")
        return number
    if name == "GRANDEBANANA_NOTIFY_COMMAND" and isinstance(value, list):
        return [str(v) for v in value]
    return str(value)


def load_settings(environ=None):
    """The settings in force: defaults, then <state>/config.json, then the environment. SystemExit on a bad one."""
    environ = os.environ if environ is None else environ
    state = os.path.abspath(os.path.expanduser(environ.get("GRANDEBANANA_STATE") or os.path.join(HOME, "state")))
    path, stored = os.path.join(state, "config.json"), {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"grandebanana: cannot read {path}: {exc}") from exc
        if not isinstance(stored, dict):
            raise SystemExit(f"grandebanana: {path} must hold one JSON object")
        for name in stored:
            if name not in DEFAULTS:
                print(f"grandebanana: unknown setting {name!r} in {path} (ignored)", file=sys.stderr)
    values = {"GRANDEBANANA_STATE": state, "_file": path if os.path.isfile(path) else ""}
    for name, default in DEFAULTS.items():
        source, value = "the environment", environ.get(name)
        if not value:
            source, value = path, stored.get(name)
        if value is None or value == "":
            values[name] = default
            continue
        try:
            values[name] = _coerce(name, value)
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"grandebanana: bad value for {name} in {source}: {value!r}") from exc
    return values


def configure(settings=None):
    """Set the module's paths and numbers from settings (load_settings() when None; a dict is laid over the defaults)."""
    global SETTINGS, STATE, ACCOUNT, PROFILE, JAR_DIR, OUT, LOG, NOTICES, LIMIT_FILE, API_SCRIPT, API_PYTHON
    global PORT, CHROME_PORT, CHROME, NOTIFY_URL, NOTIFY_KEY_FILE, NOTIFY_KEY_HEADER, NOTIFY_COMMAND
    global LIMIT_REST, KEEPALIVE, NOTICE_GAP
    SETTINGS = load_settings() if settings is None else {"GRANDEBANANA_STATE": os.path.join(HOME, "state"), **DEFAULTS, **settings}
    STATE = os.path.abspath(os.path.expanduser(SETTINGS["GRANDEBANANA_STATE"]))
    ACCOUNT = SETTINGS["GRANDEBANANA_ACCOUNT"]
    if ACCOUNT != os.path.basename(ACCOUNT) or ACCOUNT[:1] in ("", ".", "-"):  # it names a folder and is passed on as an argument
        raise SystemExit(f"grandebanana: GRANDEBANANA_ACCOUNT must be a plain folder name, not {ACCOUNT!r}")
    PROFILE = os.path.join(STATE, "chrome-profile")
    JAR_DIR = os.path.join(STATE, "jar")  # gemini_web_api keeps <JAR_DIR>/<ACCOUNT>/cookies.json
    OUT = os.path.join(STATE, "out")
    LOG = os.path.join(STATE, "log.jsonl")
    NOTICES = os.path.join(STATE, "notices.json")
    LIMIT_FILE = os.path.join(STATE, "limit.json")
    API_SCRIPT = os.path.expanduser(SETTINGS["GRANDEBANANA_API_SCRIPT"]) or os.path.join(HOME, "gemini_web_api.py")
    API_PYTHON = os.path.expanduser(SETTINGS["GRANDEBANANA_API_PYTHON"]) or sys.executable
    PORT, CHROME_PORT = int(SETTINGS["GRANDEBANANA_PORT"]), int(SETTINGS["GRANDEBANANA_CHROME_PORT"])
    # Keep Chrome on the version the profile was signed in with: an auto-updated Chrome can come up signed out.
    CHROME = os.path.expanduser(SETTINGS["GRANDEBANANA_CHROME"])
    NOTIFY_URL = SETTINGS["GRANDEBANANA_NOTIFY_URL"]
    NOTIFY_KEY_FILE = os.path.expanduser(SETTINGS["GRANDEBANANA_NOTIFY_KEY_FILE"])
    NOTIFY_KEY_HEADER = SETTINGS["GRANDEBANANA_NOTIFY_KEY_HEADER"]
    NOTIFY_COMMAND = SETTINGS["GRANDEBANANA_NOTIFY_COMMAND"]
    LIMIT_REST = int(SETTINGS["GRANDEBANANA_LIMIT_REST_MINUTES"]) * 60
    KEEPALIVE = int(SETTINGS["GRANDEBANANA_KEEPALIVE_MINUTES"]) * 60
    NOTICE_GAP = int(SETTINGS["GRANDEBANANA_NOTICE_GAP_HOURS"]) * 3600


TRIES = 3
BUDGET = 180
configure()

DRAW_LOCK = threading.Lock()


# ---------------------------------------------------------------- small helpers

def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(tmp, path)


def log(**fields):
    fields = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **fields}
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(fields, ensure_ascii=False) + "\n")
    except OSError:
        pass


NOTICE_TEXT = {
    "limit": ("GrandeBanana: image limit reached",
              "The {account} account hit its image limit. Resting for {rest} minutes. {detail}"),
    "login": ("GrandeBanana: Gemini sign-in dropped",
              "The {account} Gemini session cannot sign in: {detail}. Sign in to the profile again with "
              "`grandebanana login`."),
    "chrome": ("GrandeBanana: Chrome does not answer", "Cookies could not be refreshed from Chrome: {detail}"),
    "error": ("GrandeBanana: session check fails", "The Gemini session of {account} could not be checked: {detail}"),
}


def notice_hooks():
    """The names of the notice hooks that are set."""
    return [name for name, value in (("GRANDEBANANA_NOTIFY_URL", NOTIFY_URL), ("GRANDEBANANA_NOTIFY_COMMAND", NOTIFY_COMMAND))
            if value]


def notify(kind, detail=""):
    """Send one notice per kind at most every NOTICE_GAP through the hooks that are set (GRANDEBANANA_NOTIFY_URL,
    GRANDEBANANA_NOTIFY_COMMAND). Every notice is logged, hook or not; a hook that failed is tried again with the
    next notice. Never raises: a missed notice never breaks a picture."""
    try:
        seen = _read_json(NOTICES, {})
        if time.time() - float(seen.get(kind) or 0) < NOTICE_GAP:
            return
        title, body = NOTICE_TEXT.get(kind) or NOTICE_TEXT["error"]
        body = body.format(account=ACCOUNT, detail=detail, rest=LIMIT_REST // 60).strip()[:300]
        payload = {"title": title, "body": body, "tag": f"grandebanana-{kind}", "urgent": True}
        sent, errors = [], []
        if NOTIFY_URL:
            try:
                headers = {"Content-Type": "application/json"}
                if NOTIFY_KEY_FILE:
                    with open(NOTIFY_KEY_FILE, encoding="utf-8") as handle:
                        key = handle.read().strip()
                    headers[NOTIFY_KEY_HEADER] = f"Bearer {key}" if NOTIFY_KEY_HEADER.lower() == "authorization" else key
                request = urllib.request.Request(NOTIFY_URL, data=json.dumps(payload).encode(), headers=headers)
                urllib.request.urlopen(request, timeout=10).read()
                sent.append("url")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"url: {type(exc).__name__}")
        if NOTIFY_COMMAND:
            try:
                command = shlex.split(NOTIFY_COMMAND) if isinstance(NOTIFY_COMMAND, str) else list(NOTIFY_COMMAND)
                env = {**os.environ, "GRANDEBANANA_NOTICE_KIND": kind, "GRANDEBANANA_NOTICE_TITLE": title,
                       "GRANDEBANANA_NOTICE_BODY": body}
                subprocess.run(command, input=json.dumps({"kind": kind, **payload}, ensure_ascii=False), text=True,
                               env=env, capture_output=True, timeout=20, check=True)
                sent.append("command")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"command: {type(exc).__name__}")
        log(notice=kind, sent=sent, errors=errors, body=body)
        if sent or not errors:
            seen[kind] = time.time()
            _write_json(NOTICES, seen)
    except Exception:  # noqa: BLE001
        pass


def limited():
    return float(_read_json(LIMIT_FILE, {}).get("until") or 0) > time.time()


# ---------------------------------------------------------------- Chrome: only where the cookies come from

def _cdp(path="json/version"):
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{CHROME_PORT}/{path}", timeout=3).read())


def _running():
    try:
        _cdp()
        return True
    except Exception:  # noqa: BLE001
        return False


def _user_agent():
    try:
        out = subprocess.run([CHROME, "--version"], capture_output=True, text=True, timeout=10).stdout
        major = re.search(r"(\d+)\.", out).group(1)
    except Exception:  # noqa: BLE001
        major = "158"
    return ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def _start_browser():
    subprocess.Popen(
        [CHROME, "--headless=new", f"--user-data-dir={PROFILE}", f"--remote-debugging-port={CHROME_PORT}", "--no-first-run",
         "--no-default-browser-check", "--window-size=1400,1000", f"--user-agent={_user_agent()}", "https://gemini.google.com/app"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(25):
        time.sleep(1)
        if _running():
            time.sleep(4)
            return True
    return False


class _Reader:
    """Reads from a socket under one deadline for the whole DevTools call (not per read)."""
    LIMIT = 64 << 20  # no single answer of ours comes near this

    def __init__(self, sock, deadline):
        self.sock, self.deadline, self.buffer = sock, deadline, bytearray()

    def _fill(self):
        left = self.deadline - time.time()
        if left <= 0:
            raise TimeoutError("Chrome did not answer in time")
        self.sock.settimeout(left)
        piece = self.sock.recv(1 << 16)
        if not piece:
            raise ConnectionError("Chrome closed the DevTools connection")
        self.buffer += piece

    def read(self, count):
        if count > self.LIMIT:
            raise ConnectionError(f"a {count}-byte DevTools frame")
        while len(self.buffer) < count:
            self._fill()
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def readline(self):
        while b"\n" not in self.buffer:
            if len(self.buffer) > 1 << 16:
                raise ConnectionError("no WebSocket upgrade")
            self._fill()
        end = self.buffer.index(b"\n") + 1
        line = bytes(self.buffer[:end])
        del self.buffer[:end]
        return line


def _frame(opcode, payload):
    """One masked client frame (RFC 6455)."""
    size = len(payload)
    if size < 126:
        head = bytes([0x80 | opcode, 0x80 | size])
    elif size < 65536:
        head = bytes([0x80 | opcode, 0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, 0x80 | 127]) + size.to_bytes(8, "big")
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def cdp(method, params=None, timeout=20):
    """One Chrome DevTools call on the browser endpoint of CHROME_PORT. A minimal WebSocket client (stdlib only):
    one masked text frame out, then frames in (fragments joined, events skipped, pings answered) until the answer
    with our id. The timeout covers the whole call."""
    url = urllib.parse.urlsplit(_cdp()["webSocketDebuggerUrl"])
    deadline = time.time() + timeout
    with socket.create_connection((url.hostname, url.port or 80), timeout=min(5, timeout)) as sock:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {url.path or '/'} HTTP/1.1\r\nHost: {url.hostname}:{url.port or 80}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        reader = _Reader(sock, deadline)
        status = reader.readline()
        if b" 101" not in status:
            raise ConnectionError(f"no WebSocket upgrade: {status[:60]!r}")
        while reader.readline() not in (b"\r\n", b"\n", b""):
            pass
        sock.sendall(_frame(1, json.dumps({"id": 1, "method": method, "params": params or {}}).encode()))
        message = b""
        while True:
            first, second = reader.read(2)
            size = second & 0x7F
            if size == 126:
                size = int.from_bytes(reader.read(2), "big")
            elif size == 127:
                size = int.from_bytes(reader.read(8), "big")
            mask = reader.read(4) if second & 0x80 else None
            data = reader.read(size)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            opcode = first & 0x0F
            if opcode == 8:
                raise ConnectionError("Chrome closed the DevTools connection")
            if opcode == 9:
                sock.sendall(_frame(10, data))
                continue
            if opcode not in (0, 1, 2):
                continue
            message += data
            if len(message) > _Reader.LIMIT:
                raise ConnectionError("an oversized DevTools message")
            if not first & 0x80:
                continue
            answer, message = json.loads(message), b""
            if answer.get("id") == 1:
                if answer.get("error"):
                    raise RuntimeError(str(answer["error"].get("message"))[:80])
                return answer.get("result") or {}


def _psid_count():
    import sqlite3

    try:
        db = sqlite3.connect(f"file:{PROFILE}/Default/Cookies?immutable=1", uri=True)
        try:
            return db.execute("select count(*) from cookies where host_key like '%google.com' and name like '%PSID%'").fetchone()[0]
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return -1


def _google(domain):
    """google.com itself or a subdomain of it (endswith("google.com") would also let notgoogle.com through)."""
    domain = (domain or "").lstrip(".").lower()
    return domain == "google.com" or domain.endswith(".google.com")


def export_cookies():
    """Copy the account's Google cookies out of its Chrome profile into the jar; True when the profile is signed in.
    A copy of the cookie store is taken first and put back if the sign-in cookies went missing."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    store = f"{PROFILE}/Default/Cookies"
    started_here, backup, before = not _running(), None, -1
    if started_here:
        before = _psid_count()
        backup = os.path.join(STATE, ".cookies-backup")
        try:
            shutil.copy2(store, backup)
        except OSError:
            backup = None
        if not _start_browser():
            return False
    try:
        cookies = cdp("Storage.getCookies").get("cookies") or []
    except Exception:  # noqa: BLE001
        cookies = []
    finally:
        if started_here:
            try:
                cdp("Browser.close", timeout=5)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)
            if backup:
                if 0 <= _psid_count() < before:
                    shutil.copy2(backup, store)
                os.remove(backup)
    jar = [{"name": c["name"], "value": c["value"], "domain": c.get("domain", ""), "path": c.get("path") or "/"}
           for c in cookies if _google(c.get("domain", ""))]
    if not any(c["name"] == "__Secure-1PSID" for c in jar):
        return False
    folder = os.path.join(JAR_DIR, ACCOUNT)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{folder}/.cookies-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"cookies": jar, "rotated": time.time(), "saved": time.time(), "from": "chrome"}, handle)
    os.chmod(tmp, 0o600)
    os.replace(tmp, f"{folder}/cookies.json")
    return True


# ---------------------------------------------------------------- drawing

def _api(args, timeout):
    env = {**os.environ, "GRANDEBANANA_JAR_DIR": JAR_DIR}
    try:
        run = subprocess.run([API_PYTHON, API_SCRIPT, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=timeout, env=env)
        lines = (run.stdout or "").strip().splitlines()
        return json.loads(lines[-1]) if lines else {"ok": False, "broken": True, "why": f"no answer (exit {run.returncode})"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "broken": True, "why": "timed out"}
    except ValueError:
        return {"ok": False, "broken": True, "why": "unreadable answer"}
    except OSError as exc:
        return {"ok": False, "broken": True, "why": f"cannot run {API_PYTHON} {API_SCRIPT}: {exc.strerror or exc}"}


def draw(prompt, out=None, aspect=None, label="", files=()):
    """{"ok": True, "path": ...} or {"ok": False, "why": ...}. One at a time."""
    with DRAW_LOCK:
        started = time.time()  # the budget starts when this request's turn comes, not while it waits in the queue
        if limited():
            result = {"ok": False, "limit": True, "why": "image limit reached, resting"}
            log(label=label, ok=False, why=result["why"], seconds=0)
            return result
        files = [os.path.abspath(os.path.expanduser(str(f))) for f in (files or [])]
        missing = [f for f in files if not os.path.isfile(f)]
        if missing:
            result = {"ok": False, "why": f"reference not found on the server machine: {missing[0]}"}
            log(label=label, ok=False, why=result["why"], seconds=0)
            return result
        ratio = f", aspect ratio {aspect}" if aspect else ""
        if files:
            text = (f"Generate one image from the attached picture{'s' if len(files) > 1 else ''}{ratio}, following this "
                    f"request:\n\n{prompt}")
        else:
            text = f"Generate one image{ratio}.\n\n{prompt}"
        os.makedirs(OUT, exist_ok=True)
        if not out:
            slug = re.sub(r"[^a-z0-9]+", "-", (label or prompt[:40]).lower()).strip("-")[:40] or "image"
            out = os.path.join(OUT, f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.jpg")
        out = os.path.abspath(os.path.expanduser(out))
        os.makedirs(os.path.dirname(out), exist_ok=True)
        jar = os.path.join(JAR_DIR, ACCOUNT, "cookies.json")
        result = {"ok": False, "why": "not tried"}
        for again in (False, True):
            left = started + BUDGET - time.time()
            if left < 20:
                result = {"ok": False, "why": "no time left"}
                break
            if not os.path.exists(jar) and not export_cookies():
                result = {"ok": False, "why": "no signed-in cookies in the profile"}
                notify("login", result["why"])
                break
            fd, prompt_file = tempfile.mkstemp(prefix="grandebanana-prompt-")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            try:
                result = _api(["--profile", ACCOUNT, "--prompt-file", prompt_file, "--out", out, "--tries", str(TRIES),
                               "--budget", str(int(left))] + [arg for f in files for arg in ("--file", f)], left + 30)
            finally:
                os.remove(prompt_file)
            if result.get("need_cookies") and not again:
                if export_cookies():
                    continue
                result = {"ok": False, "why": "the profile is signed out"}
                notify("login", result["why"])
            break
        if result.get("limit"):
            _write_json(LIMIT_FILE, {"until": time.time() + LIMIT_REST})
            notify("limit", str(result.get("why") or "")[:120])
        if result.get("ok"):
            result = {"ok": True, "path": out, "full": result.get("full", False), "tries": result.get("tries")}
        else:
            result = {k: v for k, v in result.items() if k in ("ok", "why", "limit", "refused", "tries")}
        log(label=label, ok=result["ok"], why=result.get("why", ""), seconds=round(time.time() - started, 1),
            path=result.get("path", ""), full=result.get("full"), refs=len(files), prompt=prompt[:120])
        return result


def keepalive_once():
    if not DRAW_LOCK.acquire(blocking=False):
        return "busy"
    try:
        result = _api(["--check", ACCOUNT], 150)
        if result.get("ok"):
            state = f"ok/{result.get('rotation')}"
        elif result.get("need_cookies") and export_cookies():
            state = "refreshed from Chrome"
        else:
            state = f"SIGNED OUT ({str(result.get('why'))[:60]})"
            seen = _read_json(NOTICES, {})
            if seen.get("pending-login"):  # second failure in a row: a real sign-out
                notify("login", str(result.get("why"))[:80])
            else:
                seen["pending-login"] = time.time()
                _write_json(NOTICES, seen)
            log(keepalive=state)
            return state
        seen = _read_json(NOTICES, {})
        if seen.pop("pending-login", None) is not None:
            _write_json(NOTICES, seen)
        log(keepalive=state)
        return state
    finally:
        DRAW_LOCK.release()


# ---------------------------------------------------------------- server and client

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            self._send(200, {"ok": True, "busy": DRAW_LOCK.locked(), "limited": limited(), "account": ACCOUNT})
        else:
            self._send(404, {"ok": False})

    def do_POST(self):  # noqa: N802
        if self.headers.get("Origin") is not None:  # a browser page calling 127.0.0.1; the CLI client sends no Origin
            return self._send(403, {"ok": False, "why": "browser requests are refused"})
        if self.path not in ("/draw", "/ciz"):  # /ciz: the original Turkish name
            return self._send(404, {"ok": False})
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            prompt = str(data.get("prompt") or "").strip()
        except (ValueError, TypeError):
            return self._send(400, {"ok": False, "why": "bad request"})
        if not prompt:
            return self._send(400, {"ok": False, "why": "empty prompt"})
        self._send(200, draw(prompt, data.get("out"), data.get("aspect"), str(data.get("label") or ""), data.get("files") or []))

    def log_message(self, *args):
        pass


def serve():
    os.makedirs(STATE, exist_ok=True)
    lock = open(os.path.join(STATE, ".serve.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one server

    def keeper():
        while True:
            time.sleep(KEEPALIVE)
            try:
                keepalive_once()
            except Exception as exc:  # noqa: BLE001
                log(keepalive=f"error {type(exc).__name__}")

    threading.Thread(target=keeper, daemon=True).start()
    log(server="started", port=PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


def client(argv):
    # Each option also answers to its original Turkish name (ciz --cikti --oran --etiket --referans).
    parser = argparse.ArgumentParser(prog="grandebanana draw")
    parser.add_argument("prompt", nargs="?", help="the prompt; read from stdin when left out")
    parser.add_argument("--out", "--cikti", dest="out", help="where to save the picture (.jpg); default <state>/out/")
    parser.add_argument("--ratio", "--oran", dest="ratio", help="e.g. 9:16, 16:9, 1:1; Gemini picks when left out")
    parser.add_argument("--label", "--etiket", dest="label", default="", help="a short name for the log (project)")
    parser.add_argument("--ref", "--referans", dest="ref", action="append", default=[],
                        help="an input picture (a path on the server machine; repeatable)")
    args = parser.parse_args(argv)
    prompt = args.prompt if args.prompt is not None else sys.stdin.read()
    body = json.dumps({"prompt": prompt, "out": os.path.abspath(args.out) if args.out else None, "aspect": args.ratio,
                       "label": args.label, "files": [os.path.abspath(f) for f in args.ref]}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}/draw", data=body, headers={"Content-Type": "application/json"})
    try:
        result = json.loads(urllib.request.urlopen(request, timeout=900).read())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "why": f"server: {exc}"}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def login():
    """Open the account's Chrome profile in a window to sign in to gemini.google.com once (or again)."""
    if _running():
        print(json.dumps({"ok": False, "why": "the profile's Chrome is already running; try again in a minute"}))
        return 2
    os.makedirs(PROFILE, exist_ok=True)
    subprocess.Popen([CHROME, f"--user-data-dir={PROFILE}", "--no-first-run", "--no-default-browser-check",
                      "https://gemini.google.com/app"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    print("Sign in to Google in the window that opened, check that Gemini answers, then quit that Chrome window.")
    return 0


USAGE = ('usage: grandebanana draw "<prompt>" [--ref picture.jpg] [--out file.jpg] [--ratio 9:16] [--label project]\n'
         "       grandebanana status | grandebanana login | grandebanana serve\n"
         "       (Turkish aliases: ciz, durum, --referans, --cikti, --oran, --etiket)")


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "serve":
        return serve()
    if command in ("draw", "ciz"):
        return client(sys.argv[2:])
    if command == "login":
        return login()
    if command in ("status", "durum"):
        try:
            print(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=5).read().decode())
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "why": f"server: {exc}"}))
            return 2
        return 0
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
