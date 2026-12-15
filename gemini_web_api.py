"""Browserless drawing for GrandeBanana: the Gemini web app through the gemini-webapi library.

Called by grandebanana.py as a subprocess, one picture per call; prints one JSON line:
  {"ok": true, "full": bool} | {"ok": false, "why": ..., "limit": bool, "refused": bool, "transient": bool,
                                "need_cookies": bool, "broken": bool, "status": <account status>}
Modes: --profile/--prompt-file/--out (draw), --check <account> (keep-alive: sign in, rotate, write the jar back) and
--probe <account> (a read-only session check for `grandebanana status`) and --ask with --profile/--prompt-file/--model
(a question answered in text: {"ok": true, "text": ..., "model": ...}; see "questions" below).
"status" is the library's account status after sign-in (AVAILABLE, UNAUTHENTICATED for a guest session, ...) or one
of NO_COOKIES, AUTH_ERROR and INIT_ERROR, so a session that signed out can be told from a check that could not run.
Runs in the repo's .venv. Tested with Python 3.13.

- The account's cookies live in <GRANDEBANANA_JAR_DIR>/<account>/cookies.json (0600). The whole Google jar is
  needed: with only __Secure-1PSID and -1PSIDTS the app answers 400 and the library hangs. grandebanana.py copies
  them out of the account's Chrome profile the first time and whenever this script says need_cookies.
- Copied cookies turn into a guest session within 30 minutes to 3 hours: Chrome keeps its own sign-in alive with a
  key bound to the machine, which copied cookies do not have, so the library's rotation alone cannot hold them.
  The library does not raise for a guest session, it carries on and Gemini answers "I cannot generate images".
  So a session that is not AVAILABLE after init is need_cookies (fresh cookies from the profile, a few seconds of
  headless Chrome, then one more try), and a guest session's cookies are never written over the jar.
- Refresh is the library's own rotate_1psidts, called when the jar is older than ROTATE_EVERY; every cookie the
  session got back is written to the jar afterwards.
- Full size: in a temporary chat the picture Gemini returns is a 768x1376 preview and the library's own full-size
  request is refused (BardErrorInfo 1003). The web app's Download button sends RPC c8o8Fe with the picture's own
  info block, its token and a 1 as the second flag (the temporary-chat flag; with 0 it is refused), which answers
  with 1536x2752. full_size() sends that; if it fails the preview is kept and "full": false says so.
- Every attempt is a fresh sign-in and a fresh temporary chat, and has ATTEMPT_SECONDS (longer with input
  pictures) to answer: a request that hangs no longer uses up the whole budget. What Gemini answers without a
  picture is told apart: its own error notice ("Sorry, something went wrong", "I encountered an error ...") is
  "transient" and a hang or an exception is "broken"; both are asked again after a growing pause, and when they stay
  that way grandebanana.py draws the request through the real page in Chrome (with --hang-tries 1 the first hang
  already ends the attempts: the page is quicker than a second one). Anything else Gemini says instead of
  drawing is "refused" and is asked again too. A quota notice ends at once (limit).
- Google's web app itself no longer uses the StreamGenerate call the library sends (since the 2026-11-12 build it
  talks to processSession); the old call still answers, but in spells it gives the error notice or hangs while the
  page draws. Hence the limits and retries here and the Chrome fallback.
- The library's own cookie cache is kept out of the jar folder: 2.1.1 names that file after the value of
  __Secure-1PSID. Every call gets an empty temporary folder for it, removed afterwards; the jar is the only store.
  Cookie values are never printed or logged.
- It relies on library internals (client._batch_execute, client._cookies, get_rich_content_field, the c8o8Fe
  payload), so the library version is pinned in requirements.txt.
"""
import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

