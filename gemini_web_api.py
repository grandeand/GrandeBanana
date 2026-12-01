"""Browserless drawing for GrandeBanana: the Gemini web app through the gemini-webapi library.

Called by grandebanana.py as a subprocess, one picture per call; prints one JSON line:
  {"ok": true, "full": bool} | {"ok": false, "why": ..., "limit": bool, "refused": bool, "need_cookies": bool,
                                "broken": bool, "status": <account status>}
Modes: --profile/--prompt-file/--out (draw), --check <account> (keep-alive: sign in, rotate, write the jar back) and
--probe <account> (a read-only session check for `grandebanana status`).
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
- Every attempt is a fresh temporary chat; a refusal is asked again until `tries` or the budget runs out; a quota
  notice ends at once (limit). Cookie values are never printed or logged.
- It relies on library internals (client._batch_execute, get_rich_content_field, the c8o8Fe payload, the cookie
  cache files), so the library version is pinned in requirements.txt.
"""
import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

STATE_DIR = os.environ.get("GRANDEBANANA_JAR_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "jar")
ROTATE_EVERY = 10 * 60
# Limit notices in the answer text (English and Turkish wording seen so far).
LIMIT = re.compile(r"günlük sınır|sınırına ulaş|limitine ulaş|limitinize ulaş|daily limit|reached (?:your|the) (?:daily )?limit|"
                   r"image generation limit|görsel (?:oluşturma|üretme) sınır|yarın tekrar|try again tomorrow|come back tomorrow|"
                   r"quota|limit resets|as soon as your limit|create more images|check your usage in settings|"
                   r"sınırınız sıfırlan|limitiniz sıfırlan|daha fazla (?:görsel|resim) oluştur", re.I)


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


async def draw(profile, prompt, out, tries, budget, files=()):
    deadline = time.time() + budget
    cookies, rotated = load_jar(profile)
    values = {c["name"]: c["value"] for c in cookies}
    if not values.get("__Secure-1PSID"):
        return {"ok": False, "need_cookies": True, "status": "NO_COOKIES", "why": "no cookies stored"}
    os.environ["GEMINI_COOKIE_PATH"] = os.path.dirname(jar_file(profile))
    from gemini_webapi import GeminiClient
    from gemini_webapi.exceptions import AuthError, TemporarilyBlockedError, UsageLimitExceededError
    from gemini_webapi.utils.rotate_1psidts import rotate_1psidts

    _catch_blocks()

    client = GeminiClient(values["__Secure-1PSID"], values.get("__Secure-1PSIDTS"))
    for c in cookies:
        client._cookies.set(c["name"], c["value"], domain=c.get("domain") or ".google.com", path=c.get("path") or "/")
    result, log, signed_in = {"ok": False, "why": "not tried"}, [], False
    try:
        try:
            await asyncio.wait_for(client.init(timeout=60, auto_close=False, auto_refresh=False, verbose=False), 90)
        except AuthError as exc:
            return {"ok": False, "need_cookies": True, "status": "AUTH_ERROR", "why": f"sign-in refused: {str(exc)[:120]}"}
        except Exception as exc:  # noqa: BLE001 - a 400 hang, a changed page: fresh cookies once, then the browser
            return {"ok": False, "need_cookies": True, "broken": True, "status": "INIT_ERROR",
                    "why": f"init: {type(exc).__name__} {str(exc)[:120]}"}
        status = getattr(client.account_status, "name", str(client.account_status))
        if status != "AVAILABLE":
            signed_in = False
            return {"ok": False, "need_cookies": True, "status": status, "why": f"session is not signed in ({status})"}
        signed_in = True
        if time.time() - rotated > ROTATE_EVERY:
            try:
                if await asyncio.wait_for(rotate_1psidts(client._live_client), 30):
                    rotated = time.time()
            except Exception:  # noqa: BLE001 - the drawing still works with the cookies it has
                pass
        while len(log) < tries:
            left = deadline - time.time()
            if left < 15:
                result = {"ok": False, "why": "no time left"}
                break
            try:
                _BLOCKS.clear()
                response = await asyncio.wait_for(client.generate_content(prompt, files=list(files) or None, temporary=True), min(180, left))
            except UsageLimitExceededError as exc:
                result = {"ok": False, "limit": True, "why": f"limit: {str(exc)[:120]}"}
                log.append("limit")
                break
            except TemporarilyBlockedError as exc:
                result = {"ok": False, "limit": True, "why": f"blocked for now: {str(exc)[:120]}"}
                log.append("blocked")
                break
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "broken": True, "why": f"generate: {type(exc).__name__} {str(exc)[:120]}"}
                log.append("error")
                break
            text = (response.text or "").strip()
            if response.images:
                folder = tempfile.mkdtemp(prefix="gemini-web-", dir=os.path.dirname(out))
                data = None
                try:
                    try:
                        data = await asyncio.wait_for(full_size(client, response.images[0]), 90)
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
                finally:
                    subprocess.run(["/bin/rm", "-rf", folder], check=False)
                result = {"ok": True, "full": bool(data)}
                log.append("ok")
                break
            if LIMIT.search(text):
                result = {"ok": False, "limit": True, "why": text[:160]}
                log.append("limit")
                break
            result = {"ok": False, "refused": True, "why": text[:160] or "no picture"}
            log.append(text[:40] or "no picture")
            await asyncio.sleep(3)
    finally:
        if signed_in:  # a guest session's cookies would overwrite the signed-in ones
            try:
                save_jar(profile, merged(cookies, client._live_client.cookies.jar if client._live_client else []), rotated)
            except Exception:  # noqa: BLE001
                pass
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass
    return {**result, "tries": len(log), "log": log}


