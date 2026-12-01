"""Drawing through the real Gemini page, for the one request the library could not draw.

Called by grandebanana.py as a subprocess while its headless Chrome has the account's profile open (the same Chrome
that copies the cookies: started for this request, ended right after it; nothing stays open). Standard library
only. It talks to that Chrome over the DevTools port and does what a person does on gemini.google.com:
  open the app, check that the profile is signed in, switch temporary chat on, attach the input pictures, type the
  prompt, wait for the picture, press the page's own Download button (the full-size file), convert it to JPEG.
Prints one JSON line, like gemini_web_api.py:
  {"ok": true, "full": bool, "tries": n} | {"ok": false, "why": ..., "limit": bool, "refused": bool,
                                           "transient": bool, "login": bool, "broken": bool, "tries": n}
"login" means the profile is signed out of Gemini (sign in again with `grandebanana login`); "broken" that the page
did not behave as expected (a changed page, a Chrome that stopped answering).

- The page is opened with ?hl=en, so its buttons carry their English names whatever the account's language is; the
  Turkish names are matched as well.
- Nothing is typed unless temporary chat is on: a request must not stay in the account's history.
- Every attempt is a fresh page and a fresh temporary chat. Gemini's own error notice, an empty answer and a hang are
  asked again until `tries` or the budget runs out; a quota notice ends at once (limit).
- Nothing about the account (cookies, e-mail address) is printed or logged.
"""
import argparse
import base64
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

APP = "https://gemini.google.com/app?hl=en"
EDITOR = 'rich-textarea .ql-editor, div.ql-editor[contenteditable="true"]'
ANSWER_SECONDS = 150  # one attempt's answer on the page
LIMIT_WORDS = (r"günlük sınır|sınırına ulaş|limitine ulaş|limitinize ulaş|daily limit|reached (?:your|the) (?:daily )?limit|"
               r"image generation limit|görsel (?:oluşturma|üretme) sınır|yarın tekrar|try again tomorrow|come back tomorrow|"
               r"quota|limit resets|as soon as your limit|create more images|check your usage in settings|"
               r"sınırınız sıfırlan|limitiniz sıfırlan|daha fazla (?:görsel|resim) oluştur")
ERROR_NOTICE = re.compile(r"something went wrong|encounter(?:ed|ing) an error|can i try something else|"
                          r"try (?:your request |that )?again|bir (?:hata|sorun) oluştu|bir hatayla karşılaş|tekrar dene", re.I)