STATE_DIR = os.environ.get("GRANDEBANANA_JAR_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "jar")
ROTATE_EVERY = 10 * 60
ATTEMPT_SECONDS = 75  # one attempt's answer; of 186 pictures drawn in three days the slowest took 64 s
ATTEMPT_SECONDS_FILES = 100  # with input pictures (the slowest of 137 took 68 s, upload included)
PAUSES = (3, 6, 12)  # seconds before the second, third, fourth... attempt
# Gemini's own error notice in place of an answer (English and Turkish wording seen so far): not a refusal.
ERROR_NOTICE = re.compile(r"something went wrong|encounter(?:ed|ing) an error|can i try something else|"
                          r"try (?:your request |that )?again|bir (?:hata|sorun) oluştu|bir hatayla karşılaş|tekrar dene", re.I)
# Limit notices in the answer text (English and Turkish wording seen so far).
LIMIT = re.compile(r"günlük sınır|sınırına ulaş|limitine ulaş|limitinize ulaş|daily limit|reached (?:your|the) (?:daily )?limit|"
                   r"image generation limit|görsel (?:oluşturma|üretme) sınır|yarın tekrar|try again tomorrow|come back tomorrow|"
                   r"quota|limit resets|as soon as your limit|create more images|check your usage in settings|"
                   r"sınırınız sıfırlan|limitiniz sıfırlan|daha fazla (?:görsel|resim) oluştur", re.I)
# 8 Dec 2026: after a burst of drawings the account answered every request with "I am
# only a text model" in a new wording each time ("Ben metin tabanlı bir yapay zeka platformuyum", "İsteğinizi
# gerçekleştirebilecek şekilde programlanmadım", "I'm a text-based AI"); the bots' three tries all went to it and gave up
# in 15 s while the other account was idle. Its image tool is off for now: rest it like a limit, the pool picks another.
TEXT_ONLY = re.compile(r"metin tabanlı|yalnızca (?:bir )?(?:dil modeli|metin)|ben yalnızca metin|(?:bir|olarak) dil modeli|"
                       r"dil modeli (?:olarak|olduğum)|programlanmadım|(?:beceriye|kabiliyete|yeteneğe) sahip değil|"
                       r"text[- ]based (?:ai|model|assistant)|(?:just|only) a (?:large )?language model|i'?m a language model|"
                       r"i can only (?:generate|create|produce) text|i'?m (?:only )?able to (?:generate|create) text", re.I)


def jar_file(profile):
    return os.path.join(STATE_DIR, profile, "cookies.json")


def load_jar(profile):
    try:
        with open(jar_file(profile), encoding="utf-8") as handle:
            data = json.load(handle)
        return data.get("cookies") or [], float(data.get("rotated") or 0)
    except (OSError, ValueError):
        return [], 0.0


def save_jar(profile, cookies, rotated):
    folder = os.path.dirname(jar_file(profile))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".cookies-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"cookies": cookies, "rotated": rotated, "saved": time.time()}, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, jar_file(profile))
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


_BLOCKS = []  # the info blocks of the pictures in the last answer, caught while the library parses it


def _catch_blocks():
    """Keep each generated picture's raw info block: the library drops it, and the download needs it."""
    import gemini_webapi.client as gc

    if getattr(gc.get_rich_content_field, "_catches", False):
        return
    original = gc.get_rich_content_field

    def catching(candidate, field, *rest):
        value = original(candidate, field, *rest)
        if field == gc.Field.GENERATED_IMAGES and value:
            blocks = gc.get_nested_value(value, [0], [])
            if blocks:
                _BLOCKS[:] = blocks
        return value

    catching._catches = True
    gc.get_rich_content_field = catching


async def full_size(client, image):
    """The picture as the web app's Download button gets it (1536x2752 for a 9:16 photo), or None."""
    import gemini_webapi.client as gc
    from gemini_webapi.types import RPCData

    block = next((b for b in _BLOCKS if gc.get_nested_value(b, [1, 0]) == image.image_id), _BLOCKS[0] if _BLOCKS else None)
    token = gc.get_nested_value(block, [0, 3, 5]) if block else None
    if not token:
        return None
    info = list(block[:9])
    info[0] = [None, None, None, [None, None, None, None, None, token]]
    info[1] = [block[1][0], 0]
    info.append("")
    payload = [info, [image.rid, image.rcid, image.cid, None, ""], 1, 1, 1]
    response = await client._batch_execute([RPCData(rpcid="c8o8Fe", payload=json.dumps(payload))], close_on_error=False)
    frames = gc.extract_json_from_response(response.text)
    url = gc.get_nested_value(json.loads(gc.get_nested_value(frames, [0, 2], None) or "[]"), [0])
    if not url:
        return None
    head, tail = url.rsplit("/", 1)
    url = f"{head}/{tail.split('=', 1)[0]}=d-I?alr=yes"
    for _ in range(5):  # lh3 -> work.fife -> lh3: each hop answers 200 with the next address as its body
        reply = await client._live_client.get(url, headers={"Origin": "https://gemini.google.com", "Referer": "https://gemini.google.com/"})
        reply.raise_for_status()
        body = reply.content
        if len(body) < 4096 and body.strip().startswith(b"https://"):
            url = body.decode().strip()
            continue
        return body if body[:3] == b"\xff\xd8\xff" or body[:8] == b"\x89PNG\r\n\x1a\n" else None
    return None


def is_google(domain):
    """google.com itself or a subdomain of it (endswith("google.com") would also let notgoogle.com through)."""
    domain = (domain or "").lstrip(".").lower()
    return domain == "google.com" or domain.endswith(".google.com")


def merged(old, session_jar):
    """The stored jar with every value the session holds now laid over it (same name, domain and path)."""
    out = {(c["name"], c.get("domain", ""), c.get("path", "/")): dict(c) for c in old}
    for c in session_jar:
        domain = c.domain or ""
        if not is_google(domain):
            continue
        key = (c.name, domain, c.path or "/")
        out[key] = {"name": c.name, "value": c.value, "domain": domain, "path": c.path or "/"}
    return list(out.values())


@contextlib.contextmanager
def library_cache(profile):
    """An empty folder for the library's own cookie cache for the length of one call, removed afterwards, and the
    cache files an earlier version of this script let the library keep beside the jar are deleted: 2.1.1 names
    them after the value of __Secure-1PSID."""
    folder = os.path.dirname(jar_file(profile))
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if name.startswith(".cached_cookies_"):
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(folder, name))
    scratch = tempfile.mkdtemp(prefix="grandebanana-cache-")
    before = os.environ.get("GEMINI_COOKIE_PATH")
    os.environ["GEMINI_COOKIE_PATH"] = scratch
    try:
        yield scratch
    finally:
        if before is None:
            os.environ.pop("GEMINI_COOKIE_PATH", None)
        else:
            os.environ["GEMINI_COOKIE_PATH"] = before
        shutil.rmtree(scratch, ignore_errors=True)