async def check(profile):
    """Keep-alive for one account, every 30 minutes, run by grandebanana.py: sign in with the stored jar, rotate
    __Secure-1PSIDTS with the library, write the jar back. A session untouched for an hour was still signed in, one
    untouched for about three hours was not."""
    cookies, rotated = load_jar(profile)
    values = {c["name"]: c["value"] for c in cookies}
    if not values.get("__Secure-1PSID"):
        return {"ok": False, "need_cookies": True, "status": "NO_COOKIES", "why": "no cookies stored"}
    os.environ["GEMINI_COOKIE_PATH"] = os.path.dirname(jar_file(profile))
    from gemini_webapi import GeminiClient
    from gemini_webapi.utils.rotate_1psidts import rotate_1psidts

    client = GeminiClient(values["__Secure-1PSID"], values.get("__Secure-1PSIDTS"))
    for c in cookies:
        client._cookies.set(c["name"], c["value"], domain=c.get("domain") or ".google.com", path=c.get("path") or "/")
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
        return {"ok": True, "status": status, "rotation": rotation}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "need_cookies": True, "status": "INIT_ERROR", "why": f"init: {type(exc).__name__} {str(exc)[:100]}"}
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass


async def probe(profile):
    """Read-only session check for `grandebanana status`: sign in with the stored jar and report the account status.
    Nothing is rotated and nothing in the jar folder is written. The library keeps its own cookie cache in that folder
    (.cached_cookies_*.json, written by client.close() and deleted when a cached session turns out a guest), so the
    probe gets a temporary copy of that cache, which it may read and change, and which is removed afterwards."""
    cookies, _ = load_jar(profile)
    values = {c["name"]: c["value"] for c in cookies}
    if not values.get("__Secure-1PSID"):
        return {"ok": False, "status": "NO_COOKIES", "why": "no cookies stored"}
    scratch = tempfile.mkdtemp(prefix="grandebanana-probe-")
    try:
        folder = os.path.dirname(jar_file(profile))
        for name in os.listdir(folder):
            if name.startswith(".cached_cookies_"):
                shutil.copy2(os.path.join(folder, name), scratch)
        os.environ["GEMINI_COOKIE_PATH"] = scratch
        return await _probe(cookies, values)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


async def _probe(cookies, values):
    from gemini_webapi import GeminiClient
    from gemini_webapi.exceptions import AuthError

    client = GeminiClient(values["__Secure-1PSID"], values.get("__Secure-1PSIDTS"))
    for c in cookies:
        client._cookies.set(c["name"], c["value"], domain=c.get("domain") or ".google.com", path=c.get("path") or "/")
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
            await client.close()
        except Exception:  # noqa: BLE001
            pass


def main():
    if "--probe" in sys.argv:
        profile = sys.argv[sys.argv.index("--probe") + 1]
        try:
            result = asyncio.run(probe(profile))
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "status": "INIT_ERROR", "why": f"{type(exc).__name__}: {str(exc)[:120]}"}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    if "--check" in sys.argv:
        profile = sys.argv[sys.argv.index("--check") + 1]
        try:
            result = asyncio.run(check(profile))
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "need_cookies": True, "status": "INIT_ERROR", "why": f"{type(exc).__name__}: {str(exc)[:120]}"}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--tries", type=int, default=4)
    parser.add_argument("--budget", type=float, default=150)
    parser.add_argument("--file", action="append", default=[], help="an input picture (repeatable)")
    args = parser.parse_args()
    with open(args.prompt_file, encoding="utf-8") as handle:
        prompt = handle.read()
    try:
        result = asyncio.run(draw(args.profile, prompt, args.out, args.tries, args.budget, args.file))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "broken": True, "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
