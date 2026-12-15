# GrandeBanana

A small local image server on top of the Gemini web app. You send it a prompt, it draws the picture with your
Google AI Pro (or Ultra) subscription and gives back the path of the full-size file: 1536x2752 for 9:16,
about 2752x1536 for 16:9. It uses no API credits; drawing counts against the subscription's own image quota.

One Google account, one Chrome profile, one queue per server. Several projects (scripts, bots, agents) can share
it: they all call the same command and the server draws their requests one at a time. With more than one account,
each runs its own server and the command sends every picture to an idle one ([Several accounts](#several-accounts)).

> [!WARNING]
> GrandeBanana is not made by or affiliated with Google. It drives a consumer subscription through an unofficial
> client ([gemini-webapi](https://github.com/HanaokaYuzu/Gemini-API)). Automated access like this goes against
> Google's terms and can get the account suspended, together with everything else on it. Use a dedicated account,
> keep the volume low, and never let two tools sign in to the same account.

## Requirements

- macOS (it uses launchd, `sips` and the login keychain through Chrome).
- Google Chrome. An auto-updated Chrome can come up signed out of the profile; pinning a copy and pointing
  `GRANDEBANANA_CHROME` at it avoids that (see [Chrome](#chrome)).
- Python 3.11 or newer (tested with 3.13).
- A Google account with a Gemini subscription that can generate images.

## Setup

```sh
git clone <this repo> GrandeBanana && cd GrandeBanana
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
./grandebanana login            # a Chrome window opens: sign in to Google, open Gemini once, then quit that window
./install-launchd.sh            # starts the server in your GUI session and on every login
./grandebanana status
```

Run `login` and `install-launchd.sh` from a Terminal window on the Mac itself, not over SSH: a Chrome started from
SSH cannot open the login keychain and writes empty cookies over the profile's own. Once the server runs, the
client works over SSH too.

The profile, cookie jar, log and pictures live in `state/` (ignored by git). Keep that folder private: it holds a
signed-in Google session.

## Usage

```sh
./grandebanana draw "a red fox in a snowy forest, cinematic" --ratio 16:9 --out ~/project/fox.jpg --label project
./grandebanana draw "put a red saddle on the donkey, keep everything else the same" --ref donkey.jpg
./grandebanana draw --label project < prompt.txt
./grandebanana draw "a red fox" --via chrome     # this one through the real page (see How it works)
./grandebanana status
```

- `--ratio`: 9:16, 16:9, 1:1 and so on. Gemini picks when left out.
- `--out`: the file to write, a `.jpg` or `.jpeg`. Default: `state/out/<time>-<label>.jpg`. Inside the state folder
  only `state/out/` can be written to; any other path there, or another extension, is refused.
- `--ref`: an input picture, repeatable. Use it to edit a picture or to draw from one (style, character or product
  reference). The path is on the machine the server runs on. A `.jpg`, `.jpeg`, `.png`, `.webp`, `.heic` or `.gif`
  file; from inside the state folder only a picture under `state/out/` is taken, anything else there, or another
  extension, is refused.
- `--label`: a short name that shows in the log.
- `--via`: `auto` (default: the library, and the real Gemini page in Chrome when the library cannot draw the
  request), `api` (the library only) or `chrome` (the page only).
- `--account`: with a pool of accounts, draw with this one only (default: an idle one; see
  [Several accounts](#several-accounts)).
- The prompt can also come on stdin.
- Turkish aliases work too: `ciz`, `durum`, `--oran`, `--cikti`, `--referans`, `--etiket`, `--yol`, `--hizli`,
  `--yokla`, `--hesap`.

The output is one JSON line:

```json
{"ok": true, "path": "/Users/you/project/fox.jpg", "full": true, "tries": 1}
{"ok": true, "path": "/Users/you/project/fox.jpg", "full": true, "tries": 1, "via": "chrome"}
{"ok": false, "why": "...", "limit": true, "refused": false}
```

- `via: "chrome"`: the library could not draw this one and the real page did (or `--via chrome` asked for it).
  `state/log.jsonl` has `via` on every draw, and for a page drawing what the library had answered (`library`).
- `full: false`: the full-size download failed and the 768x1376 preview was kept.
- `limit: true`: the account's image quota is used up. The server rests for an hour
  (`GRANDEBANANA_LIMIT_REST_MINUTES`) and answers `limit` until then. Do not retry in a loop.
- `refused: true`: Gemini declined the prompt. Rephrase it.
- `login: true`: the account is not signed in (a profile signed out, or a new one not signed in yet).
- `account`: with a pool, the account that drew it (or the last one asked).

A picture takes about 20-40 seconds. When Gemini answers the library with its error notice or not at all, the
request is asked again (the error notice up to three times in all; an attempt that hangs is cut off after 75
seconds, 100 with input pictures, and is not repeated) and then drawn through the real page, which takes about 30
seconds more. At the very worst a request has 180 seconds with the library and then 170 with the page. Requests that arrive together wait in the queue; a request's time starts when its turn comes.

In a bad spell of the library (two requests in a row that it could not draw within half an hour), `auto` requests
go to the page at once for 20 minutes; the first one after that asks the library again. The spell is kept per caller,
the first word of the label (`bot-photo` and `bot-redraw` are one caller, `film-...` another): the old
call can fail on one caller's scenes and still draw another's. A request its caller calls off while the library has
already spent 45 seconds or more on it (no input pictures, not a quick attempt) counts as a failure too: a working
library draws in 20-40 seconds, and callers such as a bot give up on it before its page. An `auto` request that comes
right after a library failure gets one library attempt of 45 seconds before the page. `api` and `chrome` requests
are not affected (see `SPELL_FAILS` in `grandebanana.py`; 0 switches it off).

**Calling a request off** (HTTP only): a `POST /draw` may carry an `"id"` (any short string of the caller's). When
the caller no longer waits for it, `POST /cancel` (or `/iptal`) with `{"id": "..."}` ends it: still waiting in the
queue it is answered at once without going to Gemini; already drawing, its library or page step is ended (and the
page's Chrome closed), so the next request starts. The answer is `{"ok": false, "cancelled": true, "why": "called
off by the caller"}`. A request with an id whose caller hangs up is called off the same way. Without an id a request
works as before: it is drawn to the end even when its caller has gone. A caller that sends an id must keep its side
of the connection open until the answer (no `shutdown(SHUT_WR)` after the request, as `nc -N` does): a connection
that reads as ended counts as a caller that hung up.

From another machine:

```sh
scp input.jpg server:/tmp/input.jpg
ssh server '~/GrandeBanana/grandebanana draw "..." --ref /tmp/input.jpg --label project'
scp server:<path> .
```

`draw` exits 0 when the picture was drawn, 1 when it was not (the JSON says why), 2 when the server did not answer.

### An OpenAI-compatible gateway

```sh
grandebanana gateway [--port 18830] [--exclude name,name] [--label openai]
```

The pool behind the OpenAI Chat Completions API on `http://127.0.0.1:18830/v1`: `GET /v1/models` and
`POST /v1/chat/completions` (`"stream": true` too), so any tool with an OpenAI-compatible model setting can use the
accounts' Gemini web models. Each request is one question as `grandebanana ask` puts it (the dispatcher, the line,
the next account after a refusal). Models: `karbon`, `neon`, `hydrogen`, `otomatik`, each also as `-low`, `-medium`
or `-high` for the thinking level (`reasoning_effort` too). The messages go to the model as one prompt (instructions,
the earlier turns as a transcript, the message to answer); tools are not called and sampling settings are ignored.
Pictures, videos, sound and PDFs come as base64 `data:` URLs (`image_url`, `file` / `input_file` with `file_data`)
or as a path on the server machine (`file.path`). A `json_object` or `json_schema` response format answers as soon
as the reply's JSON closes. A stream sends a comment line every 10 s while the model is still silent, then the whole
answer in one piece. It listens on 127.0.0.1 only, turns away requests from web pages, and wants
`Authorization: Bearer <key>` when `GRANDEBANANA_GATEWAY_KEY` is set. The answer's `grandebanana` field names the
account, the model and a fallback, if any.

The same gateway also draws and speaks Anthropic: `POST /v1/images/generations` (OpenAI images; `size` such as
`1024x1792` or `aspect` such as `9:16` for the shape, `images` for reference pictures as data: URLs or paths,
`b64_json` by default or `"response_format": "url"` for a link this gateway serves) and `POST /v1/messages` (the
Anthropic Messages API, `"stream": true` too; `thinking.budget_tokens` under 4000 is low, under 16000 medium, more
high; `x-api-key` takes the key). `GET /v1/credits` lists each account's Gemini credits left in its 5-hour and weekly
limits, and every answer's `grandebanana` field carries `credits_left` for the account that answered.

### Questions in text

```sh
grandebanana ask "<question>" [--file clip.mp4] [--model karbon] [--think low] [--account name] [--label project] [--plain]
```

The question goes to one model of the account in a fresh temporary chat and the answer comes back as text:
`{"ok": true, "text": "...", "model": "gemini-karbon", "account": "..."}` (`--plain` prints only the text).
`--model` takes the account's own names, aliases or ids (`karbon`, `neon`, `gemini-4-hydrogen`, `otomatik`) and the
English spellings `carbon`, `hydrogen`, `auto`; the default is `karbon`, `default` leaves the pick to the account.
Accounts do not all offer the same models: one that lacks the model answers `"bad_model": true` and the command
line passes the question to the next account. Questions wait in the same queue as the drawings, go through the
library only (no page fallback), and the image limit's rest does not keep an account out. `POST /ask` (`/sor`) with
`{"prompt", "model", "label", "id"}` is the HTTP form. Exit codes as for `draw`. Each question is its own chat: no
memory of earlier questions.

`--think low|medium|high` (also `düşük`, `orta`, `yüksek`; `"think"` in `POST /ask`) is the Gemini page's thinking
level. The page sets two fields of its generate request for it and the library sets neither as the page does, so the
level is put into the library's request before it goes out; without `--think` the request goes as the library makes
it. Karbon on a small sum (12 Dec 2026): `low` 4-5 s and 16 credits, `medium` 5-12 s and 38, `high` 9-10 s and 47,
the only one that also thinks out loud. The library's own request (no `--think`) already sends field 80 as low
does and measured like `low` (39 s against 46-52 s, 21-32 credits, under load), so `medium` and `high` are what
`--think` adds; for speed a JSON caller uses `stop_at_json` (Karbon, low: 9 s).

`--file` (also `--ref`; repeatable, a path on the server machine) sends a picture, video, sound file or PDF with the
question. Karbon and Hydrogen watch and hear a video (a 20 s clip: dialogue, tone, ambient sound, cuts and
continuity errors, 13-190 s); Otomatik made up sound that was not there, and Neon answered every file with "I only
write text", which comes back as `bad_model`. A question with files gets 300 s per attempt. The files follow the
input-picture rules: a known type, and nothing from a state folder outside its `out/`. The account's credits
(`usage_info` after sign-in) went down by 97 for one 20 s clip with Karbon on an Ultra account (5-hour window about
48,000, weekly 967,680; a Pro account has 2,400 and 48,384).

## Status

```sh
./grandebanana status            # checks the session now, unless a check from the last 60 seconds is at hand
./grandebanana status --fast     # no check: the last known state
./grandebanana status --check    # always check
```

One JSON report (one line when piped, indented on a terminal). Exit 0 when the server answered, 2 when it did not.

Plain `status` signs in to Gemini to see whether the session is still good: a few seconds, up to a minute when the
network hangs, and at most one sign-in a minute. A script that only asks whether the server is up should call
`status --fast` or `GET /health`, which answer at once.

```json
{"ok": true, "busy": false, "limited": false, "account": "default",
 "ready": true, "summary": "ready", "warnings": [], "notices": "log only",
 "server": {"up": true, "pid": 4242, "port": 18820, "since": "2026-01-01 09:00:00", "busy": false},
 "session": {"at": "2026-01-01 12:00:00", "ago": "3 s", "state": "signed-in", "status": "AVAILABLE", "source": "probe"},
 "last_good_draw": {"at": "...", "ago": "12 min", "label": "project", "seconds": 23.4, "path": "...", "full": true},
 "last_draw": {"at": "...", "ago": "12 min", "ok": true, "why": "", "label": "project", "seconds": 23.4},
 "keepalive": {"at": "...", "ago": "8 min", "ok": true, "state": "ok/ok"},
 "last_export": {"at": "...", "ago": "2 h 5 min", "ok": true, "kind": "", "why": "31 cookies copied from Chrome"},
 "chrome": {"holds_profile": false, "binary": "...", "version": "158.0.0.0", "profile_version": "158.0.0.0", "version_ok": true},
 "limit": {"resting": false},
 "jar": {"exists": true, "at": "...", "ago": "8 min", "age_s": 480, "from": "session", "cookies": 31, "signed_in_cookie": true}}
```

- `ok`, `busy`, `limited`, `account`: what `GET /health` says. `ok` means the server answered, nothing more. With
  the server down the report is built from the state files and carries `"ok": false` and `"why": "server: ..."`.
- `ready`: a draw can start now with a session known to be signed in. `summary` is `ready` or `not ready: ...` with
  every reason: the server is down, the limit rest, no cookies, a session that is not signed in, or a signed-in
  record older than a keep-alive interval plus five minutes.
- `session.state`: `signed-in`, `guest` (the copied cookies turned into a guest session; the next draw or
  keep-alive copies fresh ones from Chrome, so this is normal between refreshes), `no-cookies`, `error` (the check
  could not run: no network, a changed page) or `unknown`. `source` says who saw it: `probe`, `draw` or
  `keepalive`. The check is read-only: it signs in with the stored cookies and reads the account status, without
  rotating or writing anything. It is skipped while a draw runs (`session.note` says so).
- `last_good_draw`, `last_draw`, `keepalive`, `last_export`: the latest of each, kept in `state/last.json`.
- `chrome`: the Chrome binary and its version, the version that last opened the profile, and, when a Chrome has the
  profile open, its pid, its state (`running` or `stopped`), whether this tool started it (`ours`) and whether it
  outlived its export (`leftover`).
- `limit`: `resting`, and `until` and `left` while it rests. `jar`: age and origin of the stored cookies (`chrome`:
  copied from the profile; `session`: written back after a draw or keep-alive). Never a cookie value.
- `warnings`: things that do not stop a draw now but will: a stopped or leftover Chrome on the profile, a Chrome
  version the refresh refuses, no Chrome at the configured path, a notice key file that cannot be read, a failed
  keep-alive.
- `notices`: the notice hooks that are set, or `log only`.
- `queue`: requests in the server now, drawing or waiting. `usage`: today's `requests` (sent to Gemini),
  `pictures`, `failed` and `limit_hits`, and `pictures_5h` (pictures of the last five hours, Gemini's usage
  window), kept in `state/usage.json`.
- `awaiting_login`: a new instance whose profile has not been signed in yet (see below). `signed_out`: the last
  cookie copy found the profile signed out and nothing has found it signed in since. `profile_accounts`: the
  Google accounts the profile is signed in to, read from its `Preferences` (the profile is not opened for it).

## Several accounts

Each account gets its own server: its own state folder with its own `config.json` (`GRANDEBANANA_ACCOUNT`,
`GRANDEBANANA_PORT`, `GRANDEBANANA_CHROME_PORT`), Chrome profile, cookie jar, limit rest, notices, counts and
launchd job. One Google account is never in two of them, and never in another tool at the same time.

A pool file lists the state folders, first the one the command line uses by default (`state`):

```json
{"instances": ["state", "state-second"]}
```

It is `pool.json` next to the program (ignored by git), or the file `GRANDEBANANA_POOL` names. Paths are relative
to the pool file's folder, or absolute. Two instances that share an account (whatever its case or `@domain`), a
state folder or a port stop the command line with a message, and a server whose account an earlier instance of the
pool already has does not start.

Adding an account, on the Mac itself:

```sh
mkdir -m 700 state-second
cp state/config.json state-second/config.json    # then set its own ACCOUNT, PORT and CHROME_PORT in it
touch state-second/awaiting-login                # its server waits quietly until the first sign-in
LABEL=local.grandebanana.second GRANDEBANANA_STATE=$PWD/state-second ./install-launchd.sh
echo '{"instances": ["state", "state-second"]}' > pool.json
./grandebanana login --account second            # sign in, check Gemini, quit Chrome (Cmd+Q)
./grandebanana status
```

- `draw` and `ask` without `--account` pick an account that answers, is not resting after its limit and is signed
  in. Among those, in order: one with the model asked for, one with enough Gemini credits left for the request
  (about 25 for a picture, 10 for a question, 150 for a question with files), one with no request running (its
  queue, or the claims of other command lines that are using it, kept in `.pool-claims.json`), the most credits
  left, the fewest pictures in the last five hours, the pool's order. So requests spread over the accounts, two
  command lines started at once get two accounts, the Ultra accounts are used before the Pro one, and a question
  for Karbon never goes to an account without it.
- Credits and models come from each account's last request: the library reads the plan, the credits left in
  Gemini's 5-hour and weekly windows and the model names at every sign-in and after every answer, and the server
  keeps them (`credits` in `status`; a window past its reset counts as unknown, not as empty). A keep-alive every
  30 minutes refreshes them for an account that is not used.
- When every account that suits the request is busy, the request waits in the pool's line (`.pool-line.json`,
  first come first served) and takes the first account that becomes free. A request does not get stuck behind a
  long question on one account while another is idle. After an hour in the line it queues on the account with the
  shortest queue. Inside one server, requests also take their turns in the order they came.
- When the account it picked hits its limit, turns out signed out or does not answer, the next one gets the request.
  A refusal or another failure is the answer (Gemini's trouble is the same on every account).
- When no account can draw, the answer says why for each (`no account can draw now: ...`), with `limit: true` when
  the ones still signed in all rest. Exit 2 when no server answered.
- `--account NAME` draws with that account only, even one the dispatcher would pass over.
- The dispatcher works when the command line's own state folder is in the pool and `GRANDEBANANA_STATE` is not set.
  With `GRANDEBANANA_STATE` set, the command line talks to that server only, as without a pool.
- `status` reports the pool: `ready` when one account can draw now, `summary` with each account that cannot and why,
  `warnings` prefixed with the account, and every account's own report under `accounts`. `status --account NAME`
  is one account's report.
- `login --account NAME` opens that account's profile in a Chrome window and waits until Chrome is quit; then it
  says which Google account the profile is signed in to, and refuses one that another instance has or that is not
  the account's own (`--no-wait` returns at once).
- A new instance's `awaiting-login` file keeps its server quiet: no Chrome, no notices, every draw answered with
  `login: true` and passed over by the dispatcher. The file goes by itself once the profile is signed in to its own
  account (that no other instance has) and Chrome is quit.

## How it works

- `grandebanana.py serve` listens on `127.0.0.1:18820`. Nothing is exposed to the network.
- Drawing is browserless first: `gemini_web_api.py` calls the web app's own back end through gemini-webapi, with
  the account's cookies. Each request is a fresh temporary chat, so nothing stays in the account's history.
- The picture Gemini returns in a temporary chat is a preview. The full-size file is fetched the way the web app's
  Download button does it.
- The call the library sends (`StreamGenerate`) is no longer the one Google's own page uses: since the web build of
  2026-11-12 the page talks to `processSession`. The old call still answers, but in spells, minutes to hours long,
  it answers "Sorry, something went wrong" / "I encountered an error ..." or hangs, while the page itself draws.
  So every attempt is a fresh sign-in and a fresh temporary chat with a time limit of its own, the error notice and
  a hang are asked again after a pause, and a request the library still cannot draw goes to the real page:
  headless Chrome opens the account's profile for that one request, `gemini_web_chrome.py` switches temporary
  chat on, attaches the input pictures, types the prompt and saves the picture with the page's own Download
  button, and Chrome is ended again (about 30 seconds in all; that Chrome holds 1.5 to 1.8 GB of memory while it
  runs, the library about 60 MB). What Gemini
  refuses in its own words, a quota notice and a signed-out profile are not taken to the page: it would say the
  same.
- Chrome also supplies the cookies. Copied cookies turn into a guest session after 30 minutes to a few hours; when
  that happens, headless Chrome opens the profile for a few seconds, the fresh cookies are copied, and the request
  is tried again. No Chrome stays open: one runs only while it copies cookies or draws a request.
- Every 30 minutes the server checks the session and rotates the cookie. When the session has turned into a guest
  one, it copies fresh cookies from Chrome and checks again; the refresh counts only when that second check is
  signed in.
- Measured 8 Dec 2026 (one scene, the same account, a few minutes apart): one scene of 1,800 or 9,200
  characters drew through the library in 25-31 s; the same length with another scene failed twice (210 s) and drew twice (64 and 88 s, two and three attempts), while the page drew it
  in 29-49 s on both accounts. In such spells the length of the prompt is not what matters.
- Log: `state/log.jsonl` (prompts are cut to 120 characters; cookie values are never logged). A request called off
  has `"cancelled": true`; the start of a bad spell is a line with `"spell"`.

## Chrome

- The Chrome a cookie copy or a page drawing starts is always closed again, on every path: `Browser.close`, then
  SIGTERM, then SIGKILL to its process group. (Chrome's crash reporter, a helper of a few MB in a process group of
  its own, ends by itself within a minute or two.) A Chrome that was paused from outside (a memory guard sending SIGSTOP) is killed
  and reported as `Chrome is stopped/unresponsive (pid N ...)`, not as a sign-out.
- A headless Chrome of this tool that is still running from earlier is closed and started afresh, never read: its
  cookies may be hours old. The server also closes one when it starts. A server that is stopped with SIGTERM in the
  middle of a cookie copy kills that copy's Chrome before it exits.
- A Chrome that someone else has open on the profile is never closed, and never driven: a page drawing fails and
  says so. If it is stopped, or has no debugging port, the cookie copy fails and says so; quit that Chrome.
- Cookies are only ever read from a Chrome of this user that holds this profile and is itself the process
  listening on the debugging port (asked from `lsof`; when `lsof` cannot be run, that last check is skipped). If
  something else answers on the port, for example another install with the same `GRANDEBANANA_CHROME_PORT`, the
  copy fails instead of reading it.
- Before a cookie copy starts Chrome, the profile's cookie store is copied aside. If the sign-in cookies are gone
  from the store afterwards (a Chrome that cannot open the login keychain writes empty ones), the copy is put
  back, with its journal, once that Chrome has ended. A cookie copy that never got that far, because the server
  was stopped or killed in the middle, is settled the same way when the server stops, when it starts again, and
  before the next cookie copy.
- **Version guard.** A Chrome of another version than the one that last opened the profile can come up signed out.
  So a cookie copy refuses to start a Chrome whose version differs from the profile's (`chrome.version_ok: false`
  in the status report), and draws then fail with a message that names both versions. Three ways on: point
  `GRANDEBANANA_CHROME` at the Chrome that signed in (a pinned copy never changes), or run `./grandebanana login`
  once with the new Chrome, check that Gemini is still signed in and quit the window, or set
  `GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE=1` to switch the guard off.
- `login`, the cookie copy and the page drawing refuse to run from an SSH shell.
- A page drawing types nothing unless the page shows a signed-in account and temporary chat is on. The page is
  opened with `?hl=en`, so its buttons are found by their English names whatever the account's language is.

## Security

The server has no authentication. Any process on the machine can ask it to draw (using the
account's quota), have it write a `.jpg` to any path that user can write, and upload local pictures to Gemini
through `--ref`. Run it only on a machine you trust.

The output path is judged after symlinks are followed: it must end in `.jpg` or `.jpeg`, and inside the state
folder it must lie under `out/`. So a request cannot write over the settings, the cookie jar, the Chrome profile
or the program itself. An input picture (`--ref`) is judged the same way: a picture extension, both on the name
given and on the file it leads to, and from inside the state folder only a file under `out/`. So a request cannot
have the settings, the cookie jar or a file of the Chrome profile uploaded under a picture's name. With a pool,
the state folders of the other accounts are guarded the same way: only their `out/` can be written to or read from.

Requests from a web page are refused, since a page open in a browser on the same machine can reach `127.0.0.1` too:
403 for a request with an `Origin` header, a `Sec-Fetch-Site` other than `none`, or a `Host` that is not
`127.0.0.1` or `localhost` (DNS rebinding; a request with no `Host` header at all is not from a browser and is let
through); 415 for a `POST /draw` that is not `application/json`; 413 above 1 MB.
A program that calls the HTTP endpoints itself (`POST /draw` with `{"prompt", "out", "aspect", "label", "files", "via",
"id"}`, `POST /cancel` with `{"id"}`, `GET /health`, `GET /status`) must send `Content-Type: application/json` and none
of the browser headers.

`GET /status` tells any local process more than `/health` does: process ids, the Chrome and output paths, the
labels of the last draws and which notice hooks are set (never a cookie value or a key). `GET /status?check=1`
makes the server sign in to Gemini once per call.

## Settings

Environment variables, or `state/config.json` with the same names (the environment wins; an empty value counts
as not set). A `config.json` that cannot be read or a value that makes no sense (a port that is not a number, an
account label that is not a plain folder name) stops the program with a message. An unknown name in the file is
named on stderr and ignored.

| Name | Default | |
|---|---|---|
| `GRANDEBANANA_STATE` | `./state` | state folder (set by `install-launchd.sh`; environment only) |
| `GRANDEBANANA_POOL` | `./pool.json` | the pool file of [Several accounts](#several-accounts) (environment only) |
| `GRANDEBANANA_ACCOUNT` | `default` | a label for the account; names the cookie jar folder |
| `GRANDEBANANA_PORT` | `18820` | server port |
| `GRANDEBANANA_CHROME_PORT` | `18821` | headless Chrome debugging port |
| `GRANDEBANANA_CHROME` | `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` | Chrome binary |
| `GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE` | off | `1` switches the version guard off (see [Chrome](#chrome)) |
| `GRANDEBANANA_CHROME_DRAW` | on | `0`: never draw through the real page; what the library cannot draw fails |
| `GRANDEBANANA_KEEPALIVE_MINUTES` | `30` | minutes between session checks |
| `GRANDEBANANA_LIMIT_REST_MINUTES` | `60` | minutes of rest after the image limit is hit |
| `GRANDEBANANA_NOTICE_GAP_HOURS` | `6` | one notice per kind at most this often |
| `GRANDEBANANA_ASKS_AT_ONCE` | `1` | questions (`/ask`) the account runs at the same time, each in its own chat; drawings still go one at a time |
| `GRANDEBANANA_NOTIFY_URL` | | optional: gets a JSON POST `{"title", "body", "tag", "urgent"}` for each notice |
| `GRANDEBANANA_NOTIFY_KEY_FILE` | | optional: a file whose content is sent with each notice |
| `GRANDEBANANA_NOTIFY_KEY_HEADER` | `Authorization` | the header for that key (`Authorization` sends `Bearer <key>`) |
| `GRANDEBANANA_NOTIFY_COMMAND` | | optional: a command run for each notice (a string split like a shell line; a list in `config.json`) |

## Notices

A notice is sent when the image limit is reached (`limit`), when fresh cookies from Chrome are still not signed in
(`login`), when Chrome is the trouble (`chrome`: stopped, the wrong version, the profile open elsewhere) and when
the session cannot be checked (`error`). A draw sends its notice at once; the keep-alive sends one on the second
failure in a row. Each kind is sent at most once per `GRANDEBANANA_NOTICE_GAP_HOURS`.

- Every notice is written to `state/log.jsonl`, with or without a hook.
- `GRANDEBANANA_NOTIFY_URL` gets `{"title", "body", "tag": "grandebanana-<kind>", "urgent": true}`.
- `GRANDEBANANA_NOTIFY_COMMAND` gets the same JSON plus `"kind"` on stdin, and `GRANDEBANANA_NOTICE_KIND`,
  `GRANDEBANANA_NOTICE_TITLE` and `GRANDEBANANA_NOTICE_BODY` in its environment.
- A notice that reached no hook does not use up the gap: the next one of that kind is sent again.

## Tests

```sh
python3 -m unittest discover -s tests
```

Standard library only: no network beyond 127.0.0.1, no real Chrome, no account. `tests/fake_chrome.py` stands in
for Chrome (it can pause itself, hang, exit, or ignore being closed), `tests/fake_api.py` for `gemini_web_api.py`
and `tests/fake_page.py` for `gemini_web_chrome.py`; every cookie value in the tests is made up.
`tests/test_pool.py` adds small fake servers for other accounts. The 220 tests take about three minutes (`tests/test_cancel.py` and `tests/test_spell.py` cover calling a request off and the bad spells). What `gemini_web_chrome.py` does on the page itself is not covered by them: check it with
`./grandebanana draw "a red apple" --via chrome` (and once with `--ref`).

## Known issues

- **The library's call is a legacy one.** gemini-webapi 2.1.1 (the latest release as of 2026-12-01) sends
  `StreamGenerate`; Google's page moved to `processSession` with the web build of 2026-11-12
  ([HanaokaYuzu/Gemini-API#374](https://github.com/HanaokaYuzu/Gemini-API/issues/374); no released or proposed
  version speaks it yet). On 2026-12-01 the old call drew 4 of 14 plain requests between 14:08 and 14:25 UTC
  (nine error notices and one hang) and none of 9 requests with an input picture between 14:29 and 17:10 UTC (a
  hang each time); from about 22:00 UTC both drew again, with an error notice or a hang now and then. The retries
  and the page drawing above are the answer to that; if Google switches the old call off, every request will go
  through the page until the library catches up.
- A page drawing depends on the page's own names and layout (the prompt box, the temporary-chat button, the upload
  menu, the Download button). If Google changes them, `--via chrome` fails with `temporary chat could not be
  switched on`, `the upload button was not found on the page` or the like; the selectors are at the top of
  `gemini_web_chrome.py`.
- The library keeps a cookie cache in a file named after the value of `__Secure-1PSID` (fixed upstream after
  2.1.1, not released). `gemini_web_api.py` gives it a temporary folder of its own for every call and removes the
  files an earlier version left beside the jar, so no such file stays on disk.
- Gemini often refuses to edit photos of real people.

## License

[AGPL-3.0](LICENSE), the same as gemini-webapi, which this tool imports and patches at run time.
