"""GrandeBanana: a small local image server on top of the Gemini web app (Google AI Pro / Ultra subscription).

One Google account, one Chrome profile, one queue per server. Programs (or you) send a prompt and get back the path
of a full-size picture (1536x2752 for 9:16, about 2752x1536 for 16:9). Several accounts run as several servers (one
state folder, port and launchd job each), listed in a pool file; the command line then sends each picture to an idle
account (see "Several accounts" below).

How it works
- `grandebanana.py serve` runs under launchd in the GUI session, listening on 127.0.0.1:PORT. It must not be started
  from an SSH shell: on macOS a Chrome started there cannot open the login keychain and writes empty cookies over
  the profile's own.
- Drawing is browserless first: gemini_web_api.py (the gemini-webapi library) with the account's cookie jar, a fresh
  temporary chat each time, full-size download. Requests are drawn one at a time.
- When the library cannot draw a request (Gemini's error notice, a hang, a broken call: the web app no longer uses
  the call the library sends, and in spells only the page itself draws), that one request is drawn through the real
  page: headless Chrome opens the account's profile, gemini_web_chrome.py types the prompt into gemini.google.com
  and saves the picture with the page's own Download button, and Chrome is ended again. No Chrome stays open.
- Chrome is also where the cookies come from: when the jar's session has turned into a guest one, headless Chrome
  opens the account's profile for a few seconds, the Google cookies are copied, and the drawing is asked again.
  The Chrome that a copy or a page drawing starts is always ended again, whatever happens to it.
- Every 30 minutes the server checks the session and rotates the cookie (KEEPALIVE).
- `grandebanana draw "<prompt>" [--ref FILE] [--out PATH] [--ratio 9:16]` asks the server and prints one JSON line.
  Works over SSH too, since the server does the work.
- `grandebanana status` prints one JSON report: whether the session is signed in right now (a real, read-only
  check), the last draw, the last keep-alive and cookie copy, whether a Chrome holds the profile, the limit rest and
  the jar's age. The server keeps the latest of each in <state>/last.json.
Cookie values are never printed or logged.

Settings come from environment variables, or from <state>/config.json with the same names (environment wins; an
empty value counts as not set). A config.json that cannot be read, or a value that makes no sense, stops the
program with a message instead of running on defaults.
  GRANDEBANANA_STATE        state folder (default: ./state next to this file; environment only)
  GRANDEBANANA_ACCOUNT      a label for the account; names the cookie jar folder (default: "default")
  GRANDEBANANA_PORT         server port (default 18820)
  GRANDEBANANA_CHROME_PORT  headless Chrome debugging port (default 18821)
  GRANDEBANANA_CHROME       Chrome binary (default: /Applications/Google Chrome.app/...)
  GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE
                            1 lets a Chrome of another version than the one that last opened the profile open it
                            (default: such a Chrome is refused, since it can come up signed out)
  GRANDEBANANA_CHROME_DRAW  0 switches the drawing through the real page off: what the library cannot draw then
                            fails (default: on)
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
  GRANDEBANANA_API_SCRIPT, GRANDEBANANA_API_PYTHON, GRANDEBANANA_CHROME_SCRIPT
                            for tests: another script, or another interpreter, in place of gemini_web_api.py and
                            the Python that runs this file, and another script in place of gemini_web_chrome.py
                            (environment only: config.json cannot name a program for the server to run in their
                            place)
Notices are written to the log whether or not a hook is set. Details: README.md.

Several accounts
- One server per account, each with its own state folder (config.json with its own GRANDEBANANA_ACCOUNT,
  GRANDEBANANA_PORT and GRANDEBANANA_CHROME_PORT), Chrome profile and launchd job. One Google account is never in
  two of them.
- The pool file (GRANDEBANANA_POOL, environment only; default pool.json next to this file) lists their state
  folders: {"instances": ["state", "state-second"]} (relative to the pool file's folder, or absolute). Two instances
  that share an account, a state folder or a port stop the command with a message.
- `grandebanana draw` (and `ask`) without --account sends the request to an idle account: one that answers, is not
  resting after its limit, is signed in and has the model asked for; of those the one with the most Gemini credits
  left (as its last request read them), then the fewest pictures in the last 5 hours. When every such account is
  busy, the request waits in the pool's line (.pool-line.json, first come first served) for the first one that is
  free. When that account hits its limit, turns out signed out or does not answer, the next one gets the request. `--account NAME` (`--hesap`) sends it to that account only. The answer names the "account".
  This happens when the command's own state folder is in the pool and GRANDEBANANA_STATE is not set; with
  GRANDEBANANA_STATE set the command talks to that server only, as before.
- `grandebanana status` reports every account of the pool ("accounts"), `--account NAME` one of them.
- `grandebanana login --account NAME` opens that account's profile. A new instance's state folder may hold an empty
  file named awaiting-login: until the profile is signed in, its server neither starts Chrome nor sends notices,
  and the pool passes it over.
"""
import argparse
import base64
import contextlib
import fcntl
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
# Chrome on macOS clones its whole app bundle (~1.5 GB) into the user temp folder at every start and deletes it
# only on a clean Browser.close; a Chrome ended by a signal leaves the clone behind (1,600+ piled up on the server
# by 4 Dec 2026). This switch turns the clone off.
NO_CLONE = "--disable-features=MacAppCodeSignClone"

# ---------------------------------------------------------------- settings

DEFAULTS = {
    "GRANDEBANANA_ACCOUNT": "default",
    "GRANDEBANANA_PORT": 18820,
    "GRANDEBANANA_CHROME_PORT": 18821,
    "GRANDEBANANA_CHROME": DEFAULT_CHROME,
    "GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE": False,
    "GRANDEBANANA_CHROME_DRAW": True,
    "GRANDEBANANA_KEEPALIVE_MINUTES": 30,
    "GRANDEBANANA_LIMIT_REST_MINUTES": 60,
    "GRANDEBANANA_NOTICE_GAP_HOURS": 6,
    "GRANDEBANANA_ASKS_AT_ONCE": 1,
    "GRANDEBANANA_NOTIFY_URL": "",
    "GRANDEBANANA_NOTIFY_KEY_FILE": "",
    "GRANDEBANANA_NOTIFY_KEY_HEADER": "Authorization",
    "GRANDEBANANA_NOTIFY_COMMAND": "",
    "GRANDEBANANA_API_SCRIPT": "",
    "GRANDEBANANA_API_PYTHON": "",
    "GRANDEBANANA_CHROME_SCRIPT": "",
}
LOWEST = {"GRANDEBANANA_PORT": 1, "GRANDEBANANA_CHROME_PORT": 1, "GRANDEBANANA_KEEPALIVE_MINUTES": 1,
          "GRANDEBANANA_ASKS_AT_ONCE": 1}
ENV_ONLY = ("GRANDEBANANA_API_SCRIPT", "GRANDEBANANA_API_PYTHON", "GRANDEBANANA_CHROME_SCRIPT")  # never from config.json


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
    # The real path: the server and the command line must name the profile alike to find the Chrome that holds it.
    state = os.path.realpath(os.path.expanduser(environ.get("GRANDEBANANA_STATE") or os.path.join(HOME, "state")))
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
            if name in ENV_ONLY:
                print(f"grandebanana: {name} is read from the environment only; ignored in {path}", file=sys.stderr)
            elif name not in DEFAULTS:
                print(f"grandebanana: unknown setting {name!r} in {path} (ignored)", file=sys.stderr)
    values = {"GRANDEBANANA_STATE": state, "_file": path if os.path.isfile(path) else ""}
    for name, default in DEFAULTS.items():
        source, value = "the environment", environ.get(name)
        if not value and name not in ENV_ONLY:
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
    global SETTINGS, STATE, ACCOUNT, PROFILE, JAR_DIR, OUT, LOG, NOTICES, LIMIT_FILE, STATUS_FILE, API_SCRIPT, API_PYTHON
    global PORT, CHROME_PORT, CHROME, NOTIFY_URL, NOTIFY_KEY_FILE, NOTIFY_KEY_HEADER, NOTIFY_COMMAND
    global LIMIT_REST, KEEPALIVE, NOTICE_GAP, ALLOW_VERSION_CHANGE, CHROME_DRAW, CHROME_SCRIPT, AWAIT_FILE, USAGE_FILE
    global ASKS_AT_ONCE
    SETTINGS = load_settings() if settings is None else {"GRANDEBANANA_STATE": os.path.join(HOME, "state"), **DEFAULTS, **settings}
    STATE = os.path.realpath(os.path.expanduser(SETTINGS["GRANDEBANANA_STATE"]))
    ACCOUNT = SETTINGS["GRANDEBANANA_ACCOUNT"]
    if ACCOUNT != os.path.basename(ACCOUNT) or ACCOUNT[:1] in ("", ".", "-"):  # it names a folder and is passed on as an argument
        raise SystemExit(f"grandebanana: GRANDEBANANA_ACCOUNT must be a plain folder name, not {ACCOUNT!r}")
    PROFILE = os.path.join(STATE, "chrome-profile")
    JAR_DIR = os.path.join(STATE, "jar")  # gemini_web_api keeps <JAR_DIR>/<ACCOUNT>/cookies.json
    OUT = os.path.join(STATE, "out")
    LOG = os.path.join(STATE, "log.jsonl")
    NOTICES = os.path.join(STATE, "notices.json")
    LIMIT_FILE = os.path.join(STATE, "limit.json")
    STATUS_FILE = os.path.join(STATE, "last.json")  # the latest draw, good draw, keep-alive, session check and export
    AWAIT_FILE = os.path.join(STATE, "awaiting-login")  # a new instance whose profile has not been signed in yet
    USAGE_FILE = os.path.join(STATE, "usage.json")  # today's requests, pictures, failures and limit hits
    API_SCRIPT = os.path.expanduser(SETTINGS["GRANDEBANANA_API_SCRIPT"]) or os.path.join(HOME, "gemini_web_api.py")
    API_PYTHON = os.path.expanduser(SETTINGS["GRANDEBANANA_API_PYTHON"]) or sys.executable
    CHROME_SCRIPT = os.path.expanduser(SETTINGS["GRANDEBANANA_CHROME_SCRIPT"]) or os.path.join(HOME, "gemini_web_chrome.py")
    CHROME_DRAW = bool(SETTINGS["GRANDEBANANA_CHROME_DRAW"])
    PORT, CHROME_PORT = int(SETTINGS["GRANDEBANANA_PORT"]), int(SETTINGS["GRANDEBANANA_CHROME_PORT"])
    # Keep Chrome on the version the profile was signed in with: an auto-updated Chrome can come up signed out.
    CHROME = os.path.expanduser(SETTINGS["GRANDEBANANA_CHROME"])
    ALLOW_VERSION_CHANGE = bool(SETTINGS["GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE"])
    NOTIFY_URL = SETTINGS["GRANDEBANANA_NOTIFY_URL"]
    NOTIFY_KEY_FILE = os.path.expanduser(SETTINGS["GRANDEBANANA_NOTIFY_KEY_FILE"])
    NOTIFY_KEY_HEADER = SETTINGS["GRANDEBANANA_NOTIFY_KEY_HEADER"]
    NOTIFY_COMMAND = SETTINGS["GRANDEBANANA_NOTIFY_COMMAND"]
    LIMIT_REST = int(SETTINGS["GRANDEBANANA_LIMIT_REST_MINUTES"]) * 60
    KEEPALIVE = int(SETTINGS["GRANDEBANANA_KEEPALIVE_MINUTES"]) * 60
    NOTICE_GAP = int(SETTINGS["GRANDEBANANA_NOTICE_GAP_HOURS"]) * 3600
    ASKS_AT_ONCE = int(SETTINGS["GRANDEBANANA_ASKS_AT_ONCE"])
    SPELLS.clear()  # another account or state folder: nothing is known about its library yet


TRIES = 3  # the library's attempts at one request
BUDGET = 180  # seconds the library has for them (one attempt is cut off after 75, with input pictures after 100)
CHROME_TRIES = 2  # the real page's attempts at a request the library could not draw
CHROME_BUDGET = 170  # seconds the page has for them, Chrome's start included
VIAS = ("auto", "api", "chrome")  # a request's "via": the library first and the page when needed; only one of them
# 8 Dec 2026: the library's legacy call fails in spells that last hours (7 Dec from about 11:00 to 19:00 UTC it drew
# almost nothing but very short prompts; Known issues in README.md). An "auto" request in such a spell spent up to
# three minutes on error notices before its page drawing. Once SPELL_FAILS library turns in a row within SPELL_WINDOW
# seconds ended in an error notice, a hang or a broken call, "auto" requests skip the library for SPELL_REST seconds
# and go to the page at once; the first one after that asks the library again. "api" and "chrome" requests are not
# affected. SPELL_FAILS 0 switches it off. Kept per caller (the first word of the label: "bot-photo" and
# "bot-redraw" are one caller, "film-..." another): on 8 Dec the old call failed on one caller's
# scenes while it drew another caller's scenes in 25-31 s, so one caller's spell must not send the others'
# requests to the page.
SPELL_FAILS = 2
SPELL_WINDOW = 1800
SPELL_REST = 1200
QUICK_SECONDS = 45  # the one library attempt of an "auto" request after a failure (a good library draws in 20-40 s)
SPELLS = {}  # caller -> {"fails": [library failure times], "until": when its page-first spell ends}; under DRAW_LOCK
configure()