def new_client(cookies):
    """A library client holding the whole stored jar, each cookie on its own domain. Works with the released 2.1.1
    (GeminiClient(psid, psidts)) and with the one-argument form of upstream PR 384 (GeminiClient(cookies=jar))."""
    import inspect

    from gemini_webapi import GeminiClient

    values = {c["name"]: c["value"] for c in cookies}
    try:
        names = list(inspect.signature(GeminiClient.__init__).parameters)
    except (TypeError, ValueError):
        names = []
    if "cookies" in names and "secure_1psid" not in names:
        from curl_cffi.requests import Cookies

        jar = Cookies()
        for c in cookies:
            jar.set(c["name"], c["value"], domain=c.get("domain") or ".google.com", path=c.get("path") or "/")
        return GeminiClient(cookies=jar)
    client = GeminiClient(values["__Secure-1PSID"], values.get("__Secure-1PSIDTS"))
    for c in cookies:
        client._cookies.set(c["name"], c["value"], domain=c.get("domain") or ".google.com", path=c.get("path") or "/")
    return client


def answer_kind(text):
    """What an answer without a picture is: "limit", "transient" (Gemini's own error notice, or nothing at all) or
    "refused" (anything else it says instead of drawing)."""
    if LIMIT.search(text) or TEXT_ONLY.search(text):
        return "limit"
    if not text or ERROR_NOTICE.search(text):
        return "transient"
    return "refused"


# 12 Dec 2026: what a signed-in client says of its account, for grandebanana.py's dispatcher: the credits left in
# Gemini's 5-hour and weekly windows (the library reads them at sign-in and again after every answer, so knowing
# them costs no request), the plan and the account's model names. Printed with the answer as "facts".
FACTS = {}


def note_facts(client):
    """Keep in FACTS what this signed-in client knows of its account now (nothing it cannot read)."""
    with contextlib.suppress(Exception):
        info = client.usage_info or {}
        tier = (info.get("tier") or {}).get("label")
        if tier:
            FACTS["tier"] = tier
        for key, name in (("current_5h", "5h"), ("weekly", "week")):
            metric = info.get(key) or {}
            if isinstance(metric.get("remaining_credits"), (int, float)):
                FACTS[f"left_{name}"] = metric["remaining_credits"]
                FACTS[f"reset_{name}"] = metric.get("reset_at")
    with contextlib.suppress(Exception):
        names = sorted({m.model_name for m in client.list_models() or [] if getattr(m, "model_name", None)})
        if names:
            FACTS["models"] = names


def with_facts(result):
    return {**result, "facts": dict(FACTS)} if FACTS else result


async def sign_in(client, rotated, left, patience=60):
    """Sign the client in and rotate __Secure-1PSIDTS when it is due. (failure with "note", or None; rotated).
    `patience`: the library's own request timeout, which also sets how long its stream may stay silent."""
    from gemini_webapi.exceptions import AuthError
    from gemini_webapi.utils.rotate_1psidts import rotate_1psidts

    try:
        await asyncio.wait_for(client.init(timeout=patience, auto_close=False, auto_refresh=False, verbose=False), min(90, max(left - 5, 10)))
    except asyncio.TimeoutError:  # slow is not signed out: no fresh cookies (that would open the profile's Chrome)
        return {"ok": False, "broken": True, "status": "INIT_ERROR", "why": "init: no answer in time", "note": "init hang"}, rotated
    except AuthError as exc:
        return {"ok": False, "need_cookies": True, "status": "AUTH_ERROR", "why": f"sign-in refused: {str(exc)[:120]}", "note": "auth"}, rotated
    except Exception as exc:  # noqa: BLE001 - a 400 hang, a changed page: fresh cookies once, then the browser
        return {"ok": False, "need_cookies": True, "broken": True, "status": "INIT_ERROR",
                "why": f"init: {type(exc).__name__} {str(exc)[:120]}", "note": "init error"}, rotated
    status = getattr(client.account_status, "name", str(client.account_status))
    if status != "AVAILABLE":
        return {"ok": False, "need_cookies": True, "status": status, "why": f"session is not signed in ({status})", "note": "guest"}, rotated
    if time.time() - rotated > ROTATE_EVERY:
        try:
            if await asyncio.wait_for(rotate_1psidts(client._live_client), 10):
                rotated = time.time()
        except Exception:  # noqa: BLE001 - the request still works with the cookies it has
            pass
    return None, rotated


