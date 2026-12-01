# GrandeBanana

A small local image server on top of the Gemini web app. You send it a prompt, it draws the picture with your
Google AI Pro (or Ultra) subscription and gives back the path of the full-size file: 1536x2752 for 9:16,
about 2752x1536 for 16:9. It uses no API credits; drawing counts against the subscription's own image quota.

One Google account, one Chrome profile, one queue. Several projects (scripts, bots, agents) can share it: they all
call the same command and the server draws their requests one at a time.

> [!WARNING]
> GrandeBanana is not made by or affiliated with Google. It drives a consumer subscription through an unofficial
> client ([gemini-webapi](https://github.com/HanaokaYuzu/Gemini-API)). Automated access like this goes against
> Google's terms and can get the account suspended, together with everything else on it. Use a dedicated account,
> keep the volume low, and never let two tools sign in to the same account.

## Requirements

- macOS (it uses launchd, `sips` and the login keychain through Chrome).
- Google Chrome. An auto-updated Chrome can come up signed out of the profile; pinning a copy and pointing
  `GRANDEBANANA_CHROME` at it avoids that.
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
./grandebanana status
```

- `--ratio`: 9:16, 16:9, 1:1 and so on. Gemini picks when left out.
- `--out`: the `.jpg` to write. Default: `state/out/<time>-<label>.jpg`.
- `--ref`: an input picture, repeatable. Use it to edit a picture or to draw from one (style, character or product
  reference). The path is on the machine the server runs on.
- `--label`: a short name that shows in the log.
- The prompt can also come on stdin.
- Turkish aliases work too: `ciz`, `durum`, `--oran`, `--cikti`, `--referans`, `--etiket`.

The output is one JSON line:

```json
{"ok": true, "path": "/Users/you/project/fox.jpg", "full": true, "tries": 1}
{"ok": false, "why": "...", "limit": true, "refused": false}
```

- `full: false`: the full-size download failed and the 768x1376 preview was kept.
- `limit: true`: the account's image quota is used up. The server rests for an hour and answers `limit` until then.
  Do not retry in a loop.
- `refused: true`: Gemini declined the prompt. Rephrase it.

A picture takes about 20-40 seconds. Requests that arrive together wait in the queue; the 180-second budget of
each starts when its turn comes.

From another machine:

```sh
scp input.jpg server:/tmp/input.jpg
ssh server '~/GrandeBanana/grandebanana draw "..." --ref /tmp/input.jpg --label project'
scp server:<path> .
```

## How it works

- `grandebanana.py serve` listens on `127.0.0.1:18820`. Nothing is exposed to the network.
- Drawing is browserless: `gemini_web_api.py` calls the web app's own back end through gemini-webapi, with the
  account's cookies. Each request is a fresh temporary chat, so nothing stays in the account's history.
- The picture Gemini returns in a temporary chat is a preview. The full-size file is fetched the way the web app's
  Download button does it.
- Chrome only supplies the cookies. Copied cookies turn into a guest session after 30 minutes to a few hours; when
  that happens, headless Chrome opens the profile for a few seconds, the fresh cookies are copied, and the request
  is tried again. Chrome is closed the rest of the time.
- Every 30 minutes the server checks the session and rotates the cookie.
- Log: `state/log.jsonl` (prompts are cut to 120 characters; cookie values are never logged).

## Security

The server has no authentication. Any process on the machine can ask it to draw (using the
account's quota), have it write a `.jpg` to any path that user can write, and upload local pictures to Gemini
through `--ref`. Requests from a browser page (anything that sends an `Origin` header) are refused. Run it only on a
machine you trust.

## Settings

Environment variables, or `state/config.json` with the same names (the environment wins):

| Name | Default | |
|---|---|---|
| `GRANDEBANANA_STATE` | `./state` | state folder (set by `install-launchd.sh`) |
| `GRANDEBANANA_ACCOUNT` | `default` | a label for the account; names the cookie jar folder |
| `GRANDEBANANA_PORT` | `18820` | server port |
| `GRANDEBANANA_CHROME_PORT` | `18821` | headless Chrome debugging port |
| `GRANDEBANANA_CHROME` | `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` | Chrome binary |
| `GRANDEBANANA_NOTIFY_URL` | | optional: gets a JSON POST `{"title", "body", "tag", "urgent"}` when the quota runs out or the sign-in drops |
| `GRANDEBANANA_NOTIFY_KEY_FILE` | | optional: a file whose content is sent with each notice |
| `GRANDEBANANA_NOTIFY_KEY_HEADER` | `Authorization` | the header for that key (`Authorization` sends `Bearer <key>`) |

## Known issues

- **`--ref` is broken since 2026-12-01.** Requests with an input picture stall until the 180-second budget runs
  out. The upload succeeds and the stream opens, but the answer never arrives on the `StreamGenerate` stream the
  library reads, while the web app itself still draws from pictures. gemini-webapi 2.1.1 is the latest release as
  of 2026-12-01; see [HanaokaYuzu/Gemini-API#374](https://github.com/HanaokaYuzu/Gemini-API/issues/374) for a
  similar stall. Prompts without `--ref` work.
- Gemini often refuses to edit photos of real people.

## License

[AGPL-3.0](LICENSE), the same as gemini-webapi, which this tool imports and patches at run time.