DRAW_LOCK = threading.Lock()
# 12 Dec 2026: the requests waiting for DRAW_LOCK take their turns in the order they came (a plain lock lets any
# waiter in, and the one polling for its cancel let a later request overtake an earlier one).
LINE = []
LINE_COND = threading.Condition()
STATUS_LOCK = threading.Lock()
PROBE_LOCK = threading.Lock()
PROBE_FRESH = 60  # seconds a session check stays good enough for `grandebanana status`
EXPORTING = threading.Event()
SERVER_STARTED = 0.0
QUEUE = [0]  # draw requests in this server now, drawing or waiting for their turn (shown as "queue")
QUEUE_LOCK = threading.Lock()
# 12 Dec 2026: questions may share the account's turn. Up to ASKS_AT_ONCE of them run at the same time, each in its own
# fresh chat; together they hold DRAW_LOCK and the last one out lets it go. Drawings, the keep-alive and cookie copies
# still take the account alone, and a request waiting at the head of the line stops later questions from joining.
# A test on one Ultra account (3 short questions at once, then 2 of 100-170 KB): all answered, no warning, the session
# stayed signed in. 1 (the default) keeps one Gemini request of the account at a time.
ASKING = [0]  # questions running now under the shared DRAW_LOCK (changed under LINE_COND)
# 8 Dec 2026: a caller that no longer waits can call its request off. A /draw may carry an "id"; POST /cancel
# {"id": ...}, or that caller hanging up, ends it: still waiting for its turn, it is answered at once without going
# to Gemini; already drawing, its library or page step is ended and the next request starts. Before this, a request
# its caller had given up on (a bot takes the first of several accounts to draw a photo) kept the account busy for
# up to three more minutes, and every request behind it waited. A /draw without an id works exactly as before.
CANCELLED = {}  # request id -> when it was called off; kept CANCEL_KEEP seconds, since a /cancel may beat its /draw
CANCEL_LOCK = threading.Lock()
CANCEL_KEEP = 900
CANCEL_POLL = 0.5  # how often a running step looks whether its request was called off
CANCEL_GRACE = 10  # seconds a called-off step gets for its own clean-up (SIGTERM) before it is killed
CANCELLED_WHY = "called off by the caller"
RECENT = 5 * 3600  # Gemini's usage window: "pictures_5h" counts the pictures of the last five hours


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


def usage():
    """Today's counts of this account: {"day", "requests", "pictures", "failed", "limit_hits", "pictures_5h"}."""
    data = _read_json(USAGE_FILE, {})
    data = data if isinstance(data, dict) else {}
    day = time.strftime("%Y-%m-%d")
    counts = {name: int(data.get(name) or 0) if data.get("day") == day else 0
              for name in ("requests", "pictures", "failed", "limit_hits")}
    recent = [t for t in data.get("recent") or [] if isinstance(t, (int, float)) and time.time() - t < RECENT]
    return {"day": day, **counts, "pictures_5h": len(recent), "recent": recent}


def count_request(result):
    """Count one request that went to Gemini (under DRAW_LOCK: one writer at a time)."""
    data = usage()
    data["requests"] += 1
    if result.get("ok"):
        data["pictures"] += 1
        data["recent"].append(time.time())
    else:
        data["failed"] += 1
    if result.get("limit"):
        data["limit_hits"] += 1
    data.pop("pictures_5h")
    with contextlib.suppress(OSError):
        _write_json(USAGE_FILE, data)


def profile_accounts(profile=None):
    """The Google accounts the Chrome profile is signed in to (from its Preferences; lower case), [] when none or
    unknown. Read only: the profile is never opened for this."""
    data = _read_json(os.path.join(profile or PROFILE, "Default", "Preferences"), {})
    found = data.get("account_info") if isinstance(data, dict) else None
    return [str(a["email"]).lower() for a in found or [] if isinstance(a, dict) and a.get("email")]


def account_key(name):
    """An account as compared across instances: lower case, without its @domain."""
    return str(name or "").strip().lower().split("@")[0]


def twin_instance(accounts):
    """The other pool instance whose profile is signed in to one of these accounts: (its state, the account), or
    None. One Google account is never in two instances."""
    keys = {account_key(a) for a in accounts}
    for state in pool_states():
        if state == STATE:
            continue
        shared = keys & {account_key(a) for a in profile_accounts(os.path.join(state, "chrome-profile"))}
        if shared:
            return state, sorted(shared)[0]
    return None


def awaiting_login():
    """Why this instance waits for its first sign-in, or None. Only while <state>/awaiting-login exists (a new
    instance): its server then starts no Chrome and sends no notices. The file goes once the profile is signed in to
    a Google account that no other instance has and no Chrome holds the profile any more."""
    if not os.path.exists(AWAIT_FILE):
        return None
    login_hint = f"sign in with `grandebanana login --account {ACCOUNT}` in a Terminal window on this machine"
    accounts = profile_accounts()
    if not accounts:
        return f"{ACCOUNT} is not signed in yet: {login_hint}"
    twin = twin_instance(accounts)
    if twin:
        return (f"the profile of {ACCOUNT} is signed in to {twin[1]}, which the instance in {twin[0]} already has; "
                f"one account, one instance: sign out there or here")
    if ACCOUNT != "default" and account_key(ACCOUNT) not in {account_key(a) for a in accounts}:
        return f"the profile of {ACCOUNT} is signed in to {', '.join(accounts)}, not to {ACCOUNT}: {login_hint}"
    if chrome_holder():
        return f"{ACCOUNT}: the profile is still open in Chrome; quit that Chrome (Cmd+Q) to finish the sign-in"
    with contextlib.suppress(FileNotFoundError):
        os.remove(AWAIT_FILE)
    log(login=f"first sign-in found ({', '.join(accounts)}); waiting no more")
    return None


def remember(**events):
    """Keep the latest event of each kind in STATUS_FILE, for `grandebanana status`."""
    with STATUS_LOCK:
        data = _read_json(STATUS_FILE, {})
        for name, value in events.items():
            data[name] = {"at": time.time(), **value}
        try:
            _write_json(STATUS_FILE, data)
        except OSError:
            pass


def session_from(answer, source):
    """What an answer of gemini_web_api.py (draw, --check or --probe) says about the session:
    {"state": "signed-in" | "guest" | "no-cookies" | "error", "status", "why", "source"}."""
    status = str(answer.get("status") or "")
    if answer.get("ok"):
        return {"state": "signed-in", "status": status or "AVAILABLE", "source": source}
    if status == "NO_COOKIES":
        state = "no-cookies"
    elif status == "INIT_ERROR" or not (status or answer.get("need_cookies")):
        state = "error"  # the check itself could not run: no network, a changed page, a broken script
    else:  # UNAUTHENTICATED and the like (a guest session), or the sign-in was refused
        state = "guest"
    return {"state": state, "status": status, "why": str(answer.get("why") or "")[:160], "source": source}


# ---------------------------------------------------------------- Chrome: only where the cookies come from
#
# A Chrome that an export starts can be paused from outside before it answers (a memory guard sending SIGSTOP, for
# one). An export that gave up on it and returned would leave it holding the profile for hours; later exports would
# read stale cookies out of it and every draw would fail as a guest while the profile itself is still signed in.
# So an export always ends the Chrome it started (on every path, a failed start included), a headless Chrome of ours
# left over from earlier is closed and started afresh instead of being read, and a stopped or hung Chrome is named as
# such instead of being reported as a sign-out.

CHROME_WAIT = 25  # seconds a started Chrome has to answer on its debugging port
CHROME_SETTLE = 4  # seconds the start page gets to load (it refreshes the account's cookies) before they are read
NAVIGATE_WAIT = 5  # the same for a Chrome that was already open, after it is asked to load the app
CHROME_STARTED = []  # the Popen of the Chrome an export is running now, ended if the server is stopped meanwhile
STORE_LOCK = threading.Lock()  # held while the cookie store is put back: one at a time, and the server waits for it


def _fail(kind, why):
    """A failed export: kind "login" (the profile is signed out) or "chrome" (Chrome itself is the trouble)."""
    return {"ok": False, "kind": kind, "why": why}


def _etime(text):
    """ps etime ([[dd-]hh:]mm:ss) in seconds."""
    days, _, rest = text.strip().rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def _processes():
    """Every process as {pid, ppid, pgid, uid, stat, age, command}; [] when ps fails."""
    try:
        out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,pgid=,uid=,stat=,etime=,command="], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return []
    found = []
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        try:
            found.append({"pid": int(parts[0]), "ppid": int(parts[1]), "pgid": int(parts[2]), "uid": int(parts[3]),
                          "stat": parts[4], "age": _etime(parts[5]), "command": parts[6]})
        except ValueError:
            continue
    return found


def _proc_stat(pid):
    """The ps state letters of one process (S, R, T = stopped, Z = zombie...), or None when it is gone."""
    try:
        out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def chrome_holder():
    """The Chrome that has the account's profile open, or None:
    {pid, pgid, stat, age, stopped: [pids of it and its helpers in state T], has_port, ours}.
    "ours" means started by this tool (headless, on CHROME_PORT); only such a Chrome is ever closed by it.
    Only this user's processes count: another user's process that merely names the profile cannot hold it."""
    flag = re.compile(re.escape(f"--user-data-dir={PROFILE}") + r"(?=\s|$)")
    port = re.compile(re.escape(f"--remote-debugging-port={CHROME_PORT}") + r"(?=\s|$)")
    processes = [p for p in _processes() if p["uid"] == os.getuid()]
    mains = [p for p in processes if flag.search(p["command"]) and "--type=" not in p["command"]]
    if not mains:
        return None
    main = max(mains, key=lambda p: p["age"])
    family = [p for p in processes if p["pid"] == main["pid"] or p["ppid"] == main["pid"]
              or (main["pgid"] == main["pid"] and p["pgid"] == main["pgid"])]
    has_port = bool(port.search(main["command"]))
    return {"pid": main["pid"], "pgid": main["pgid"], "stat": main["stat"], "age": main["age"],
            "stopped": sorted(p["pid"] for p in family if "T" in p["stat"]),
            "has_port": has_port, "ours": "--headless" in main["command"] and has_port}


def describe_chrome(holder):
    if not holder["stopped"]:
        state = "running"
    elif holder["pid"] in holder["stopped"]:
        state = "stopped (state T: paused, e.g. by a memory guard)"
    else:
        state = f"a helper is stopped (pid {', '.join(map(str, holder['stopped']))})"
    return f"pid {holder['pid']}, {state}, up {_ago(holder['age'])}"


def _cdp(path="json/version", timeout=3):
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{CHROME_PORT}/{path}", timeout=timeout).read())


def _running():
    """True when something answers as Chrome on CHROME_PORT."""
    try:
        _cdp()
        return True
    except Exception:  # noqa: BLE001
        return False


def _listens(pid):
    """Whether the process pid is the one that listens on CHROME_PORT: True, False, or None when lsof cannot be asked.
    Something answering on the port is not enough: it may be another program, or a Chrome on another profile."""
    try:
        run = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{CHROME_PORT}", "-sTCP:LISTEN", "-Fp"],
                             capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001
        return None
    return f"p{pid}" in run.stdout.split()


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


def _chrome_version():
    try:
        out = subprocess.run([CHROME, "--version"], capture_output=True, text=True, timeout=10).stdout
        return re.search(r"(\d+(?:\.\d+)+)", out).group(1)
    except Exception:  # noqa: BLE001
        return ""


def chrome_versions():
    """(version of the Chrome in the settings, version that last opened the profile); "" where unknown."""
    try:
        with open(os.path.join(PROFILE, "Last Version"), encoding="utf-8") as handle:
            last = handle.read().strip()
    except OSError:
        last = ""
    return _chrome_version(), last


def _version_problem():
    """Why Chrome must not open the profile now, or None: it is not the version that last opened it."""
    if ALLOW_VERSION_CHANGE:
        return None
    have, last = chrome_versions()
    if last and not have:
        return f"the version of {CHROME} could not be read, and the profile was last opened by Chrome {last}"
    if have and last and have != last:
        return (f"{CHROME} is Chrome {have} but the profile was last opened by Chrome {last}; a Chrome of another "
                "version can come up signed out of the profile. Point GRANDEBANANA_CHROME at the Chrome that signed in, "
                "or open the profile once with `grandebanana login` to go on with this one, or set "
                "GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE=1")
    return None