async def sign_out(profile, client, cookies, rotated, signed_in):
    """After an attempt: write back the cookies of a session that signed in (never a guest's) and close the client."""
    if signed_in:
        note_facts(client)  # a guest session's cookies would overwrite the signed-in ones
        try:
            save_jar(profile, merged(cookies, client._live_client.cookies.jar if client._live_client else []), rotated)
        except Exception:  # noqa: BLE001
            pass
    try:
        await asyncio.wait_for(client.close(), 20)
    except Exception:  # noqa: BLE001
        pass


async def attempt(profile, prompt, out, files, left):
    """One try: a fresh sign-in, a fresh temporary chat, the answer within the attempt's own time limit.
    Returns the result with "note" (a short word for the log of tries)."""
    from gemini_webapi.exceptions import TemporarilyBlockedError, UsageLimitExceededError

    cookies, rotated = load_jar(profile)
    client = new_client(cookies)
    signed_in = False
    try:
        failure, rotated = await sign_in(client, rotated, left)
        if failure:
            return failure
        signed_in = True
        limit = min(ATTEMPT_SECONDS_FILES if files else ATTEMPT_SECONDS, max(left - 10, 10))
        try:
            _BLOCKS.clear()
            response = await asyncio.wait_for(client.generate_content(prompt, files=list(files) or None, temporary=True), limit)
        except UsageLimitExceededError as exc:
            return {"ok": False, "limit": True, "why": f"limit: {str(exc)[:120]}", "note": "limit"}
        except TemporarilyBlockedError as exc:
            return {"ok": False, "limit": True, "why": f"blocked for now: {str(exc)[:120]}", "note": "blocked"}
        except asyncio.TimeoutError:
            return {"ok": False, "broken": True, "why": f"generate: no answer in {int(limit)} s", "note": "hang"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "broken": True, "why": f"generate: {type(exc).__name__} {str(exc)[:120]}", "note": "error"}
        text = (response.text or "").strip()
        if response.images:
            folder = tempfile.mkdtemp(prefix="gemini-web-", dir=os.path.dirname(out))
            data = None
            try:
                try:
                    data = await asyncio.wait_for(full_size(client, response.images[0]), 30)  # 7-11 s measured
                except Exception:  # noqa: BLE001 - the preview below is still a picture
                    data = None
                if data:
                    source = os.path.join(folder, "full.img")
                    with open(source, "wb") as handle:
                        handle.write(data)
                else:
                    source = await response.images[0].save(path=folder, filename="preview.png", full_size=True)
                subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "95", source, "--out", out],
                               check=True, capture_output=True, timeout=60)
            except Exception as exc:  # noqa: BLE001 - drawn, but the file could not be fetched or written
                return {"ok": False, "broken": True, "why": f"save: {type(exc).__name__} {str(exc)[:120]}", "note": "save error"}
            finally:
                subprocess.run(["/bin/rm", "-rf", folder], check=False)
            return {"ok": True, "full": bool(data), "note": "ok"}
        kind = answer_kind(text)
        return {"ok": False, kind: True, "why": text[:160] or "no picture", "note": text[:40] or "no picture"}
    finally:
        await sign_out(profile, client, cookies, rotated, signed_in)


async def draw(profile, prompt, out, tries, budget, files=(), hang_tries=None):
    """`hang_tries`: how many attempts may run into their time limit before the request is given up (all of them
    when None). grandebanana.py passes 1 when the real page can draw the request instead: a hang costs the whole
    ATTEMPT_SECONDS, the page about 30 seconds."""
    deadline = time.time() + budget
    cookies, _ = load_jar(profile)
    if not any(c["name"] == "__Secure-1PSID" and c["value"] for c in cookies):
        return {"ok": False, "need_cookies": True, "status": "NO_COOKIES", "why": "no cookies stored"}
    _catch_blocks()
    result, log = {"ok": False, "why": "not tried"}, []
    with library_cache(profile):
        while len(log) < tries:
            left = deadline - time.time()
            if left < 20:
                if not log:
                    result = {"ok": False, "why": "no time left"}
                break
            result = await attempt(profile, prompt, out, files, left)
            log.append(result.pop("note"))
            if result.get("ok") or result.get("limit") or result.get("need_cookies"):
                break
            if hang_tries is not None and log.count("hang") >= hang_tries:
                break
            pause = PAUSES[min(len(log), len(PAUSES)) - 1]
            if len(log) >= tries or deadline - time.time() < pause + 20:
                break
            await asyncio.sleep(pause)
    return {**result, "tries": len(log), "log": log}