# What the page shows now: pictures in the answer, whether it is still working, the answer's text, whether an
# account is signed in (an element named with an e-mail address; the address itself is not returned).
STATE = r"""(() => {
  const all = s => [...document.querySelectorAll(s)];
  const imgs = all('model-response img, generated-image img, single-image img, .response-container img')
    .filter(i => i.naturalWidth > 300 && !/avatar|profile|icon/i.test(i.src));
  const busy = !!document.querySelector('button[aria-label*="stop" i], button[aria-label*="durdur" i], mat-icon[fonticon="stop"], .stop-icon');
  const texts = all('model-response message-content, model-response .markdown').map(e => e.innerText.trim()).filter(Boolean);
  const labels = all('[aria-label]').map(e => e.getAttribute('aria-label') || '');
  const signedIn = labels.some(t => /@/.test(t));
  const signIn = all('a[href*="accounts.google.com"], button, a').some(e => /^(sign in|oturum aç)$/i.test((e.innerText || '').trim()));
  const tail = document.body ? document.body.innerText.slice(-1500) : '';
  return JSON.stringify({n: imgs.length, busy, text: texts.join('\n').slice(0, 400), signedIn, signIn,
    editor: !!document.querySelector('%(editor)s'),
    limit: new RegExp(%(limit)s, 'i').test(texts.join('\n') + '\n' + tail)});
})()""" % {"editor": EDITOR.replace("'", "\\'"), "limit": json.dumps(LIMIT_WORDS)}
TEMP_OFF_NAME = r"turn off temporary|disable temporary|ge[cç]ici sohbeti devre dışı|ge[cç]ici sohbeti kapat"
TEMP_ON_NAME = r"temporary chat|ge[cç]ici sohbet"
TEMP_ARMED = r"""!![...document.querySelectorAll('button,[role=button]')].find(b => /%s/i.test(b.getAttribute('aria-label') || ''))""" % TEMP_OFF_NAME
TEMP_ON = r"""(() => {
  const all = [...document.querySelectorAll('button,[role=button]')];
  if (all.find(b => /%s/i.test(b.getAttribute('aria-label') || ''))) return 'already';
  const b = all.find(b => /%s/i.test(b.getAttribute('aria-label') || ''));
  if (!b) return '';
  b.click();
  return 'clicked';
})()""" % (TEMP_OFF_NAME, TEMP_ON_NAME)
# The picture input of the page's uploader. It exists once the upload menu has been opened.
FILE_INPUT = r"""(() => {
  const inputs = [...document.querySelectorAll('input[type=file]')];
  return inputs.find(i => /image/.test(i.accept || '')) || inputs.find(i => !i.accept) || inputs[0] || null;
})()"""
OPEN_UPLOAD_MENU = r"""(() => {
  const all = [...document.querySelectorAll('button')];
  const b = all.find(b => /upload|yükle/i.test(b.getAttribute('aria-label') || '') && b.getAttribute('aria-haspopup') === 'menu')
    || document.querySelector('input-area-v2 button[aria-haspopup="menu"], simplified-input-menu button[aria-haspopup="menu"]')
    || all.find(b => /upload|yükle|dosya ekle|add files/i.test(b.getAttribute('aria-label') || ''));
  if (!b) return '';
  b.click();
  return 'clicked';
})()"""
# Pictures waiting in the prompt box, and whether one is still uploading.
ATTACHED = r"""(() => {
  const box = document.querySelector('input-area-v2, input-container, .input-area') || document.body;
  const previews = [...box.querySelectorAll('uploader-file-preview, .file-preview-container, [data-test-id*="file-preview"], img[data-test-id*="image-preview"], .attachment-preview-wrapper')];
  const loading = !!box.querySelector('mat-progress-spinner, mat-spinner, .loading, [role=progressbar]');
  return JSON.stringify({n: previews.length, loading});
})()"""
DOWNLOAD = r"""(() => {
  const b = [...document.querySelectorAll('button[aria-label],a[aria-label]')]
    .filter(b => /download|indir/i.test(b.getAttribute('aria-label')) && !/app|uygulama/i.test(b.getAttribute('aria-label'))).pop();
  if (!b) return '';
  b.scrollIntoView({block: 'center'});
  b.click();
  return 'ok';
})()"""
# The picture as the page shows it (a preview), for when the Download button gives nothing.
PREVIEW = r"""(async () => {
  const img = [...document.querySelectorAll('model-response img, generated-image img, single-image img, .response-container img')]
    .filter(i => i.naturalWidth > 300 && !/avatar|profile|icon/i.test(i.src)).pop();
  if (!img) return '';
  const blob = await (await fetch(img.src)).blob();
  return await new Promise(done => { const r = new FileReader(); r.onload = () => done(r.result); r.readAsDataURL(blob); });
})()"""