def _user_agent():
    major = (_chrome_version() or "158").split(".")[0]
    return ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def _start_browser():
    """Start the headless Chrome on the profile. Returns its Popen; the caller must end it (stop_chrome)."""
    return subprocess.Popen(
        [CHROME, "--headless=new", NO_CLONE, f"--user-data-dir={PROFILE}", f"--remote-debugging-port={CHROME_PORT}", "--no-first-run",
         "--no-default-browser-check", "--window-size=1400,1000", f"--user-agent={_user_agent()}", "https://gemini.google.com/app"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _wait_for(proc):
    """None once the Chrome just started answers on its port; otherwise why it did not."""
    end = time.time() + CHROME_WAIT
    while time.time() < end:
        time.sleep(0.25)
        code = proc.poll()
        if code is not None:
            return f"Chrome exited at once (exit {code}); is the profile open in another Chrome?"
        if _running():
            if _listens(proc.pid) is False:  # the port was taken meanwhile: never read whatever else answers on it
                return (f"port {CHROME_PORT} is answered by another program, not by the Chrome just started "
                        f"(pid {proc.pid}); does another install use the same GRANDEBANANA_CHROME_PORT?")
            time.sleep(CHROME_SETTLE)
            return None
    stat = _proc_stat(proc.pid) or "?"
    if "T" in stat:
        return (f"Chrome is stopped/unresponsive (pid {proc.pid}, state T: paused, e.g. by a memory guard); "
                f"no answer within {CHROME_WAIT} s")
    return f"Chrome is unresponsive (pid {proc.pid}, state {stat}): no answer on port {CHROME_PORT} within {CHROME_WAIT} s"


def _gone(pid, proc=None):
    if proc is not None:
        return proc.poll() is not None
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return True
    except OSError:  # not our child
        pass
    stat = _proc_stat(pid)
    return stat is None or stat.startswith("Z")


def _signal(pid, pgid, sig):
    """Signal Chrome's whole process group when it leads one of its own (as started here), else the one process."""
    try:
        if pgid and pgid == pid and pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_chrome(pid, pgid=None, proc=None):
    """End a Chrome this tool started: Browser.close over DevTools, then SIGTERM, then SIGKILL to its process group.
    A paused (state T) Chrome can act on nothing but SIGKILL, so it gets that at once. True once it is gone."""
    def wait(seconds):
        end = time.time() + seconds
        while not _gone(pid, proc):
            if time.time() >= end:
                return False
            time.sleep(0.2)
        return True

    try:
        if _gone(pid, proc):
            return True
        if "T" not in (_proc_stat(pid) or ""):
            if _listens(pid) is not False:  # never ask whatever else answers on the port to close
                try:
                    cdp("Browser.close", timeout=5)
                except Exception:  # noqa: BLE001 - Chrome often drops the socket instead of answering
                    pass
                if wait(5):
                    return True
            _signal(pid, pgid, signal.SIGTERM)
            if wait(3):
                return True
        _signal(pid, pgid, signal.SIGKILL)
        return wait(5)
    finally:
        _end_group(pid, pgid)


def _end_group(pid, pgid):
    """After the main process: the helpers of a Chrome that led its own process group get two seconds to exit, a
    paused one none, then SIGKILL. (A helper paused from outside outlives the main process otherwise.)"""
    if not pgid or pgid != pid or pgid == os.getpgrp():
        return
    end = time.time() + 2
    while True:
        left = [p for p in _processes() if p["pgid"] == pgid and not p["stat"].startswith("Z")]
        if not left:
            return
        if time.time() >= end or any("T" in p["stat"] for p in left):
            break
        time.sleep(0.2)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _psid_count(store=None):
    """How many Google sign-in cookies a cookie store holds (the profile's own when none is named); -1 when it cannot
    be read."""
    import sqlite3

    try:
        path = urllib.parse.quote(store or os.path.join(PROFILE, "Default", "Cookies"))
        db = sqlite3.connect(f"file:{path}?immutable=1", uri=True)
        try:
            return db.execute("select count(*) from cookies where host_key like '%google.com' and name like '%PSID%'").fetchone()[0]
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return -1


STORE_SIDE_FILES = ("-journal", "-wal", "-shm")  # what SQLite keeps beside the cookie store


def _backup_store():
    """Copy the profile's cookie store and the files SQLite keeps beside it aside, before a Chrome opens the profile.
    The copy's path, or None when there is no store yet. A copy that an earlier cookie copy left and that cannot be
    settled yet stays the one to go back to."""
    store, backup = os.path.join(PROFILE, "Default", "Cookies"), os.path.join(STATE, ".cookies-backup")
    settle_store_backup()
    if os.path.exists(backup):
        return backup
    _drop_backup(backup)
    try:
        shutil.copy2(store, backup)
    except OSError:
        return None
    for side in STORE_SIDE_FILES:
        with contextlib.suppress(OSError):
            shutil.copy2(store + side, backup + side)
    return backup


def _drop_backup(backup):
    for side in ("",) + STORE_SIDE_FILES:
        with contextlib.suppress(OSError):
            os.remove(backup + side)


def _restore_store(backup):
    """Put the cookie store back as it was copied. Each file is written beside its place and moved over it in one step,
    so the store is never half written; a journal the Chrome just ended left behind goes too, since it belongs to the
    store being replaced and would be applied to the older one at the next start. Call it only once no Chrome has
    the profile open."""
    store = os.path.join(PROFILE, "Default", "Cookies")
    for side in STORE_SIDE_FILES + ("",):  # the store itself last
        if os.path.exists(backup + side):
            tmp = f"{store}{side}.restore-{os.getpid()}"
            try:
                shutil.copy2(backup + side, tmp)
                os.replace(tmp, store + side)
            finally:
                with contextlib.suppress(OSError):
                    os.remove(tmp)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.remove(store + side)


def _profile_processes():
    """This user's processes that name the profile: a Chrome and its helpers (the cookie store is written by one of
    the helpers). Zombies are left out."""
    flag = re.compile(re.escape(f"--user-data-dir={PROFILE}") + r"(?=\s|$)")
    return [p for p in _processes() if p["uid"] == os.getuid() and flag.search(p["command"]) and not p["stat"].startswith("Z")]


def settle_store_backup(wait=0):
    """Deal with the copy of the cookie store that a cookie copy made before it started Chrome, once nothing has the
    profile open any more: if sign-in cookies went missing from the store since (a Chrome that cannot open the login
    keychain writes empty ones), the copy is put back; then the copy is removed. A cookie copy does this when it
    ends. One that never got there (the server was stopped or killed in the middle) leaves its copy behind, so the
    server also does it when it starts and when it is stopped, and the next cookie copy does it first.
    "put back", "removed", "failed", or None when there is no copy or the profile is still in use (the copy stays)."""
    backup = os.path.join(STATE, ".cookies-backup")
    if not os.path.exists(backup):
        return None
    end = time.time() + wait
    while _profile_processes():  # never while a Chrome may still write the store
        if time.time() >= end:
            return None
        time.sleep(0.2)
    with STORE_LOCK:
        return _settle(backup)


def _settle(backup):
    """settle_store_backup without its checks: the caller holds STORE_LOCK and knows the profile is not in use."""
    if not os.path.exists(backup):
        return None
    try:
        if not 0 <= _psid_count() < _psid_count(backup):
            _drop_backup(backup)
            return "removed"
        _restore_store(backup)
    except OSError as exc:
        log(chrome=f"the cookie store could not be put back: {exc}")
        return "failed"  # the copy stays for the next try
    _drop_backup(backup)
    log(chrome="the sign-in cookies went missing from the profile's cookie store; the copy made before was put back")
    return "put back"


def _google(domain):
    """google.com itself or a subdomain of it (endswith("google.com") would also let notgoogle.com through)."""
    domain = (domain or "").lstrip(".").lower()
    return domain == "google.com" or domain.endswith(".google.com")


def _copy_cookies(navigate=False):
    """Read the Google cookies of the Chrome on CHROME_PORT into the jar. With navigate, the app is loaded once first,
    so a Chrome that has been open for a while refreshes its sign-in before its cookies are taken."""
    try:
        target = None
        if navigate:
            target = cdp("Target.createTarget", {"url": "https://gemini.google.com/app"}).get("targetId")
            time.sleep(NAVIGATE_WAIT)
        cookies = cdp("Storage.getCookies").get("cookies") or []
        if target:
            try:
                cdp("Target.closeTarget", {"targetId": target}, timeout=5)
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        return _fail("chrome", f"Chrome did not hand over its cookies: {type(exc).__name__} {str(exc)[:80]}")
    jar = [{"name": c["name"], "value": c["value"], "domain": c.get("domain", ""), "path": c.get("path") or "/"}
           for c in cookies if _google(c.get("domain", ""))]
    if not any(c["name"] == "__Secure-1PSID" for c in jar):
        return _fail("login", "the Chrome profile is signed out (no __Secure-1PSID cookie)")
    folder = os.path.join(JAR_DIR, ACCOUNT)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{folder}/.cookies-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"cookies": jar, "rotated": time.time(), "saved": time.time(), "from": "chrome"}, handle)
    os.chmod(tmp, 0o600)
    os.replace(tmp, f"{folder}/cookies.json")
    return {"ok": True, "kind": "", "why": f"{len(jar)} cookies copied from Chrome"}


def export_cookies():
    """Copy the account's Google cookies out of its Chrome profile into the jar (see _export)."""
    EXPORTING.set()
    try:
        result = _export()
    finally:
        EXPORTING.clear()
    remember(export={"ok": result["ok"], "kind": result.get("kind", ""), "why": result["why"]})
    log(export="ok" if result["ok"] else "failed", why=result["why"])
    return result


def _export():
    """Copy the account's Google cookies out of its Chrome profile into the jar.
    {"ok": True, ...} or {"ok": False, "kind": "login" | "chrome", "why": ...}. A Chrome started here is always ended
    before this returns; the profile's cookie store is copied aside first and put back if the sign-in cookies went
    missing from it (see settle_store_backup)."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return _fail("chrome", "not from an SSH shell: a Chrome started there cannot open the login keychain")
    holder = chrome_holder()
    if holder and holder["ours"]:
        # A headless Chrome of ours that outlived its export: its cookies may be hours old, so it is never read.
        log(chrome=f"closing a leftover headless Chrome ({describe_chrome(holder)})")
        if not stop_chrome(holder["pid"], holder["pgid"]):
            return _fail("chrome", f"Chrome is stopped/unresponsive and could not be closed ({describe_chrome(holder)})")
        holder = chrome_holder()
    if holder:
        if holder["stopped"]:
            return _fail("chrome", f"Chrome is stopped/unresponsive ({describe_chrome(holder)}); "
                                   "it was not started by GrandeBanana, so it is left alone")
        if not holder["has_port"] or not _running() or _listens(holder["pid"]) is False:  # never read whatever else answers
            return _fail("chrome", f"the profile is open in another Chrome ({describe_chrome(holder)}) without "
                                   f"debugging port {CHROME_PORT}; close that Chrome")
        return _copy_cookies(navigate=True)
    return _own_chrome(_copy_cookies)


def _own_chrome(use):
    """Run use() while a headless Chrome of ours has the account's profile open: started here, and always ended
    before this returns. The caller has made sure no Chrome holds the profile. use()'s answer, or a _fail(...) when
    Chrome could not be started. The profile's cookie store is copied aside first and put back if the sign-in
    cookies went missing from it (see settle_store_backup)."""
    if _running():
        return _fail("chrome", f"port {CHROME_PORT} answers but no Chrome holds the profile: another program uses it")
    problem = _version_problem()
    if problem:
        return _fail("chrome", problem)
    backup = _backup_store()
    proc, ended = None, True
    try:
        proc = _start_browser()
        CHROME_STARTED[:] = [proc]
        problem = _wait_for(proc)
        return _fail("chrome", problem) if problem else use()
    except OSError as exc:
        return _fail("chrome", f"Chrome could not be started: {exc}")
    finally:
        if proc is not None:
            ended = stop_chrome(proc.pid, proc.pid, proc)
            if not ended:
                log(chrome=f"could not end the Chrome it started (pid {proc.pid})")
        CHROME_STARTED.clear()
        if backup and ended:  # otherwise the copy stays until that Chrome is gone
            settle_store_backup(wait=3)


# ---------------------------------------------------------------- drawing

def chrome_draw(text, out, files, budget, cancel=None):
    """Draw one request through the real Gemini page: headless Chrome opens the account's profile for this request,
    gemini_web_chrome.py works the page, and Chrome is ended again. Its answer ({"ok": True, "full": ...} or
    {"ok": False, "why": ..., limit / refused / transient / login / broken}), or {"ok": False, "kind": "chrome",
    "why": ...} when Chrome itself was the trouble. After a picture the jar gets that Chrome's cookies: the page has
    just used them, so they are the freshest there are. `cancel` (8 Dec 2026): when it turns true the page step is
    ended ({"ok": False, "cancelled": True}) and Chrome is closed as always."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return _fail("chrome", "not from an SSH shell: a Chrome started there cannot open the login keychain")
    if cancel is not None and cancel():
        return {"ok": False, "cancelled": True, "why": CANCELLED_WHY}
    holder = chrome_holder()
    if holder and holder["ours"]:
        log(chrome=f"closing a leftover headless Chrome ({describe_chrome(holder)})")
        if not stop_chrome(holder["pid"], holder["pgid"]):
            return _fail("chrome", f"Chrome is stopped/unresponsive and could not be closed ({describe_chrome(holder)})")
        holder = chrome_holder()
    if holder:  # someone's own window on the profile is never driven
        return _fail("chrome", f"the profile is open in another Chrome ({describe_chrome(holder)}); close that Chrome")

    def use():
        fd, prompt_file = tempfile.mkstemp(prefix="grandebanana-prompt-")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            run = _run([sys.executable, CHROME_SCRIPT, "--port", str(CHROME_PORT), "--prompt-file", prompt_file,
                        "--out", out, "--tries", str(CHROME_TRIES), "--budget", str(int(budget))]
                       + [arg for f in files for arg in ("--file", f)], budget + 30, cancel)
            lines = (run.stdout or "").strip().splitlines()
            answer = json.loads(lines[-1]) if lines else {"ok": False, "broken": True, "why": f"no answer (exit {run.returncode})"}
        except StepCancelled:
            answer = {"ok": False, "cancelled": True, "why": CANCELLED_WHY}
        except subprocess.TimeoutExpired:
            answer = {"ok": False, "broken": True, "why": "the page drawing timed out"}
        except ValueError:
            answer = {"ok": False, "broken": True, "why": "unreadable answer from the page drawing"}
        except OSError as exc:
            answer = {"ok": False, "broken": True, "why": f"cannot run {CHROME_SCRIPT}: {exc.strerror or exc}"}
        finally:
            os.remove(prompt_file)
        if answer.get("ok"):
            copied = _copy_cookies()
            remember(export={"ok": copied["ok"], "kind": copied.get("kind", ""), "why": copied["why"]})
        return answer

    EXPORTING.set()  # a Chrome of ours is at work on the profile: not a leftover
    try:
        return _own_chrome(use)
    finally:
        EXPORTING.clear()