# ---------------------------------------------------------------- questions (12 Dec 2026)
#
# `--ask`: a question to a chosen model of the account, answered in text, in a fresh temporary chat (nothing stays in
# the account's history). The same sign-in, rotation and jar rules as a drawing. The account's own model names come
# from the app (list_models: gemini-otomatik, gemini-4-hydrogen, gemini-neon, gemini-karbon on 12 Dec 2026, with
# their Turkish display names as aliases); MODEL_ALIASES adds the English spellings people use ("carbon").

ASK_SECONDS = 300  # one attempt's answer: on 12 Dec 2026 Karbon kept a "2+2" silent for 225 s before it answered
ASK_SECONDS_FILES = 300  # with files: a video is uploaded and watched first (a 6 s clip took 8-13 s on 12 Dec 2026)
MODEL_ALIASES = {"carbon": "karbon", "gemini-carbon": "karbon", "gemini-4-carbon": "karbon", "4-carbon": "karbon",
                 "4 carbon": "karbon", "gemini-4-karbon": "karbon", "4-karbon": "karbon", "4 karbon": "karbon",
                 "gemini-4-neon": "neon", "4-neon": "neon", "4 neon": "neon", "hydrogen": "gemini-4-hydrogen",
                 "auto": "otomatik", "default": ""}
SHORT_NOTICE = 300  # an answer longer than this is an answer, whatever words it uses (a limit notice is short)
# 12 Dec 2026: Karbon under load answered nothing for 35-225 s before its first word. The library's watchdog took
# that silence for a dead stream after min(timeout, watchdog_timeout) + 5 s (65 s with the drawings' timeout of 60),
# dropped it and polled the chat history, which a temporary chat does not have, so every slow answer was lost. A
# question gives the library its whole attempt as its timeout and watchdog: silence is waited out on the stream.


def model_name(name):
    """The name to give the library for a model the caller asked for ("" for the account's default)."""
    name = str(name or "").strip()
    return MODEL_ALIASES.get(name.lower(), name)


def json_closed(text):
    """True once the answer holds a whole top-level JSON object: the first "{" (after a code fence or words) opens it,
    and it parses (strict=False: a model writes real line breaks inside strings)."""
    start = text.find("{")
    if start < 0:
        return False
    try:
        obj, _ = json.JSONDecoder(strict=False).raw_decode(text[start:])
    except ValueError:
        return False
    return isinstance(obj, dict)


# 12 Dec 2026: the Gemini page's thinking level ("Düşünme düzeyi": Düşük, Orta, Yüksek), read off the page's own requests
# for the same question at each level. The page sets two fields of the generate request: 80 (1 low, 4 medium, 2 high)
# and 17 ([[3]] low, [[1]] medium, [[2]] high); the library sends only 80 (1, or 2 with extended_thinking) and 17 as
# [[0]], and puts field 80's number second to last in the model header (the page's header could not be seen; the
# same number is put there). Karbon on a small sum the same day: low
# 4-5 s and 16 credits, medium 5-12 s and 38, high 9-10 s and 47 with its thoughts.
THINK = {"low": (1, 3), "medium": (4, 1), "high": (2, 2)}
THINK_NAMES = {"low": "low", "düşük": "low", "dusuk": "low", "medium": "medium", "orta": "medium",
               "high": "high", "yüksek": "high", "yuksek": "high"}
MODEL_HEADER = "x-goog-ext-525001261-jspb"


def think_level(name):
    """low, medium or high (the Turkish names too), or "" for the library's own; ValueError for anything else."""
    key = str(name or "").strip().lower()
    if key in ("", "default"):
        return ""
    if key not in THINK_NAMES:
        raise ValueError(f"unknown thinking level {name!r}: low, medium or high")
    return THINK_NAMES[key]


def thinking_request(level, headers, data):
    """The library's generate request (headers, data) with the page's thinking level in it; any other request, or
    one that does not look like the generate request, goes as it is."""
    if level not in THINK or not isinstance(data, dict) or not isinstance(data.get("f.req"), str):
        return headers, data
    try:
        outer = json.loads(data["f.req"])
        inner = json.loads(outer[1])
    except (ValueError, TypeError, IndexError, KeyError):
        return headers, data
    if not isinstance(inner, list) or len(inner) < 81:
        return headers, data
    effort, kind = THINK[level]
    inner[80], inner[17] = effort, [[kind]]
    outer[1] = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
    data = {**data, "f.req": json.dumps(outer, ensure_ascii=False, separators=(",", ":"))}
    headers = dict(headers or {})
    with contextlib.suppress(ValueError, TypeError, KeyError):
        header = json.loads(headers[MODEL_HEADER])
        if isinstance(header, list) and len(header) >= 2 and isinstance(header[-2], int):
            header[-2] = effort
            headers[MODEL_HEADER] = json.dumps(header, ensure_ascii=False, separators=(",", ":"))
    return headers, data