class Page:
    """One DevTools connection to a page (a minimal WebSocket client: masked text frames out, frames in until the
    answer with our id; events are skipped, pings answered). Every call is cut off at the deadline."""
    LIMIT = 64 << 20

    def __init__(self, url, deadline):
        parts = urllib.parse.urlsplit(url)
        self.deadline, self.count, self.buffer = deadline, 0, bytearray()
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parts.path or '/'} HTTP/1.1\r\nHost: {parts.hostname}:{parts.port or 80}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        if b" 101" not in self._line():
            raise ConnectionError("no WebSocket upgrade")
        while self._line() not in (b"\r\n", b"\n", b""):
            pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _fill(self, until):
        left = min(until, self.deadline) - time.time()
        if left <= 0:
            raise TimeoutError("Chrome did not answer in time")
        self.sock.settimeout(left)
        piece = self.sock.recv(1 << 16)
        if not piece:
            raise ConnectionError("Chrome closed the DevTools connection")
        self.buffer += piece

    def _read(self, count, until):
        if count > self.LIMIT:
            raise ConnectionError(f"a {count}-byte DevTools frame")
        while len(self.buffer) < count:
            self._fill(until)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def _line(self):
        until = time.time() + 10
        while b"\n" not in self.buffer:
            if len(self.buffer) > 1 << 16:
                raise ConnectionError("no WebSocket upgrade")
            self._fill(until)
        end = self.buffer.index(b"\n") + 1
        line = bytes(self.buffer[:end])
        del self.buffer[:end]
        return line

    def _send(self, opcode, payload):
        size, mask = len(payload), os.urandom(4)
        if size < 126:
            head = bytes([0x80 | opcode, 0x80 | size])
        elif size < 65536:
            head = bytes([0x80 | opcode, 0x80 | 126]) + size.to_bytes(2, "big")
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + size.to_bytes(8, "big")
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def call(self, method, timeout=30, **params):
        self.count += 1
        mine, until, message = self.count, time.time() + timeout, b""
        self._send(1, json.dumps({"id": mine, "method": method, "params": params}).encode())
        while True:
            first, second = self._read(2, until)
            size = second & 0x7F
            if size == 126:
                size = int.from_bytes(self._read(2, until), "big")
            elif size == 127:
                size = int.from_bytes(self._read(8, until), "big")
            mask = self._read(4, until) if second & 0x80 else None
            data = self._read(size, until)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            opcode = first & 0x0F
            if opcode == 8:
                raise ConnectionError("Chrome closed the DevTools connection")
            if opcode == 9:
                self._send(10, data)
                continue
            if opcode not in (0, 1, 2):
                continue
            message += data
            if len(message) > self.LIMIT:
                raise ConnectionError("an oversized DevTools message")
            if not first & 0x80:
                continue
            answer, message = json.loads(message), b""
            if answer.get("id") == mine:
                if answer.get("error"):
                    raise RuntimeError(str(answer["error"].get("message"))[:120])
                return answer.get("result") or {}

    def js(self, expression, timeout=30):
        result = self.call("Runtime.evaluate", timeout=timeout, expression=expression, returnByValue=True, awaitPromise=True)
        if result.get("exceptionDetails"):
            raise RuntimeError("page script failed: " + str(result["exceptionDetails"].get("text"))[:80])
        return (result.get("result") or {}).get("value")

    def node(self, expression):
        """The object id of the element an expression gives, or None."""
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=False)
        return (result.get("result") or {}).get("objectId")

    def state(self):
        return json.loads(self.js(STATE))


def http(port, path, method="GET", timeout=10):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/{path}", method=method)
    return json.loads(urllib.request.urlopen(request, timeout=timeout).read())


def open_tab(port):
    """A tab of its own for this request: {"id", "webSocketDebuggerUrl"}."""
    return http(port, "json/new?" + urllib.parse.quote(APP, safe=":/?=&"), method="PUT")


def close_tab(port, tab):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{tab['id']}", timeout=5).read()
    except Exception:  # noqa: BLE001
        pass


def wait(seconds, deadline):
    time.sleep(max(0, min(seconds, deadline - time.time())))


def attach(page, files, deadline):
    """Put the input pictures into the prompt box through the page's own uploader. None, or why it failed."""
    page.call("DOM.enable")
    node = page.node(FILE_INPUT)
    if not node:
        if not page.js(OPEN_UPLOAD_MENU):
            return "the upload button was not found on the page"
        for _ in range(10):
            wait(0.5, deadline)
            node = page.node(FILE_INPUT)
            if node:
                break
    if not node:
        return "the page's picture input was not found"
    page.call("DOM.setFileInputFiles", files=list(files), objectId=node)
    for kind in ("keyDown", "keyUp"):  # close the upload menu
        page.call("Input.dispatchKeyEvent", type=kind, key="Escape", code="Escape", windowsVirtualKeyCode=27, nativeVirtualKeyCode=27)
    seen = {"n": 0, "loading": False}
    end = min(deadline, time.time() + 60)
    while time.time() < end:
        wait(1, deadline)
        seen = json.loads(page.js(ATTACHED))
        if seen["n"] >= len(files) and not seen["loading"]:
            wait(1.5, deadline)  # the upload itself ends a moment after its preview shows
            return None
    return f"{seen['n']} of {len(files)} pictures showed in the prompt box" if seen["n"] < len(files) else "the upload did not finish"


def download(page, out, deadline):
    """Save the picture with the page's own Download button (full size). True when the file arrived."""
    drop = tempfile.mkdtemp(prefix="grandebanana-download-")
    try:
        page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=drop)
        wait(1.5, deadline)
        if not page.js(DOWNLOAD):
            return False
        end = min(deadline, time.time() + 60)
        while time.time() < end:
            wait(1, deadline)
            done = [f for f in glob.glob(drop + "/*") if not f.endswith(".crdownload")]
            if done and os.path.getsize(done[0]) > 0:
                to_jpeg(done[0], out)
                return True
        return False
    finally:
        shutil.rmtree(drop, ignore_errors=True)