class StepCancelled(Exception):
    """The request a library or page step was running for has been called off (see CANCELLED)."""


def cancel_request(request_id):
    """Mark a request id as called off; False when there is no usable id."""
    request_id = str(request_id or "").strip()[:100]
    if not request_id:
        return False
    now = time.time()
    with CANCEL_LOCK:
        for old, at in list(CANCELLED.items()):
            if now - at > CANCEL_KEEP:
                CANCELLED.pop(old, None)
        CANCELLED[request_id] = now
    return True


def is_cancelled(request_id):
    if not request_id:
        return False
    with CANCEL_LOCK:
        return request_id in CANCELLED


def caller_gone(sock):
    """True when the caller has closed its connection: the socket reads as ended. Never consumes what it sent."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except (OSError, ValueError):
        return True


def _run(cmd, timeout, cancel=None, env=None):
    """subprocess.run(cmd, capture_output=True, text=True, timeout=timeout) that also ends when cancel() turns true:
    the step then gets SIGTERM (its own clean-up runs), SIGKILL after CANCEL_GRACE seconds, and StepCancelled is
    raised. Without `cancel` it is exactly subprocess.run."""
    if cancel is None:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=env)
    deadline = time.time() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=CANCEL_POLL)
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            pass
        over, called_off = time.time() >= deadline, cancel()
        if not (over or called_off):
            continue
        if called_off:
            proc.terminate()
            try:
                proc.communicate(timeout=CANCEL_GRACE)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            raise StepCancelled()
        proc.kill()
        proc.communicate()
        raise subprocess.TimeoutExpired(cmd, timeout)


def _api(args, timeout, cancel=None):
    env = {**os.environ, "GRANDEBANANA_JAR_DIR": JAR_DIR}
    try:
        run = _run([API_PYTHON, API_SCRIPT, *args], timeout, cancel, env)
        lines = (run.stdout or "").strip().splitlines()
        answer = json.loads(lines[-1]) if lines else {"ok": False, "broken": True, "why": f"no answer (exit {run.returncode})"}
        facts = answer.pop("facts", None) if isinstance(answer, dict) else None
        if isinstance(facts, dict) and facts:  # the account's credits and models, for the pool's dispatcher
            remember(credits=facts)
        return answer
    except StepCancelled:
        return {"ok": False, "cancelled": True, "why": CANCELLED_WHY}
    except subprocess.TimeoutExpired:
        return {"ok": False, "broken": True, "why": "timed out"}
    except ValueError:
        return {"ok": False, "broken": True, "why": "unreadable answer"}
    except OSError as exc:
        return {"ok": False, "broken": True, "why": f"cannot run {API_PYTHON} {API_SCRIPT}: {exc.strerror or exc}"}


def out_problem(out):
    """Why a picture must not be written to this path, or None. The path is part of the request and the server writes
    where it is told, so: only a .jpg or .jpeg, and inside the state folder only under out/ (never over the settings,
    the cookie jar or the Chrome profile). Symlinks are followed before the path is judged."""
    real = os.path.realpath(out)
    if not all(os.path.splitext(path)[1].lower() in (".jpg", ".jpeg") for path in (out, real)):
        return f"the output must be a .jpg or .jpeg file, not {out}"
    state, pictures = os.path.realpath(STATE), os.path.realpath(OUT)
    if os.path.commonpath([real, state]) == state and os.path.commonpath([real, pictures]) != pictures:
        return f"inside the state folder a picture can only go under {OUT}, not to {out}"
    other = _in_another_state(real)
    if other:
        return f"inside the state folder of another account a picture can only go under {other}, not to {out}"
    return None


REF_TYPES = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif")  # what a request may name as an input picture
# what a question may carry (12 Dec 2026): pictures, videos, sound and documents
ASK_TYPES = REF_TYPES + (".mp4", ".mov", ".m4v", ".webm", ".mpeg", ".mpg", ".avi", ".3gp",
                         ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".pdf")


def ref_problem(path, types=REF_TYPES):
    """Why a file must not be sent to Gemini as an input picture, or None. The path is part of the request and the
    server uploads what it is told, so: only a picture file (`types`: for a question also a video, sound or PDF),
    and from inside the state folder only one under out/ (never the settings, the cookie jar or the Chrome profile).
    Symlinks are followed before the path is judged."""
    real = os.path.realpath(path)
    if not all(os.path.splitext(name)[1].lower() in types for name in (path, real)):
        what = "an input picture" if types is REF_TYPES else "an input file"
        return f"{what} must be a {', '.join(types[:-1])} or {types[-1]} file, not {path}"
    state, pictures = os.path.realpath(STATE), os.path.realpath(OUT)
    if os.path.commonpath([real, state]) == state and os.path.commonpath([real, pictures]) != pictures:
        return f"inside the state folder an input picture can only come from {OUT}, not from {path}"
    other = _in_another_state(real)
    if other:
        return f"inside the state folder of another account an input picture can only come from {other}, not from {path}"
    return None


def _in_another_state(real):
    """The out/ folder of the other pool instance whose state folder holds this real path outside its out/, or None:
    a request to this account must not reach another account's settings, cookie jar or profile either."""
    for state in pool_states():
        if state == os.path.realpath(STATE):
            continue
        pictures = os.path.realpath(os.path.join(state, "out"))
        if os.path.commonpath([real, state]) == state and os.path.commonpath([real, pictures]) != pictures:
            return pictures
    return None


def _draw_api(text, out, files, started, page_next=False, cancel=None, quick=False):
    """The request through the library, with fresh cookies from Chrome once when it asks for them.
    (result with the script's flags, the script's last answer). With page_next the first attempt that hangs ends
    the library's turn: the page draws the request sooner than a second hang would end. `quick` (8 Dec 2026, an
    "auto" request right after library failures, see SPELLS): one attempt of QUICK_SECONDS, then the page."""
    def call(left, prompt_file):
        return _api(["--profile", ACCOUNT, "--prompt-file", prompt_file, "--out", out, "--tries", str(1 if quick else TRIES),
                     "--budget", str(int(left))] + (["--hang-tries", "1"] if page_next else [])
                    + (["--attempt-seconds", str(QUICK_SECONDS)] if quick and not files else [])
                    + [arg for f in files for arg in ("--file", f)], left + 30, cancel)

    return _library(call, text, started, BUDGET, cancel, "draw")


def _library(call, text, started, budget, cancel=None, source="draw"):
    """A request through the library (call(left, prompt_file) runs gemini_web_api.py), with fresh cookies from Chrome
    once when it asks for them. (result with the script's flags, the script's last answer)."""
    jar = os.path.join(JAR_DIR, ACCOUNT, "cookies.json")
    result, exported, answer = {"ok": False, "why": "not tried"}, False, {}
    for _ in range(2):
        left = started + budget - time.time()
        if left < 20:
            result = {"ok": False, "why": "no time left"}
            break
        if cancel is not None and cancel():
            result = {"ok": False, "cancelled": True, "why": CANCELLED_WHY}
            break
        if not os.path.exists(jar):
            copied, exported = export_cookies(), True
            if not copied["ok"]:
                result = {"ok": False, "why": copied["why"], **({"login": True} if copied["kind"] == "login" else {})}
                notify(copied["kind"], copied["why"])
                break
        fd, prompt_file = tempfile.mkstemp(prefix="grandebanana-prompt-")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            result = call(left, prompt_file)
        finally:
            os.remove(prompt_file)
        answer = result
        if result.get("cancelled"):
            break
        if result.get("need_cookies") and not exported:
            copied, exported = export_cookies(), True
            if copied["ok"]:
                continue  # asked once more with the fresh cookies
            result = {"ok": False, "why": copied["why"], **({"login": True} if copied["kind"] == "login" else {})}
            notify(copied["kind"], copied["why"])
        elif result.get("need_cookies") and session_from(result, source)["state"] == "error":
            # the library cannot even sign in with cookies fresh from Chrome: the page may still draw
            result = {"ok": False, "broken": True, "why": f"the sign-in failed after a fresh copy from Chrome: {result.get('why')}"}
            notify("error", result["why"])
        elif result.get("need_cookies"):  # fresh cookies from Chrome and still not signed in
            result = {"ok": False, "login": True,
                      "why": f"still not signed in after a fresh copy from Chrome: {result.get('why')}"}
            notify("login", result["why"])
        break
    return result, answer


@contextlib.contextmanager
def _turn(cancel=None):
    """DRAW_LOCK for one request: True once it is this request's turn, first come first served (LINE). With
    `cancel`, a request called off while it waits leaves the queue at once (False, the lock not taken) instead of
    waiting for the drawing ahead of it."""
    me, turn = object(), False
    with LINE_COND:
        LINE.append(me)
    try:
        while True:
            with LINE_COND:
                if LINE[0] is me and DRAW_LOCK.acquire(blocking=False):
                    LINE.pop(0)
                    turn = True
                    break
                LINE_COND.wait(CANCEL_POLL)
            if cancel is not None and cancel():
                break
    finally:
        if not turn:
            with LINE_COND:
                if me in LINE:
                    LINE.remove(me)
                LINE_COND.notify_all()
    if not turn:
        yield False
        return
    try:
        yield True
    finally:
        DRAW_LOCK.release()
        with LINE_COND:
            LINE_COND.notify_all()


@contextlib.contextmanager
def _ask_turn(cancel=None):
    """_turn for a question: with ASKS_AT_ONCE > 1 it joins the questions already running while there is room and it
    is at the head of the line, or takes DRAW_LOCK for them when none runs."""
    if ASKS_AT_ONCE <= 1:
        with _turn(cancel) as turn:
            yield turn
        return
    me, turn = object(), False
    with LINE_COND:
        LINE.append(me)
    try:
        while True:
            with LINE_COND:
                if LINE[0] is me and (0 < ASKING[0] < ASKS_AT_ONCE or (not ASKING[0] and DRAW_LOCK.acquire(blocking=False))):
                    LINE.pop(0)
                    ASKING[0] += 1
                    turn = True
                    LINE_COND.notify_all()  # the next one in line may join as well
                    break
                LINE_COND.wait(CANCEL_POLL)
            if cancel is not None and cancel():
                break
    finally:
        if not turn:
            with LINE_COND:
                if me in LINE:
                    LINE.remove(me)
                LINE_COND.notify_all()
    if not turn:
        yield False
        return
    try:
        yield True
    finally:
        with LINE_COND:
            ASKING[0] -= 1
            if not ASKING[0]:
                DRAW_LOCK.release()
            LINE_COND.notify_all()


def spell_of(label):
    """The bad-spell memory of the caller this label belongs to (its first word, see SPELLS), its failures older
    than SPELL_WINDOW dropped. Callers that have nothing to remember are forgotten once there are many."""
    now = time.time()
    if len(SPELLS) > 50:
        for key, spell in list(SPELLS.items()):
            if spell["until"] <= now and not any(now - at < SPELL_WINDOW for at in spell["fails"]):
                del SPELLS[key]
    key = re.split(r"[-_:\s]", str(label or "").strip().lower(), maxsplit=1)[0]
    spell = SPELLS.setdefault(key, {"fails": [], "until": 0.0})
    spell["fails"] = [at for at in spell["fails"] if now - at < SPELL_WINDOW]
    return spell


def _library_turn(result, label="", quick=False, seconds=0.0, files=False):
    """Remember how the library's turn at a request ended (SPELLS; called under DRAW_LOCK). A picture ends a spell; an
    error notice, a hang or a broken call counts towards one; anything else (a refusal, a limit, a sign-in problem)
    says nothing about the call itself, and neither does a quick attempt (one of QUICK_SECONDS) that only ran out of
    its shorter time: a long prompt can need more than that on a library that works. A request called off counts only
    when its library turn had already run `seconds` >= QUICK_SECONDS without a picture, without input pictures and
    not as a quick attempt (8 Dec 2026, live: a bot gives up on a library still busy at 100 s; a working library
    draws in 20-40 s, so such a turn is the library failing, and not counting it kept every request on the library)."""
    now, spell = time.time(), spell_of(label)
    if result.get("ok"):
        spell["fails"], spell["until"] = [], 0.0
        return
    if result.get("cancelled"):
        if quick or files or seconds < QUICK_SECONDS:
            return
    elif result.get("limit") or result.get("refused") or result.get("login") \
            or not (result.get("broken") or result.get("transient")):
        return
    if quick and "hang" in (result.get("log") or []):
        return
    spell["fails"] = spell["fails"] + [now]
    if SPELL_FAILS > 0 and len(spell["fails"]) >= SPELL_FAILS:
        if now >= spell["until"]:
            caller = re.split(r"[-_:\s]", str(label or "").strip().lower(), maxsplit=1)[0] or "unlabelled"
            log(spell=f"the library failed {len(spell['fails'])} {caller} requests in a row: auto {caller} requests "
                      f"go to the page for {SPELL_REST // 60} minutes")
        spell["until"] = now + SPELL_REST