def set_thinking(client, level):
    """Send this signed-in client's generate requests at the thinking level; False when it cannot be done."""
    live = getattr(client, "_live_client", None)
    stream = getattr(live, "stream", None)
    if level not in THINK or stream is None:
        return False

    def with_level(method, url, *args, headers=None, data=None, **kwargs):
        if str(url).endswith("/StreamGenerate"):
            headers, data = thinking_request(level, headers, data)
        return stream(method, url, *args, headers=headers, data=data, **kwargs)

    live.stream = with_level
    return True


# 15 Dec 2026: the web app leaves its source marks in the text of an answer about a file ("... the sky is blue[cite: 1].")
CITE = re.compile(r"\s?\[cite(?:_start|_end)?(?::\s*[\d,\s]*)?\]")


class _Streamed:
    def __init__(self, text):
        self.text = text


def watch_complete(client):
    """A dict whose "done" turns True once a candidate of the answer says it is complete (15 Dec 2026). The library
    reads that flag (candidate[8][0] == 2) and keeps it to itself; its _parse_candidate sees every candidate first,
    so a wrapper around it reads the flag too. On a client without it nothing is watched ("done" stays False)."""
    seen = {"done": False}
    parse = getattr(client, "_parse_candidate", None)
    if not callable(parse):
        return seen

    def parse_and_watch(candidate_data, *args, **kwargs):
        with contextlib.suppress(Exception):
            flag = candidate_data[8][0] if isinstance(candidate_data, list) and len(candidate_data) > 8 else None
            seen["done"] = seen["done"] or flag == 2
        return parse(candidate_data, *args, **kwargs)

    client._parse_candidate = parse_and_watch
    return seen


async def _until_done(client, prompt, kwargs, json_only=False):
    """Stream the answer and stop as soon as it is whole: once a candidate says it is complete, or with json_only
    (stop_at_json, 12 Dec 2026) once its JSON object closes. Karbon kept a stream open 186-220 s after the answer was
    whole on 12 Dec 2026; leaving the stream here closes it and frees the account at once. Thinking comes in
    chunk.thoughts, never in chunk.text, so it cannot be taken for the answer."""
    text = ""
    seen = watch_complete(client)
    stream = client.generate_content_stream(prompt, **kwargs)
    try:
        async for chunk in stream:
            whole = getattr(chunk, "text", "") or ""
            text = whole if len(whole) >= len(text) else text + (getattr(chunk, "text_delta", "") or "")
            if (json_only and json_closed(text)) or (seen["done"] and text.strip()):
                break
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()
    return _Streamed(text)


async def ask_attempt(profile, prompt, model, left, files=(), stop_at_json=False, think=""):
    """One try at a question: a fresh sign-in, a fresh temporary chat, the text answer within ASK_SECONDS. `files`
    (pictures, videos, sound) go with the question: Karbon and Hydrogen watch and hear a video; Neon answered every
    file on 12 Dec 2026 with "I only write text", which is told apart here as a model that takes no files."""
    from gemini_webapi.exceptions import TemporarilyBlockedError, UsageLimitExceededError

    cookies, rotated = load_jar(profile)
    client = new_client(cookies)
    signed_in = False
    limit = min(ASK_SECONDS_FILES if files else ASK_SECONDS, max(left - 10, 10))
    try:
        failure, rotated = await sign_in(client, rotated, left, patience=limit)
        if failure:
            return failure
        signed_in = True
        client.watchdog_timeout = limit
        thinking = bool(think) and set_thinking(client, think)  # the answer names the level only when it went out
        kwargs = {"temporary": True}
        if model:
            kwargs["model"] = model
        if files:
            kwargs["files"] = list(files)
        try:
            response = await asyncio.wait_for(_until_done(client, prompt, kwargs, stop_at_json), limit)
        except ValueError as exc:  # the library's "Unknown model name: ..., Available registered models: ..."
            return {"ok": False, "bad_model": True, "why": str(exc)[:300], "note": "unknown model"}
        except UsageLimitExceededError as exc:
            return {"ok": False, "limit": True, "why": f"limit: {str(exc)[:120]}", "note": "limit"}
        except TemporarilyBlockedError as exc:
            return {"ok": False, "limit": True, "why": f"blocked for now: {str(exc)[:120]}", "note": "blocked"}
        except asyncio.TimeoutError:
            return {"ok": False, "broken": True, "why": f"generate: no answer in {int(limit)} s", "note": "hang"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "broken": True, "why": f"generate: {type(exc).__name__} {str(exc)[:120]}", "note": "error"}
        text = CITE.sub("", response.text or "").strip()
        short = len(text) <= SHORT_NOTICE
        if not text or (short and ERROR_NOTICE.search(text)):
            return {"ok": False, "transient": True, "why": text[:160] or "empty answer", "note": text[:40] or "empty"}
        if short and LIMIT.search(text):
            return {"ok": False, "limit": True, "why": text[:160], "note": "limit"}
        # "I only write text" / "I am not programmed to do that": Neon says it to every file; Karbon says it now and
        # then, to a question with or without a file, and answers the same video on the next try (12 Dec 2026: a
        # film clip it had watched twice was turned down three times in 13 s, then watched again). Only Neon's is
        # a model that takes no files; Karbon's is asked again.
        if files and short and TEXT_ONLY.search(text) and model_name(model).lower().endswith("neon"):
            return {"ok": False, "bad_model": True, "why": f"this model takes no files here (karbon or gemini-4-hydrogen do): {text[:120]}",
                    "note": "text only"}
        # 12 Dec 2026: asked again on the same account, Karbon said it again (three times in 23-30 s, then the
        # question failed) while another account answered it; so it is not asked here again: "refused" sends it on.
        if short and TEXT_ONLY.search(text):
            return {"ok": False, "refused": True, "why": f"the model turned the request down: {text[:140]}",
                    "note": "text only"}
        used = ""
        with contextlib.suppress(Exception):
            used = client._resolve_model_by_name(model).model_name if model else ""
        return {"ok": True, "text": text, "model": used or model or "default", **({"think": think} if thinking else {}),
                "note": "ok"}
    finally:
        await sign_out(profile, client, cookies, rotated, signed_in)