def preview(page, out):
    """Save the picture as the page shows it (smaller than the download). True when it could be read."""
    data = page.js(PREVIEW, timeout=40) or ""
    if not data.startswith("data:image/") or "," not in data:
        return False
    fd, path = tempfile.mkstemp(prefix="grandebanana-preview-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(base64.b64decode(data.split(",", 1)[1]))
        to_jpeg(path, out)
        return True
    finally:
        os.remove(path)


def to_jpeg(source, out):
    subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "95", source, "--out", out],
                   check=True, capture_output=True, timeout=60)


def attempt(port, prompt, out, files, deadline):
    """One try in a tab of its own. The result, with "note" for the log of tries."""
    tab = open_tab(port)
    page = None
    try:
        page = Page(tab["webSocketDebuggerUrl"], deadline)
        page.call("Page.enable")
        state = {}
        for _ in range(40):
            wait(1, deadline)
            state = page.state()
            if state["editor"] and (state["signedIn"] or state["signIn"]):
                break
        if not state.get("editor"):
            return {"ok": False, "broken": True, "why": "the Gemini page did not show its prompt box", "note": "no page"}
        if not state["signedIn"]:
            return {"ok": False, "login": True, "why": "the Chrome profile is signed out of Gemini", "note": "signed out"}
        switched = page.js(TEMP_ON)
        wait(2, deadline)
        if not switched or not page.js(TEMP_ARMED):
            return {"ok": False, "broken": True, "why": "temporary chat could not be switched on", "note": "no temporary chat"}
        if files:
            problem = attach(page, files, deadline)
            if problem:
                return {"ok": False, "broken": True, "why": problem, "note": "upload failed"}
        page.js(f"document.querySelector('{EDITOR}').focus()")
        page.call("Input.insertText", text=prompt)
        wait(0.6, deadline)
        for kind in ("keyDown", "keyUp"):
            page.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
        started, end = time.time(), min(deadline - 25, time.time() + ANSWER_SECONDS)
        while time.time() < end:
            wait(3, deadline)
            state = page.state()
            if state["n"]:
                break
            if state["text"] and not state["busy"] and time.time() - started > 12:
                wait(4, deadline)
                state = page.state()
                if not state["busy"]:
                    break
        if not state["n"]:
            text = state["text"]
            if state["limit"]:
                return {"ok": False, "limit": True, "why": text[:160] or "image limit reached", "note": "limit"}
            if not text:
                return {"ok": False, "broken": True, "why": "no answer on the page", "note": "hang"}
            kind = "transient" if ERROR_NOTICE.search(text) else "refused"
            return {"ok": False, kind: True, "why": text[:160], "note": text[:40]}
        if download(page, out, deadline):
            return {"ok": True, "full": True, "note": "ok"}
        if preview(page, out):
            return {"ok": True, "full": False, "note": "ok (preview)"}
        return {"ok": False, "broken": True, "why": "drawn, but the picture could not be saved from the page", "note": "no download"}
    finally:
        if page is not None:
            page.close()
        close_tab(port, tab)


def draw(port, prompt, out, tries, budget, files=()):
    deadline = time.time() + budget
    result, log = {"ok": False, "why": "not tried"}, []
    while len(log) < tries:
        if deadline - time.time() < 40:
            if not log:
                result = {"ok": False, "why": "no time left"}
            break
        try:
            result = attempt(port, prompt, out, files, deadline)
        except Exception as exc:  # noqa: BLE001 - a Chrome that stopped answering, a page that changed
            result = {"ok": False, "broken": True, "why": f"page: {type(exc).__name__} {str(exc)[:120]}", "note": "error"}
        log.append(result.pop("note"))
        if result.get("ok") or result.get("limit") or result.get("login"):
            break
        wait(3, deadline)
    return {**result, "tries": len(log), "log": log}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True, help="the DevTools port of the Chrome that has the profile open")
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--tries", type=int, default=2)
    parser.add_argument("--budget", type=float, default=150)
    parser.add_argument("--file", action="append", default=[], help="an input picture (repeatable)")
    args = parser.parse_args()
    with open(args.prompt_file, encoding="utf-8") as handle:
        prompt = handle.read()
    try:
        result = draw(args.port, prompt, args.out, args.tries, args.budget, args.file)
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "broken": True, "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