def draw(prompt, out=None, aspect=None, label="", files=(), via="auto", cancel=None):
    """{"ok": True, "path": ...} or {"ok": False, "why": ...}. One at a time. `via`: "auto" (the library, and the real
    page in Chrome when the library cannot draw it), "api" (the library only) or "chrome" (the page only).
    `cancel` (8 Dec 2026): a function that turns true once the caller has called the request off; the request then
    ends with {"ok": False, "cancelled": True} without waiting for Gemini (see CANCELLED)."""
    via = str(via or "auto").lower()
    if via not in VIAS:
        return {"ok": False, "why": f"via must be one of {', '.join(VIAS)}, not {via!r}"}
    if out:
        out = os.path.abspath(os.path.expanduser(str(out)))
        problem = out_problem(out)
        if problem:
            log(label=label, ok=False, why=problem, seconds=0)
            return {"ok": False, "why": problem}
    with _turn(cancel) as turn:
        started = time.time()  # the budget starts when this request's turn comes, not while it waits in the queue
        if not turn or (cancel is not None and cancel()):  # its caller gave up while it waited: nothing goes to Gemini
            log(label=label, ok=False, why=f"{CANCELLED_WHY} before its turn", seconds=0, cancelled=True)
            return {"ok": False, "cancelled": True, "why": f"{CANCELLED_WHY} before its turn"}
        if limited():
            result = {"ok": False, "limit": True, "why": "image limit reached, resting"}
            log(label=label, ok=False, why=result["why"], seconds=0)
            return result
        waiting = awaiting_login()  # a new instance: no Chrome, no notice until its first sign-in
        if waiting:
            log(label=label, ok=False, why=waiting, seconds=0)
            return {"ok": False, "login": True, "why": waiting}
        files = [os.path.abspath(os.path.expanduser(str(f))) for f in (files or [])]
        problem = next((why for why in map(ref_problem, files) if why), None)  # before anything is said about the file
        if problem:
            log(label=label, ok=False, why=problem, seconds=0)
            return {"ok": False, "why": problem}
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
        os.makedirs(os.path.dirname(out), exist_ok=True)
        result, answer, used, library_why = {"ok": False, "why": "not tried"}, {}, "api", ""
        spell = via == "auto" and CHROME_DRAW and SPELL_FAILS > 0 and time.time() < spell_of(label)["until"]
        if spell:  # the library is in a bad spell: this request goes to the page at once
            result = {"ok": False, "transient": True, "why": "skipped: the library failed its last requests"}
        elif via != "chrome":
            page_next = via == "auto" and CHROME_DRAW
            quick = page_next and SPELL_FAILS > 0 and bool(spell_of(label)["fails"])
            asked = time.time()
            result, answer = _draw_api(text, out, files, started, page_next=page_next, cancel=cancel, quick=quick)
            _library_turn(result, label, quick, time.time() - asked, bool(files))
        # The page draws what the library could not: Gemini's error notice, a hang, a broken call. Not a refusal in
        # Gemini's own words, a limit or a signed-out profile: the page would only say the same.
        if via == "chrome" or (via == "auto" and CHROME_DRAW and not result.get("ok") and not result.get("limit")
                               and not result.get("cancelled") and (result.get("broken") or result.get("transient"))):
            used, library_why = "chrome", "" if via == "chrome" else str(result.get("why") or "")
            page = chrome_draw(text, out, files, CHROME_BUDGET, cancel)
            if page.get("kind") == "chrome":
                notify("chrome", page["why"])
            elif page.get("login"):
                notify("login", page["why"])
            if via == "chrome" or page.get("ok") or page.get("limit") or page.get("refused") or page.get("cancelled"):
                result = page
            elif spell and (page.get("kind") == "chrome" or page.get("login")) and not (cancel is not None and cancel()):
                # the spell skipped the library, but the page cannot be used now (Chrome itself, a signed-out
                # profile): the library after all, as before the spell memory
                used, library_why = "api", ""
                asked = time.time()
                result, answer = _draw_api(text, out, files, started, page_next=False, cancel=cancel)
                _library_turn(result, label, False, time.time() - asked, bool(files))
            else:
                result = {"ok": False, "why": f"library: {library_why}; page: {page.get('why')}",
                          **({"login": True} if page.get("login") else {})}
        if result.get("limit"):
            _write_json(LIMIT_FILE, {"until": time.time() + LIMIT_REST})
            notify("limit", str(result.get("why") or "")[:120])
        if result.get("ok"):
            result = {"ok": True, "path": out, "full": result.get("full", False), "tries": result.get("tries"),
                      **({"via": "chrome"} if used == "chrome" else {})}
        else:
            result = {k: v for k, v in result.items() if k in ("ok", "why", "limit", "refused", "login", "tries", "cancelled")}
        count_request(result)
        seconds = round(time.time() - started, 1)
        events = {"draw": {"ok": result["ok"], "why": result.get("why", ""), "label": label, "seconds": seconds, "via": used}}
        if result["ok"]:
            events["good_draw"] = {"label": label, "seconds": seconds, "path": out, "full": result.get("full"), "via": used}
        if answer.get("ok") or answer.get("need_cookies"):
            events["session"] = session_from(answer, "draw")
        remember(**events)
        log(label=label, ok=result["ok"], why=result.get("why", ""), seconds=seconds, via=used,
            **({"library": library_why[:160]} if library_why else {}), **({"cancelled": True} if result.get("cancelled") else {}),
            path=result.get("path", ""), full=result.get("full"), refs=len(files), prompt=prompt[:120])
        return result


ASK_TRIES = 3  # the library's attempts at one question
ASK_BUDGET = 660  # seconds for them (one attempt is cut off after 300: Karbon under load stays silent for minutes)
ASK_BUDGET_FILES = 840  # with files (one attempt is cut off after 300 too); the command line waits 900


def ask(prompt, model="", label="", cancel=None, files=(), stop_at_json=False, think=""):
    """A question to a model of this account, answered in text (12 Dec 2026): {"ok": True, "text", "model"} or
    {"ok": False, "why", ...}. In the same queue as the drawings (one Gemini request of the account at a time), through
    the library only, in a fresh temporary chat. The image limit does not stop a question: it is the picture quota.
    Up to ASKS_AT_ONCE questions share the turn (_ask_turn)."""
    with _ask_turn(cancel) as turn:
        started = time.time()
        if not turn or (cancel is not None and cancel()):
            log(kind="ask", label=label, ok=False, why=f"{CANCELLED_WHY} before its turn", seconds=0, cancelled=True)
            return {"ok": False, "cancelled": True, "why": f"{CANCELLED_WHY} before its turn"}
        waiting = awaiting_login()
        if waiting:
            log(kind="ask", label=label, ok=False, why=waiting, seconds=0)
            return {"ok": False, "login": True, "why": waiting}
        files = [os.path.abspath(os.path.expanduser(str(f))) for f in (files or [])]
        problem = next((why for why in (ref_problem(f, ASK_TYPES) for f in files) if why), None)
        if not problem:
            missing = [f for f in files if not os.path.isfile(f)]
            problem = f"file not found on the server machine: {missing[0]}" if missing else None
        if problem:
            log(kind="ask", label=label, ok=False, why=problem, seconds=0)
            return {"ok": False, "why": problem}

        def call(left, prompt_file):
            return _api(["--ask", "--profile", ACCOUNT, "--prompt-file", prompt_file, "--model", str(model or ""),
                         "--tries", str(ASK_TRIES), "--budget", str(int(left))]
                        + [arg for f in files for arg in ("--file", f)]
                        + (["--stop-at-json"] if stop_at_json else [])
                        + (["--think", str(think)] if think else []), left + 30, cancel)

        result, answer = _library(call, prompt, started, ASK_BUDGET_FILES if files else ASK_BUDGET, cancel, "ask")
        if result.get("ok"):
            result = {"ok": True, "text": result.get("text", ""), "model": result.get("model", ""), "tries": result.get("tries"),
                      **({"think": result["think"]} if result.get("think") else {})}
        else:
            result = {k: v for k, v in result.items()
                      if k in ("ok", "why", "limit", "login", "tries", "cancelled", "bad_model", "refused")}
        seconds = round(time.time() - started, 1)
        if answer.get("ok") or answer.get("need_cookies"):
            remember(session=session_from(answer, "ask"))
        log(kind="ask", label=label, ok=result["ok"], why=result.get("why", ""), seconds=seconds,
            model=result.get("model") or str(model or ""), **({"cancelled": True} if result.get("cancelled") else {}),
            **({"think": str(think)} if think else {}),
            files=len(files), prompt=prompt[:120])
        return result


def keepalive_once():
    """Check the session, rotate its cookie and, when it has turned into a guest one, copy fresh cookies from Chrome.
    A refresh only counts once a second check says the session is signed in. Two failures in a row send a notice."""
    if not DRAW_LOCK.acquire(blocking=False):
        return "busy"
    try:
        waiting = awaiting_login()
        if waiting:  # a new instance: nothing to keep alive yet, and nobody to tell
            log(keepalive=f"waiting for the first sign-in: {waiting}")
            return "waiting for the first sign-in"
        result = _api(["--check", ACCOUNT], 150)
        ok, kind, last = bool(result.get("ok")), "", result
        if ok:
            state = f"ok/{result.get('rotation')}"
        elif result.get("need_cookies"):
            copied = export_cookies()
            if not copied["ok"]:
                state, kind = f"refresh failed: {copied['why']}", copied["kind"]
            else:
                again = last = _api(["--check", ACCOUNT], 150)
                ok = bool(again.get("ok"))
                if ok:
                    state = f"refreshed from Chrome (ok/{again.get('rotation')})"
                elif session_from(again, "keepalive")["state"] == "error":
                    state, kind = f"refreshed from Chrome but the check failed ({str(again.get('why'))[:80]})", "error"
                else:
                    state, kind = f"refreshed from Chrome but still not signed in ({str(again.get('why'))[:80]})", "login"
        else:
            state, kind = f"check failed ({str(result.get('why'))[:80]})", "error"
        seen = _read_json(NOTICES, {})
        if ok:
            if seen.pop("pending-login", None) is not None:
                _write_json(NOTICES, seen)
        elif seen.get("pending-login"):  # the second failure in a row: a real one
            notify(kind, state)
        else:
            seen["pending-login"] = time.time()
            _write_json(NOTICES, seen)
        remember(keepalive={"ok": ok, "state": state}, session=session_from(last, "keepalive"))
        log(keepalive=state)
        return state
    finally:
        DRAW_LOCK.release()


# ---------------------------------------------------------------- status (`grandebanana status`)

def _when(ts):
    return {"at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), "ago": _ago(time.time() - ts)} if ts else {}


def _event(data, name):
    event = dict(data.get(name) or {})
    return {**_when(float(event.pop("at", 0) or 0)), **event} if event else None


def _stamp(text):
    """The time of an ISO date the library gives (a window's reset), or None."""
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(text)).timestamp() if text else None
    except ValueError:
        return None


def credits_now(data):
    """What the account's last signed-in request read of its Gemini credits (12 Dec 2026): the plan, the credits left
    in the 5-hour and weekly windows, their resets and the account's models, with "left": what it can still spend
    now, the smaller of the windows not reset since. "left" is None when no window is known: unknown, not empty."""
    seen = _event(data, "credits")
    if not seen:
        return None
    windows = [seen.get(f"left_{name}") for name in ("5h", "week")
               if isinstance(seen.get(f"left_{name}"), (int, float))
               and not ((_stamp(seen.get(f"reset_{name}")) or float("inf")) <= time.time())]
    return {**seen, "left": min(windows) if windows else None}


def probe_session():
    """A real, read-only session check (gemini_web_api.py --probe): no rotation, no jar write, no draw lock."""
    started = time.time()
    session = session_from(_api(["--probe", ACCOUNT], 60), "probe")
    with STATUS_LOCK:
        data = _read_json(STATUS_FILE, {})
        newer = data.get("session")
        if newer and float(newer.get("at") or 0) > started:  # a draw or keep-alive learned more meanwhile
            return newer
        data["session"] = {"at": time.time(), **session}
        with contextlib.suppress(OSError):
            _write_json(STATUS_FILE, data)
        return data["session"]


def jar_info():
    """Age and origin of the cookie jar; never a cookie value."""
    path = os.path.join(JAR_DIR, ACCOUNT, "cookies.json")
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return {"exists": False}
    data = _read_json(path, {})
    names = {c.get("name") for c in data.get("cookies") or [] if isinstance(c, dict)}
    saved = float(data.get("saved") or mtime)
    return {"exists": True, **_when(saved), "age_s": int(time.time() - saved), "from": data.get("from") or "session",
            "cookies": len(names), "signed_in_cookie": "__Secure-1PSID" in names}


def chrome_info():
    have, last = chrome_versions()
    binary = {"binary": CHROME, "version": have or None, "profile_version": last or None,
              "version_ok": None if not (have and last) else have == last or ALLOW_VERSION_CHANGE}
    exporting = EXPORTING.is_set()
    holder = chrome_holder()
    exporting = exporting or EXPORTING.is_set()
    if not holder:
        return {"holds_profile": False, **binary}
    info = {"holds_profile": True, "pid": holder["pid"], "state": "stopped" if holder["stopped"] else "running",
            "ours": holder["ours"], "up": _ago(holder["age"]), "detail": describe_chrome(holder), **binary}
    if not holder["stopped"]:
        info["answers"] = _running()
    if holder["ours"] and not exporting:
        info["leftover"] = True  # an export ends its Chrome; this one outlived it
    return info