async def ask(profile, prompt, model="", tries=3, budget=300, files=(), stop_at_json=False, think=""):
    """A question answered in text: {"ok": true, "text", "model", "tries", "log"} or the failure, flagged as a
    drawing's is (need_cookies, limit, broken, transient), plus bad_model for a model the account does not have.
    `think` is the page's thinking level (low, medium, high; THINK), "" for the library's own."""
    try:
        think = think_level(think)
    except ValueError as exc:
        return {"ok": False, "why": str(exc), "tries": 0, "log": []}
    deadline = time.time() + budget
    cookies, _ = load_jar(profile)
    if not any(c["name"] == "__Secure-1PSID" and c["value"] for c in cookies):
        return {"ok": False, "need_cookies": True, "status": "NO_COOKIES", "why": "no cookies stored"}
    model = model_name(model)
    result, log = {"ok": False, "why": "not tried"}, []
    with library_cache(profile):
        while len(log) < tries:
            left = deadline - time.time()
            if left < 20:
                if not log:
                    result = {"ok": False, "why": "no time left"}
                break
            result = await ask_attempt(profile, prompt, model, left, files, stop_at_json, think)
            log.append(result.pop("note"))
            if result.get("ok") or result.get("limit") or result.get("need_cookies") or result.get("bad_model") \
                    or result.get("refused"):
                break
            pause = PAUSES[min(len(log), len(PAUSES)) - 1]
            if len(log) >= tries or deadline - time.time() < pause + 20:
                break
            await asyncio.sleep(pause)
    return {**result, "tries": len(log), "log": log}


async def check(profile):
    """Keep-alive for one account, every 30 minutes, run by grandebanana.py: sign in with the stored jar, rotate
    __Secure-1PSIDTS with the library, write the jar back. A session untouched for an hour was still signed in, one
    untouched for about three hours was not."""
    cookies, rotated = load_jar(profile)
    if not any(c["name"] == "__Secure-1PSID" and c["value"] for c in cookies):
        return {"ok": False, "need_cookies": True, "status": "NO_COOKIES", "why": "no cookies stored"}
    with library_cache(profile):
        from gemini_webapi.utils.rotate_1psidts import rotate_1psidts

        client = new_client(cookies)
        try:
            await asyncio.wait_for(client.init(timeout=60, auto_close=False, auto_refresh=False, verbose=False), 90)
            status = getattr(client.account_status, "name", str(client.account_status))
            if status != "AVAILABLE":
                return {"ok": False, "need_cookies": True, "status": status, "why": f"session is not signed in ({status})"}
            rotation = "skipped"
            try:
                if await asyncio.wait_for(rotate_1psidts(client._live_client), 30):
                    rotated, rotation = time.time(), "ok"
            except Exception as exc:  # noqa: BLE001
                rotation = type(exc).__name__
            save_jar(profile, merged(cookies, client._live_client.cookies.jar), rotated)
            note_facts(client)
            return {"ok": True, "status": status, "rotation": rotation}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "need_cookies": True, "status": "INIT_ERROR", "why": f"init: {type(exc).__name__} {str(exc)[:100]}"}
        finally:
            try:
                await asyncio.wait_for(client.close(), 20)
            except Exception:  # noqa: BLE001
                pass


async def probe(profile):
    """Read-only session check for `grandebanana status`: sign in with the stored jar and report the account status.
    Nothing is rotated and nothing in the jar folder is written or removed: the library gets an empty temporary
    folder for its own cookie cache, removed afterwards."""
    cookies, _ = load_jar(profile)
    if not any(c["name"] == "__Secure-1PSID" and c["value"] for c in cookies):
        return {"ok": False, "status": "NO_COOKIES", "why": "no cookies stored"}
    scratch = tempfile.mkdtemp(prefix="grandebanana-probe-")
    try:
        os.environ["GEMINI_COOKIE_PATH"] = scratch
        return await _probe(cookies)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


async def _probe(cookies):
    from gemini_webapi.exceptions import AuthError

    client = new_client(cookies)
    try:
        await asyncio.wait_for(client.init(timeout=30, auto_close=False, auto_refresh=False, verbose=False), 40)
        status = getattr(client.account_status, "name", str(client.account_status))
        if status != "AVAILABLE":
            return {"ok": False, "status": status, "why": f"session is not signed in ({status})"}
        return {"ok": True, "status": status}
    except AuthError as exc:
        return {"ok": False, "status": "AUTH_ERROR", "why": f"sign-in refused: {str(exc)[:120]}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "INIT_ERROR", "why": f"init: {type(exc).__name__} {str(exc)[:100]}"}
    finally:
        try:
            await asyncio.wait_for(client.close(), 20)
        except Exception:  # noqa: BLE001
            pass


def _ended(signum, frame):
    raise KeyboardInterrupt


def main():
    FACTS.clear()
    if "--probe" in sys.argv:
        profile = sys.argv[sys.argv.index("--probe") + 1]
        try:
            result = asyncio.run(probe(profile))
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "status": "INIT_ERROR", "why": f"{type(exc).__name__}: {str(exc)[:120]}"}
        print(json.dumps(with_facts(result), ensure_ascii=False), flush=True)
        return
    if "--check" in sys.argv:
        profile = sys.argv[sys.argv.index("--check") + 1]
        try:
            result = asyncio.run(check(profile))
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "need_cookies": True, "status": "INIT_ERROR", "why": f"{type(exc).__name__}: {str(exc)[:120]}"}
        print(json.dumps(with_facts(result), ensure_ascii=False), flush=True)
        return
    if "--ask" in sys.argv:
        parser = argparse.ArgumentParser()
        parser.add_argument("--ask", action="store_true")
        parser.add_argument("--profile", required=True)
        parser.add_argument("--prompt-file", required=True)
        parser.add_argument("--model", default="")
        parser.add_argument("--tries", type=int, default=3)
        parser.add_argument("--budget", type=float, default=300)
        parser.add_argument("--file", action="append", default=[], help="a picture, video or sound file (repeatable)")
        parser.add_argument("--stop-at-json", action="store_true", help="answer as soon as the reply's JSON object closes")
        parser.add_argument("--think", default="", help="thinking level: low, medium or high (default: the library's own)")
        args = parser.parse_args()
        with open(args.prompt_file, encoding="utf-8") as handle:
            prompt = handle.read()
        signal.signal(signal.SIGTERM, _ended)
        try:
            result = asyncio.run(ask(args.profile, prompt, args.model, args.tries, args.budget, args.file,
                                     args.stop_at_json, args.think))
        except KeyboardInterrupt:
            result = {"ok": False, "cancelled": True, "why": "called off"}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "broken": True, "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
        print(json.dumps(with_facts(result), ensure_ascii=False), flush=True)
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--tries", type=int, default=4)
    parser.add_argument("--budget", type=float, default=150)
    parser.add_argument("--file", action="append", default=[], help="an input picture (repeatable)")
    parser.add_argument("--attempt-seconds", type=float, default=None,
                        help="one attempt's time limit for the answer (default: ATTEMPT_SECONDS)")
    parser.add_argument("--hang-tries", type=int, default=None,
                        help="give up after this many attempts that ran into their time limit (default: no limit of its own)")
    args = parser.parse_args()
    global ATTEMPT_SECONDS, ATTEMPT_SECONDS_FILES
    if args.attempt_seconds:
        ATTEMPT_SECONDS = ATTEMPT_SECONDS_FILES = args.attempt_seconds
    with open(args.prompt_file, encoding="utf-8") as handle:
        prompt = handle.read()
    # 8 Dec 2026: grandebanana.py ends the draw of a request its caller called off with SIGTERM. Raised as an
    # interrupt, it lets the attempt's own clean-up run (the jar, the client, the temporary folders) before the exit.
    signal.signal(signal.SIGTERM, _ended)
    try:
        result = asyncio.run(draw(args.profile, prompt, args.out, args.tries, args.budget, args.file, args.hang_tries))
    except KeyboardInterrupt:
        result = {"ok": False, "cancelled": True, "why": "called off"}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "broken": True, "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
    print(json.dumps(with_facts(result), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