def status_report(probe=True, force=False, server=None):
    """Everything `grandebanana status` shows. "ok", "busy", "limited" and "account" are what /health says: "ok" means
    the server answered. "ready" is True only when a draw can start now with a session known to be signed in."""
    server = server or {"up": True, "pid": os.getpid(), "port": PORT, **({"since": _when(SERVER_STARTED)["at"]} if SERVER_STARTED else {})}
    data = _read_json(STATUS_FILE, {})
    busy = bool(server["up"] and DRAW_LOCK.locked())
    session, note = data.get("session"), ""
    stale = not session or force or time.time() - float(session.get("at") or 0) >= PROBE_FRESH
    if not probe or not server["up"]:
        note = "not checked now; the last known state is shown"
    elif busy:
        note = "a draw is running: not checked now; the last known state is shown"
    elif stale:
        asked = time.time()
        with PROBE_LOCK:  # one check at a time; a caller that waited takes the result of the check it waited for
            session = _read_json(STATUS_FILE, {}).get("session")
            at = float((session or {}).get("at") or 0)
            if not session or (at < asked and (force or time.time() - at >= PROBE_FRESH)):
                session = probe_session()
    session = dict(session or {"state": "unknown"})
    seen = float(session.pop("at", 0) or 0)
    session = {**_when(seen), **session, **({"note": note} if note else {})}

    waiting, accounts = awaiting_login(), profile_accounts()
    export = data.get("export") or {}
    # The last cookie copy found the profile signed out, and no check has found it signed in since.
    signed_out = bool(not waiting and export and not export.get("ok") and export.get("kind") == "login"
                      and session["state"] != "signed-in")
    until = float(_read_json(LIMIT_FILE, {}).get("until") or 0)
    limit = {"resting": until > time.time()}
    if limit["resting"]:
        limit.update(until=_when(until)["at"], left=_ago(until - time.time()))
    jar, chrome = jar_info(), chrome_info()

    problems, warnings = [], []
    if not server["up"]:
        problems.append(f"the server is not running ({server.get('why', 'no answer')})")
    if limit["resting"]:
        problems.append(f"image limit reached, resting until {limit['until']}")
    if waiting:
        problems.append(waiting)
    elif signed_out:
        problems.append(f"the profile is signed out ({export.get('why')}); sign in again with `grandebanana login"
                        f"{'' if ACCOUNT == 'default' else ' --account ' + ACCOUNT}` in a Terminal window on this machine")
    elif not jar.get("signed_in_cookie"):
        problems.append("no signed-in cookies stored (the next draw copies them from Chrome)")
    if waiting or signed_out:  # said above; the session lines would only repeat it
        pass
    elif session["state"] == "guest":
        problems.append(f"session: guest ({session.get('why') or session.get('status')}); the next draw or keep-alive "
                        "copies fresh cookies from Chrome")
    elif session["state"] != "signed-in":
        problems.append(f"session: {session['state']}" + (f" ({session['why']})" if session.get("why") else ""))
    elif time.time() - seen > KEEPALIVE + 300:  # older than a keep-alive should allow: not evidence for now
        problems.append(f"session: last seen signed in {session['ago']} ago and not checked since")
    if chrome["holds_profile"] and (chrome["state"] == "stopped" or chrome.get("leftover") or not chrome.get("answers", True)):
        warnings.append(f"Chrome holds the profile: {chrome['detail']}" + (" (left over from an export)" if chrome.get("leftover") else ""))
    if chrome["version_ok"] is False:
        warnings.append(f"cookie refresh is refused: Chrome {chrome['version']} is not the {chrome['profile_version']} "
                        "that last opened the profile")
    if not os.path.exists(CHROME):
        warnings.append(f"no Chrome at {CHROME}: cookies cannot be refreshed")
    if NOTIFY_URL and NOTIFY_KEY_FILE and not os.access(NOTIFY_KEY_FILE, os.R_OK):
        warnings.append(f"GRANDEBANANA_NOTIFY_KEY_FILE {NOTIFY_KEY_FILE} cannot be read: notices to GRANDEBANANA_NOTIFY_URL will fail")
    if accounts and ACCOUNT != "default" and account_key(ACCOUNT) not in {account_key(a) for a in accounts}:
        warnings.append(f"the profile is signed in to {', '.join(accounts)}, not to {ACCOUNT}")
    twin = None if waiting or not accounts else twin_instance(accounts)
    if twin:
        warnings.append(f"{twin[1]} is signed in to the instance in {twin[0]} as well: one account, one instance")
    keepalive = _event(data, "keepalive")
    if keepalive and not keepalive.get("ok"):
        warnings.append(f"last keep-alive failed: {keepalive.get('state')}")
    return {
        "ok": bool(server["up"]),
        "busy": busy,
        "limited": limit["resting"],
        "account": ACCOUNT,
        **({} if server["up"] else {"why": f"server: {server.get('why', 'no answer')}"}),
        "queue": QUEUE[0] if server["up"] else 0,
        "asks_at_once": ASKS_AT_ONCE,
        "awaiting_login": bool(waiting),
        "signed_out": signed_out,
        "usage": {name: value for name, value in usage().items() if name != "recent"},
        "credits": credits_now(data),
        "profile_accounts": accounts,
        "ready": not problems,
        "summary": "ready" if not problems else "not ready: " + "; ".join(problems),
        "warnings": warnings,
        "notices": notice_hooks() or "log only",
        "server": {**server, "busy": busy},
        "session": session,
        "last_good_draw": _event(data, "good_draw"),
        "last_draw": _event(data, "draw"),
        "keepalive": keepalive,
        "last_export": _event(data, "export"),
        "chrome": chrome,
        "limit": limit,
        "jar": jar,
    }


def _status_here(query):
    """The report of the configured instance's server, or one made here when it does not answer."""
    try:
        report = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/status{query}", timeout=150).read())
    except urllib.error.HTTPError as exc:
        with exc:
            body = exc.read()
        if exc.code == 404:  # an older server without /status: up, but it cannot tell more than /health
            report = status_report(probe=False, server={"up": True, "port": PORT, "note": "an older server without /status: restart it"})
            with contextlib.suppress(Exception):
                health = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=5).read())
                report.update({name: health[name] for name in ("busy", "limited", "account") if name in health})
        else:
            try:
                report = json.loads(body)
            except ValueError:
                report = {"ok": True, "ready": False, "summary": f"not ready: the server answered {exc.code}", "server": {"up": True}}
    except Exception as exc:  # noqa: BLE001
        report = status_report(probe=False, server={"up": False, "port": PORT, "why": str(exc)[:120]})
    return report


def status_command(argv):
    # --hizli, --yokla and --hesap: the Turkish names of --fast, --check and --account.
    parser = argparse.ArgumentParser(prog="grandebanana status",
                                     description='One JSON report. Exit 0 when the server answered ("ready" says whether it can '
                                                 "draw now), 2 when it did not. With a pool: every account, ready when one is.")
    parser.add_argument("--fast", "--hizli", dest="fast", action="store_true",
                        help="do not check the session now; show the last known state")
    parser.add_argument("--check", "--yokla", dest="check", action="store_true",
                        help="check the session now even when the last check is fresh")
    parser.add_argument("--account", "--hesap", dest="account", help="one account of the pool only")
    args = parser.parse_args(argv)
    query = "?fast=1" if args.fast else "?check=1" if args.check else ""
    try:
        pool, chosen = pool_for(args.account)
    except SystemExit as exc:
        print(json.dumps({"ok": False, "ready": False, "summary": f"not ready: {str(exc).removeprefix('grandebanana: ')}"},
                         ensure_ascii=False))
        return 2
    if chosen:
        use_instance(chosen)
    report = pool_status(pool, query) if pool and not chosen else _status_here(query)
    print(json.dumps(report, ensure_ascii=False, indent=1 if sys.stdout.isatty() else None))
    return 0 if report.get("ok") else 2


# ---------------------------------------------------------------- the pool: one server per account
#
# Each account has its own server, state folder, Chrome profile and launchd job; the pool file lists their state
# folders. The command line sends a picture to an idle account and keeps a claim on it in .pool-claims.json (next to
# the pool file, under .pool.lock) while the request runs, so that two command lines started at once do not both
# pick the same idle account.

CLAIM_MAX = 1200  # seconds a command line's claim on an account counts at most (its request gives up after 900)
# 12 Dec 2026: the dispatcher reads each account's credits from its last request (Gemini's 5-hour and weekly windows).
# What a request costs, measured that day on an Ultra account: a picture 25 credits, a short question 2, a question
# with a 20 s video 53-97. An account with less than that left is tried only when no other one can take it.
DRAW_CREDITS = 25
ASK_CREDITS = 10
ASK_FILES_CREDITS = 150
UNKNOWN_CREDITS = 10000  # an account whose credits are not known yet: after an Ultra (48000), before a Pro (2400)
LINE_POLL = 2  # seconds between looks for a free account while a request waits in the pool's line
LINE_MAX = 3600  # a request that waited this long in the line goes to the account with the shortest queue


def pool_file():
    return os.path.abspath(os.path.expanduser(os.environ.get("GRANDEBANANA_POOL") or os.path.join(HOME, "pool.json")))


def _pool_entries(path):
    """The state folders a pool file names, as real paths in its order; None when it is not a usable pool file."""
    data = _read_json(path, None)
    entries = data.get("instances") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries or not all(isinstance(e, str) and e.strip() for e in entries):
        return None
    base = os.path.dirname(path)
    return [os.path.realpath(os.path.join(base, os.path.expanduser(e.strip()))) for e in entries]


def pool_states():
    """The real paths of the pool's state folders; [] without a usable pool file. Never raises."""
    try:
        return _pool_entries(pool_file()) or []
    except Exception:  # noqa: BLE001
        return []


def load_pool():
    """The pool's instances in the file's order, [{"name", "state", "port", "chrome_port"}], or None without a pool
    file. Each instance's settings come from its own config.json only (not from this environment). SystemExit when
    the file cannot be used, an instance's settings make no sense, or two instances share an account, a state
    folder or a port: one Google account is never in two instances."""
    path = pool_file()
    if not os.path.exists(path):
        return None
    states = _pool_entries(path)
    if states is None:
        raise SystemExit(f'grandebanana: {path} must hold {{"instances": ["<state folder>", ...]}}')
    pool, seen = [], {}
    for state in states:
        settings = load_settings({"GRANDEBANANA_STATE": state})
        item = {"name": settings["GRANDEBANANA_ACCOUNT"], "state": settings["GRANDEBANANA_STATE"],
                "port": int(settings["GRANDEBANANA_PORT"]), "chrome_port": int(settings["GRANDEBANANA_CHROME_PORT"])}
        for what, value in (("account", account_key(item["name"])), ("state folder", item["state"]),
                            ("port", item["port"]), ("port", item["chrome_port"])):
            if (what, value) in seen:
                raise SystemExit(f"grandebanana: in {path}, {seen[(what, value)]} and {item['name']} share the {what} "
                                 f"{value}; one account, one instance")
            seen[(what, value)] = item["name"]
        pool.append(item)
    return pool


def pool_for(account=None):
    """(pool, instance) for a command line. (None, None): it talks to its own server only, as without a pool (no
    pool file, its state folder is not in the pool, or GRANDEBANANA_STATE is set and no account is named).
    (pool, None): the dispatcher picks the account. (pool, instance): the named account. SystemExit for an
    account that is not there."""
    if not account and os.environ.get("GRANDEBANANA_STATE"):
        return None, None
    pool = load_pool()
    if account:
        if not pool:
            if account_key(account) == account_key(ACCOUNT):
                return None, None
            raise SystemExit(f"grandebanana: no account {account!r} here, and no pool file ({pool_file()})")
        found = next((i for i in pool if account_key(i["name"]) == account_key(account)), None)
        if not found:
            raise SystemExit(f"grandebanana: no account {account!r} in {pool_file()} "
                             f"(there: {', '.join(i['name'] for i in pool)})")
        return pool, found
    if not pool or not any(i["state"] == STATE for i in pool):
        return None, None
    return pool, None


def use_instance(item):
    """Point this process at one instance of the pool (its paths, ports and settings)."""
    configure(load_settings({"GRANDEBANANA_STATE": item["state"]}))


@contextlib.contextmanager
def _pool_lock():
    with open(os.path.join(os.path.dirname(pool_file()), ".pool.lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _claims(add=None, drop=None):
    """The live claims {account: [[pid, since], ...]} of the command lines drawing now (a gone process or an old
    claim no longer counts); with add or drop, this process's claim on that account is added or dropped first.
    Call it under _pool_lock."""
    path = os.path.join(os.path.dirname(pool_file()), ".pool-claims.json")
    data = _read_json(path, {})
    claims = {}
    for name, entries in (data.items() if isinstance(data, dict) else ()):
        live = []
        for entry in entries if isinstance(entries, list) else ():
            with contextlib.suppress(TypeError, ValueError):
                pid, since = int(entry[0]), float(entry[1])
                if time.time() - since < CLAIM_MAX and _alive(pid):
                    live.append([pid, since])
        if live:
            claims[name] = live
    me = os.getpid()
    if drop:
        mine = [e for e in claims.get(drop, []) if e[0] == me]
        claims[drop] = [e for e in claims.get(drop, []) if e not in mine[:1]]
        if not claims[drop]:
            del claims[drop]
    if add:
        claims.setdefault(add, []).append([me, time.time()])
    if add or drop:
        with contextlib.suppress(OSError):
            _write_json(path, claims)
    return claims


def _line(token, since=None, drop=False):
    """The pool's line of command lines waiting for a free account (12 Dec 2026), first come first served:
    [[pid, since, token], ...] by arrival, a gone process or a very old entry no longer in it. `since` adds this
    request (its first arrival: a request passed on after a limit keeps its place), `drop` takes it out.
    Call it under _pool_lock."""
    path = os.path.join(os.path.dirname(pool_file()), ".pool-line.json")
    data = _read_json(path, [])
    line = []
    for entry in data if isinstance(data, list) else ():
        with contextlib.suppress(TypeError, ValueError, IndexError):
            pid, at, who = int(entry[0]), float(entry[1]), str(entry[2])
            if time.time() - at < LINE_MAX + CLAIM_MAX and _alive(pid) and not (drop and who == token):
                line.append([pid, at, who])
    if since is not None and not any(e[2] == token for e in line):
        line.append([os.getpid(), since, token])
    line.sort(key=lambda e: e[1])
    if since is not None or drop or len(line) != len(data if isinstance(data, list) else ()):
        with contextlib.suppress(OSError):
            _write_json(path, line)
    return line


def has_model(names, wanted):
    """Whether an account with these model names (gemini-karbon, gemini-4-hydrogen, gemini-neon, gemini-otomatik on
    12 Dec 2026) has the model a question asks for; True when either is unknown."""
    wanted = str(wanted or "").strip().lower().replace(" ", "-").replace("carbon", "karbon")
    if not wanted or wanted == "default" or not names:
        return True
    key = {"auto": "otomatik"}.get(wanted.rsplit("-", 1)[-1], wanted.rsplit("-", 1)[-1])
    return any(str(n).lower() == wanted or str(n).lower().rsplit("-", 1)[-1] == key for n in names)


def _post(port, body, path="/draw"):
    """(answer, exit code) of one draw (or /ask) request to the server on port: 0 drawn, 1 not drawn, 2 no answer."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers={"Content-Type": "application/json"})
    try:  # a question with files may take ASK_BUDGET_FILES (840 s) once its turn comes
        result = json.loads(urllib.request.urlopen(request, timeout=900 if path == "/draw" else 1200).read())
    except urllib.error.HTTPError as exc:  # the server refused the request (an empty prompt): its answer says why
        with exc:
            try:
                result = json.loads(exc.read())
            except ValueError:
                result = {"ok": False, "why": f"server: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "why": f"server: {exc}"}, 2
    return result, 0 if result.get("ok") else 1


def _load(item, pictures=True, model=""):
    """What the dispatcher needs of one instance, from its fast status report (no session check):
    {"out": why it cannot take a picture now, or None; "queue"; "recent"; "left" (credits, None when unknown);
    "lacks" (the model asked for is not among the account's); and "limit" / "login" / "down"}.
    pictures=False (a question): the image limit's rest does not keep the account out."""
    try:
        report = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{item['port']}/status?fast=1", timeout=20).read())
    except Exception as exc:  # noqa: BLE001
        return {"out": f"the server does not answer ({str(exc)[:80]})", "down": True}
    if not isinstance(report, dict) or not report.get("ok"):
        return {"out": "the server does not answer", "down": True}
    if report.get("limited") and pictures:
        until = (report.get("limit") or {}).get("until")
        return {"out": "image limit reached, resting" + (f" until {until}" if until else ""), "limit": True}
    if report.get("awaiting_login") or report.get("signed_out"):
        return {"out": str(report.get("summary") or "not signed in").removeprefix("not ready: "), "login": True}
    queue = report.get("queue")
    credits = report.get("credits") if isinstance(report.get("credits"), dict) else {}
    left = credits.get("left")
    return {"out": None, "queue": int(queue) if isinstance(queue, int) else int(bool(report.get("busy"))),
            "recent": int((report.get("usage") or {}).get("pictures_5h") or 0),
            "left": left if isinstance(left, (int, float)) else None,
            "lacks": not has_model(credits.get("models"), model),
            "room": max(1, int(report.get("asks_at_once") or 1)) if not pictures else 1}  # questions it runs at once


FALLBACK_MODEL = "gemini-4-hydrogen"  # never said "I am a language model" in the logs up to 12 Dec 2026


def dispatch(pool, body, path="/draw"):
    """_dispatch, and for a question every account turned down ("I am only a language model": Karbon, 12 Dec 2026)
    the same question once more with FALLBACK_MODEL; its answer says so in "fallback"."""
    result, code = _dispatch(pool, body, path)
    if path == "/draw" or result.get("ok") or not result.get("refused"):
        return result, code
    request = {}
    with contextlib.suppress(ValueError, TypeError):
        request = json.loads(body) or {}
    if not isinstance(request, dict) or str(request.get("model") or "").lower() in (FALLBACK_MODEL, "hydrogen", "4 hydrogen"):
        return result, code
    asked = str(request.get("model") or "karbon")
    again, again_code = _dispatch(pool, json.dumps({**request, "model": FALLBACK_MODEL}).encode(), path)
    if not again.get("ok"):
        return result, code
    return {**again, "fallback": f"{asked} turned the question down on every account; {FALLBACK_MODEL} answered"}, again_code


def _dispatch(pool, body, path="/draw"):
    """Draw (or ask) with an idle account of the pool; (answer naming its "account", exit code).
    The accounts it may use: those that answer, are not resting after their limit and are signed in. Among them, in
    order: one that has the model asked for, one with enough credits left for the request (DRAW_CREDITS and the
    like), one with no request running (its own queue, or the claims of other command lines on it), the most
    credits left (UNKNOWN_CREDITS when not known yet), the fewest pictures in the last five hours, the pool's order.
    While every account it would use is busy, the request waits in the pool's line (12 Dec 2026, _line) and takes
    the first one that is free once the requests that came before it have theirs; after LINE_MAX it queues on the
    best one. When that account hits its limit, turns out signed out or does not answer, the next one gets the
    request; a refusal or another failure is the answer."""
    request = {}
    with contextlib.suppress(ValueError, TypeError):
        request = json.loads(body) or {}
    asking = path != "/draw"
    model = str(request.get("model") or "") if asking and isinstance(request, dict) else ""
    cost = (ASK_FILES_CREDITS if request.get("files") else ASK_CREDITS) if asking else DRAW_CREDITS
    token, came = f"{os.getpid()}-{threading.get_ident()}-{time.time()}", time.time()
    tried, outs, last = set(), {}, None
    while True:
        item = None
        with _pool_lock():
            left = [i for i in pool if i["name"] not in tried]
            place = next((n for n, e in enumerate(_line(token, came)) if e[2] == token), 0)
            if not left:
                _line(token, drop=True)
                break
            if place < len(left):  # further back in the line there is nothing to look at yet
                with ThreadPoolExecutor(max_workers=len(left)) as workers:
                    loads = list(workers.map(lambda i: _load(i, not asking, model), left))
                claims, choices, rooms = _claims(), [], {}
                for index, (each, load) in enumerate(zip(left, loads)):
                    if load["out"]:
                        outs[each["name"]] = load
                        continue
                    outs.pop(each["name"], None)
                    running = max(load["queue"], len(claims.get(each["name"], [])))
                    rooms[index] = load.get("room", 1)
                    credits = load["left"]
                    choices.append(((load["lacks"], credits is not None and credits < cost, running,
                                     -(UNKNOWN_CREDITS if credits is None else credits), load["recent"], index), each))
                if not choices:
                    _line(token, drop=True)
                    break
                best = min(choices, key=lambda choice: choice[0])
                # free accounts that suit the request: with its model and enough credits, unless no account that
                # answered has them (then the library and Gemini say the last word)
                free = [c for c in choices if c[0][2] < rooms.get(c[0][5], 1) and c[0][:2] == best[0][:2]]
                if place < len(free):
                    item = min(free, key=lambda choice: choice[0])[1]
                elif time.time() - came > LINE_MAX:
                    item = best[1]
                if item:
                    _claims(add=item["name"])
                    _line(token, drop=True)
        if item is None:
            time.sleep(LINE_POLL)
            continue
        try:
            result, code = _post(item["port"], body, path)
        finally:
            with _pool_lock():
                _claims(drop=item["name"])
        result = {**result, "account": item["name"]}
        # 12 Dec 2026: the accounts do not offer the same models (one account had no Karbon while another did),
        # so a question for a model one account lacks goes to the next account too
        other_model = path != "/draw" and result.get("bad_model")
        refused = path != "/draw" and result.get("refused")  # 12 Dec 2026: Karbon's "I am only a language model"
        if code == 0 or not (code == 2 or result.get("limit") or result.get("login") or other_model or refused):
            return result, code
        tried.add(item["name"])
        outs[item["name"]] = {"out": str(result.get("why") or "not drawn"), "limit": bool(result.get("limit")),
                              "login": bool(result.get("login")), "down": code == 2, "bad_model": bool(other_model),
                              "refused": bool(refused)}
        last = result
    reasons = "; ".join(f"{name}: {out['out']}" for name, out in outs.items())
    answer = {"ok": False, "why": f"no account can {'draw' if path == '/draw' else 'answer'} now: {reasons}"}
    if any(o.get("limit") for o in outs.values()) and all(o.get("limit") or o.get("login") for o in outs.values()):
        answer["limit"] = True  # the ones still signed in all rest: later, not elsewhere
    if any(o.get("bad_model") for o in outs.values()) and not answer.get("limit"):
        answer["bad_model"] = True  # no account that answered has the model
    if any(o.get("refused") for o in outs.values()) and not answer.get("limit"):
        answer["refused"] = True  # the model turned it down wherever it was asked: dispatch tries FALLBACK_MODEL
    if last:
        answer["account"] = last["account"]
    return answer, 2 if outs and all(o.get("down") for o in outs.values()) else 1


def _fetch_status(port, query):
    """The report of the server on port, or None when it does not give one (then the caller asks again with the
    fallbacks of _status_here)."""
    try:
        report = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/status{query}", timeout=150).read())
        return report if isinstance(report, dict) else None
    except Exception:  # noqa: BLE001
        return None


def pool_status(pool, query):
    """One report for the whole pool: "ready" when at least one account can draw now, every account's own report
    under "accounts"."""
    own = SETTINGS
    with ThreadPoolExecutor(max_workers=len(pool)) as workers:
        reports = list(workers.map(lambda item: _fetch_status(item["port"], query), pool))
    try:
        for index, item in enumerate(pool):
            if reports[index] is None:  # down, or an older server: its own report says which
                use_instance(item)
                reports[index] = _status_here(query)
    finally:
        configure(own)
    ready = [r.get("account") for r in reports if r.get("ready")]
    waiting = [f"{r.get('account')}: {str(r.get('summary') or '').removeprefix('not ready: ')}"
               for r in reports if not r.get("ready")]
    summary = f"ready ({', '.join(ready)})" if ready else "not ready"
    if waiting:
        summary += ("; not ready: " if ready else ": ") + "; ".join(waiting)
    return {
        "ok": any(r.get("ok") for r in reports),
        "ready": bool(ready),
        "busy": any(r.get("busy") for r in reports),
        "limited": all(r.get("limited") for r in reports),
        "summary": summary,
        "warnings": [f"{r.get('account')}: {w}" for r in reports for w in r.get("warnings") or []],
        "pool": pool_file(),
        "accounts": reports,
    }


# ---------------------------------------------------------------- server and client

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _foreign(self):
        """Why this request may come from a web page rather than a local program, or None. A page open in a browser
        on the same machine can reach 127.0.0.1 too: a POST /draw from it could overwrite a file the server can
        write or upload a picture it can read. Browsers send Origin and Sec-Fetch-Site, and a DNS-rebinding page
        sends its own Host; the command-line client sends none of these. A request without any Host header (HTTP/1.0)
        is not from a browser."""
        host = (self.headers.get("Host") or "").lower()
        if host and host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}", "127.0.0.1", "localhost"):
            return "unexpected Host"
        if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site", "none") != "none":
            return "browser requests are refused"
        return None

    def do_GET(self):  # noqa: N802
        refused = self._foreign()
        if refused:
            return self._send(403, {"ok": False, "why": refused})
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/health":
            self._send(200, {"ok": True, "busy": DRAW_LOCK.locked(), "limited": limited(), "account": ACCOUNT})
        elif url.path in ("/status", "/durum"):  # /durum, ?hizli and ?yokla: the Turkish names
            query = urllib.parse.parse_qs(url.query)
            try:
                report = status_report(probe="fast" not in query and "hizli" not in query,
                                       force="check" in query or "yokla" in query)
            except Exception as exc:  # noqa: BLE001
                return self._send(500, {"ok": True, "ready": False, "server": {"up": True, "port": PORT},
                                        "summary": f"not ready: the status report failed ({type(exc).__name__}: {str(exc)[:80]})"})
            self._send(200, report)
        else:
            self._send(404, {"ok": False})

    def do_POST(self):  # noqa: N802
        refused = self._foreign()
        if refused:
            return self._send(403, {"ok": False, "why": refused})
        if self.path not in ("/draw", "/ciz", "/ask", "/sor", "/cancel", "/iptal"):  # /ciz, /sor, /iptal: the Turkish names
            return self._send(404, {"ok": False})
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return self._send(415, {"ok": False, "why": "send the request as application/json"})  # a page's form cannot
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 1 << 20:
                return self._send(413, {"ok": False, "why": "request too large"})
            if size < 0:
                raise ValueError("negative Content-Length")
            data = json.loads(self.rfile.read(size) or b"{}")
            prompt = str(data.get("prompt") or "").strip()
        except (ValueError, TypeError, AttributeError):
            return self._send(400, {"ok": False, "why": "bad request"})
        request_id = str(data.get("id") or "").strip()[:100] if isinstance(data, dict) else ""
        if self.path in ("/cancel", "/iptal"):  # 8 Dec 2026: the caller of the /draw with this id no longer waits
            if not cancel_request(request_id):
                return self._send(400, {"ok": False, "why": "no id"})
            return self._send(200, {"ok": True, "cancelled": request_id})
        if not prompt:
            return self._send(400, {"ok": False, "why": "empty prompt"})
        cancel = None
        if request_id:  # only a request with an id can be called off, by /cancel or by its caller hanging up
            connection = self.connection
            cancel = lambda: is_cancelled(request_id) or caller_gone(connection)  # noqa: E731
        with QUEUE_LOCK:
            QUEUE[0] += 1
        try:
            if self.path in ("/ask", "/sor"):
                answer = ask(prompt, str(data.get("model") or ""), str(data.get("label") or ""), cancel, data.get("files") or [],
                             data.get("stop_at_json") is True,  # 12 Dec 2026: answer once the reply's JSON closes
                             str(data.get("think") or ""))  # 12 Dec 2026: the page's thinking level
            else:
                answer = draw(prompt, data.get("out"), data.get("aspect"), str(data.get("label") or ""), data.get("files") or [],
                              data.get("via") or "auto", cancel)
        finally:
            with QUEUE_LOCK:
                QUEUE[0] -= 1
            if request_id:
                with CANCEL_LOCK:
                    CANCELLED.pop(request_id, None)
        try:
            self._send(200, answer)
        except (BrokenPipeError, ConnectionResetError):  # the caller left before the answer: nothing to tell it
            pass

    def log_message(self, *args):
        pass


def close_leftover():
    """At server start: end a headless Chrome of ours that an earlier server left (stopped or killed in an export)."""
    holder = chrome_holder()
    if holder and holder["ours"]:
        log(chrome=f"closing a headless Chrome left by an earlier server ({describe_chrome(holder)})")
        stop_chrome(holder["pid"], holder["pgid"])


def _account_clash():
    """Why this server must not start, or None: an instance before it in the pool has the same account."""
    for state in pool_states():
        if state == STATE:
            return None
        try:
            other = load_settings({"GRANDEBANANA_STATE": state})["GRANDEBANANA_ACCOUNT"]
        except SystemExit:
            continue
        if account_key(other) == account_key(ACCOUNT):
            return f"the account {ACCOUNT} is already the instance in {state}; one account, one instance"
    return None


def serve():
    global SERVER_STARTED
    os.makedirs(STATE, exist_ok=True)
    lock = open(os.path.join(STATE, ".serve.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one server
    clash = _account_clash()
    if clash:
        log(server="refused", why=clash)
        raise SystemExit(f"grandebanana: {clash}")

    def keeper():
        while True:
            time.sleep(KEEPALIVE)
            try:
                keepalive_once()
            except Exception as exc:  # noqa: BLE001
                log(keepalive=f"error {type(exc).__name__}")

    def stopped(signum, _frame):  # launchd stops the server with SIGTERM: no export's Chrome may outlive it
        for proc in list(CHROME_STARTED):
            _signal(proc.pid, proc.pid, signal.SIGKILL)
        backup = os.path.join(STATE, ".cookies-backup")
        if os.path.exists(backup):  # the cookie copy that was running cannot settle its own copy any more
            with contextlib.suppress(Exception):
                end = time.time() + 3
                while _profile_processes() and time.time() < end:
                    time.sleep(0.1)
                if STORE_LOCK.acquire(timeout=5) and not _profile_processes():
                    _settle(backup)
        log(server="stopped", signal=signum)
        os._exit(0)

    signal.signal(signal.SIGTERM, stopped)
    close_leftover()
    settle_store_backup(wait=3)  # a cookie copy that an earlier server could not finish
    threading.Thread(target=keeper, daemon=True).start()
    SERVER_STARTED = time.time()
    log(server="started", port=PORT, account=ACCOUNT, state=STATE, chrome=CHROME, chrome_port=CHROME_PORT,
        config=SETTINGS.get("_file", ""), notices=notice_hooks() or "log only")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


def client(argv):
    # Each option also answers to its original Turkish name (ciz --cikti --oran --etiket --referans --yol --hesap).
    parser = argparse.ArgumentParser(prog="grandebanana draw")
    parser.add_argument("prompt", nargs="?", help="the prompt; read from stdin when left out")
    parser.add_argument("--out", "--cikti", dest="out",
                        help="where to save the picture: a .jpg or .jpeg, anywhere but the state folder outside its out/; "
                             "default <state>/out/")
    parser.add_argument("--ratio", "--oran", dest="ratio", help="e.g. 9:16, 16:9, 1:1; Gemini picks when left out")
    parser.add_argument("--label", "--etiket", dest="label", default="", help="a short name for the log (project)")
    parser.add_argument("--ref", "--referans", dest="ref", action="append", default=[],
                        help="an input picture (a path on the server machine; repeatable)")
    parser.add_argument("--via", "--yol", dest="via", choices=VIAS, default="auto",
                        help="auto: the library, and the real page in Chrome when the library cannot draw it (default); "
                             "api: the library only; chrome: the page only")
    parser.add_argument("--account", "--hesap", dest="account",
                        help="draw with this account of the pool only (default: an idle one)")
    args = parser.parse_args(argv)
    prompt = args.prompt if args.prompt is not None else sys.stdin.read()
    body = json.dumps({"prompt": prompt, "out": os.path.abspath(args.out) if args.out else None, "aspect": args.ratio,
                       "label": args.label, "files": [os.path.abspath(f) for f in args.ref], "via": args.via}).encode()
    try:
        pool, chosen = pool_for(args.account)
    except SystemExit as exc:
        print(json.dumps({"ok": False, "why": str(exc).removeprefix("grandebanana: ")}, ensure_ascii=False))
        return 1
    if chosen:
        result, code = _post(chosen["port"], body)
        result = {**result, "account": chosen["name"]}
    elif pool:
        result, code = dispatch(pool, body)
    else:
        result, code = _post(PORT, body)
    print(json.dumps(result, ensure_ascii=False))
    return code


def ask_client(argv):
    """grandebanana ask "<question>" [--model karbon] [--think low] [--account NAME] [--label X] [--plain] (12 Dec 2026)."""
    parser = argparse.ArgumentParser(prog="grandebanana ask")
    parser.add_argument("prompt", nargs="?", help="the question; read from stdin when left out")
    parser.add_argument("--model", default="karbon",
                        help="karbon (default; also: carbon), neon, gemini-4-hydrogen (hydrogen), otomatik (auto), "
                             "or any name, alias or id of the account's models")
    parser.add_argument("--label", "--etiket", dest="label", default="", help="a short name for the log (project)")
    parser.add_argument("--account", "--hesap", dest="account",
                        help="ask this account of the pool only (default: an idle one)")
    parser.add_argument("--file", "--ref", "--dosya", "--referans", dest="files", action="append", default=[],
                        help="a picture, video, sound or PDF to go with the question (a path on the server machine; "
                             "repeatable); karbon and gemini-4-hydrogen watch and hear videos, neon takes no files")
    parser.add_argument("--think", "--dusunme", dest="think", default="",
                        help="thinking level, as the Gemini page's: low, medium or high (also düşük, orta, yüksek); "
                             "default: the library's own, which is close to low")
    parser.add_argument("--plain", "--duz", dest="plain", action="store_true",
                        help="print only the answer's text (the reason on stderr when there is none)")
    args = parser.parse_args(argv)
    prompt = args.prompt if args.prompt is not None else sys.stdin.read()
    body = json.dumps({"prompt": prompt, "model": args.model, "label": args.label,
                       "files": [os.path.abspath(f) for f in args.files],
                       **({"think": args.think} if args.think else {})}).encode()
    try:
        pool, chosen = pool_for(args.account)
    except SystemExit as exc:
        result, code = {"ok": False, "why": str(exc).removeprefix("grandebanana: ")}, 1
    else:
        if chosen:
            result, code = _post(chosen["port"], body, "/ask")
            result = {**result, "account": chosen["name"]}
        elif pool:
            result, code = dispatch(pool, body, "/ask")
        else:
            result, code = _post(PORT, body, "/ask")
    if args.plain:
        if result.get("ok"):
            print(result.get("text", ""))
        else:
            print(f"grandebanana: {result.get('why') or 'no answer'}", file=sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False))
    return code


def login(argv=None):
    """Open the account's Chrome profile in a window to sign in to gemini.google.com once (or again); wait until that
    Chrome is quit, then say which Google account the profile is signed in to."""
    parser = argparse.ArgumentParser(prog="grandebanana login")
    parser.add_argument("--account", "--hesap", dest="account", help="the account of the pool to sign in")
    parser.add_argument("--no-wait", dest="wait", action="store_false", help="return as soon as Chrome is open")
    args = parser.parse_args(argv or [])
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        print(json.dumps({"ok": False, "why": "not from an SSH shell: a Chrome started there cannot open the login keychain "
                                              "and can wipe the profile's cookies; run it in a Terminal window on the machine"}))
        return 2
    if args.account:
        try:
            _, chosen = pool_for(args.account)
        except SystemExit as exc:
            print(json.dumps({"ok": False, "why": str(exc).removeprefix("grandebanana: ")}, ensure_ascii=False))
            return 2
        if chosen:
            use_instance(chosen)
    holder = chrome_holder()
    if holder:
        print(json.dumps({"ok": False, "why": f"a Chrome already has the profile open ({describe_chrome(holder)}); "
                                              "quit it, or try again in a minute if it is a cookie refresh"}))
        return 2
    os.makedirs(PROFILE, exist_ok=True)
    proc = subprocess.Popen([CHROME, NO_CLONE, f"--user-data-dir={PROFILE}", "--no-first-run", "--no-default-browser-check",
                             "https://gemini.google.com/app"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    who = "" if ACCOUNT == "default" else f" as {ACCOUNT}"
    print(f"Sign in to Google{who} in the window that opened, check that Gemini answers, then quit that Chrome "
          "(Cmd+Q; closing the window is not enough).")
    if not args.wait:
        return 0
    try:
        proc.wait()
    except KeyboardInterrupt:
        print("Stopped waiting; that Chrome stays open. Quit it (Cmd+Q) when the sign-in is done.")
        return 0
    accounts = profile_accounts()
    twin = twin_instance(accounts) if accounts else None
    if not accounts:
        answer = {"ok": False, "why": "Chrome was quit, but the profile is not signed in to a Google account; run this again"}
    elif twin:
        answer = {"ok": False, "why": f"the profile is signed in to {twin[1]}, which the instance in {twin[0]} already has; "
                                      "one account, one instance: run this again and sign out of it here"}
    elif ACCOUNT != "default" and account_key(ACCOUNT) not in {account_key(a) for a in accounts}:
        answer = {"ok": False, "why": f"the profile is signed in to {', '.join(accounts)}, not to {ACCOUNT}; run this "
                                      f"again, sign out there and sign in as {ACCOUNT}"}
    else:
        waiting = awaiting_login()  # a new instance stops waiting here
        answer = {"ok": not waiting, **({"why": waiting} if waiting else {
            "next": "the first draw or the next keep-alive copies the cookies; "
                    f"`grandebanana status{'' if ACCOUNT == 'default' else ' --account ' + ACCOUNT}` shows the session"})}
    print(json.dumps({**answer, "account": ACCOUNT, "profile_accounts": accounts}, ensure_ascii=False))
    return 0 if answer["ok"] else 1


USAGE = ('usage: grandebanana draw "<prompt>" [--ref picture.jpg] [--out file.jpg] [--ratio 9:16] [--label project]\n'
         "                         [--via auto|api|chrome] [--account name]\n"
         '       grandebanana ask "<question>" [--file clip.mp4] [--model karbon] [--account name] [--label project] [--plain]\n'
         "       grandebanana status [--fast | --check] [--account name]\n"
         "       grandebanana login [--account name] [--no-wait] | grandebanana serve\n"
         "       grandebanana gateway [--port 18830] [--exclude name]   (an OpenAI-compatible API)\n"
         "       (Turkish aliases: ciz, sor, durum, --duz, --dosya, --referans, --cikti, --oran, --etiket, --yol, --hizli, --yokla, --hesap)")


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "serve":
        return serve()
    if command in ("draw", "ciz"):
        return client(sys.argv[2:])
    if command in ("ask", "sor"):
        return ask_client(sys.argv[2:])
    if command == "login":
        return login(sys.argv[2:])
    if command in ("status", "durum"):
        return status_command(sys.argv[2:])
    if command == "gateway":  # 15 Dec 2026: the pool behind an OpenAI-compatible API (openai_gateway.py)
        import openai_gateway
        return openai_gateway.main(sys.argv[2:], sys.modules[__name__])
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
