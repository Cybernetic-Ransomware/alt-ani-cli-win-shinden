# alt-ani-cli-win

![Python](https://img.shields.io/badge/python-3.14-3776AB?style=for-the-badge&logo=python&logoColor=white)
![yt-dlp](https://img.shields.io/badge/yt--dlp-FF0000?style=for-the-badge&logo=youtube&logoColor=white)
![Rich](https://img.shields.io/badge/Rich-FAD000?style=for-the-badge&logo=python&logoColor=black)
![InquirerPy](https://img.shields.io/badge/InquirerPy-4B8BBE?style=for-the-badge&logo=python&logoColor=white)
![Ruff](https://img.shields.io/badge/Ruff-FCC21B?style=for-the-badge&logo=ruff&logoColor=black)
![Pytest](https://img.shields.io/badge/pytest-0A9EDC?style=for-the-badge&logo=pytest&logoColor=white)
![UV](https://img.shields.io/badge/UV-DE5FE9?style=for-the-badge&logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-EUPL--1.2-003399?style=for-the-badge)

Python CLI for watching and downloading anime from [shinden.pl](https://shinden.pl), optimised for Windows (PowerShell / Windows Terminal).

## Requirements

- Python 3.14+ managed by [uv](https://docs.astral.sh/uv/)
- [mpv](https://mpv.io/) or [mpv.net](https://github.com/mpvnet-player/mpv.net) for playback
  ```powershell
  winget install mpv.net   # or: scoop install mpv
  ```
- [ffmpeg](https://ffmpeg.org/) (optional) — yt-dlp downloads HLS natively; when ffmpeg is available it remuxes
  the result into a proper MP4. Without it, an HLS download stays an MPEG-TS stream despite the `.mp4` extension.
  ```powershell
  winget install ffmpeg    # or: scoop install ffmpeg
  ```
- [Docker](https://www.docker.com/) — required to run FlareSolverr (see below)

## Cloudflare bypass setup

Shinden.pl is protected by Cloudflare bot detection. The app uses
[FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) — a headless Chrome proxy — to
solve the JS challenge and obtain a `cf_clearance` cookie.

**Option A — FlareSolverr on the local machine:**

```powershell
docker run -d --name flaresolverr --restart unless-stopped -p 127.0.0.1:8191:8191 ghcr.io/flaresolverr/flaresolverr

[System.Environment]::SetEnvironmentVariable("ALT_ANI_CLI_FLARESOLVERR_URL", "http://localhost:8191", "User")
```

**Option B — FlareSolverr on a home server (no Docker on the PC):**

```powershell
# Deploy once on the server
ssh user@192.168.0.x "docker run -d --name flaresolverr --restart unless-stopped -p 8191:8191 ghcr.io/flaresolverr/flaresolverr"

# Point the app to it (permanent, survives reboots)
[System.Environment]::SetEnvironmentVariable("ALT_ANI_CLI_FLARESOLVERR_URL", "http://192.168.0.x:8191", "User")
```

The `cf_clearance` cookie is cached locally and reused until it expires (~1-2 hours).
Only the first request after expiry is slow (~20 s); all subsequent ones are instant.

## Installation

```powershell
git clone https://github.com/Cybernetic-Ransomware/alt-ani-cli-win-shinden
cd alt-ani-cli-win-shinden
uv sync --no-group dev
```

`uv sync` installs `alt-ani-cli` into the project's `.venv`, not onto `PATH`. Run it from the repository with
`uv run alt-ani-cli …`, or activate the environment first (`.venv\Scripts\Activate.ps1`) to type `alt-ani-cli`
directly as in the examples below.

### Linux

```bash
sudo apt install mpv ffmpeg   # Debian/Ubuntu
docker run -d --name flaresolverr --restart unless-stopped -p 127.0.0.1:8191:8191 ghcr.io/flaresolverr/flaresolverr
```

Set the FlareSolverr URL permanently for the shell you use; fish does not read `~/.bashrc`:

```bash
echo 'export ALT_ANI_CLI_FLARESOLVERR_URL="http://localhost:8191"' >> ~/.bashrc   # bash
set -Ux ALT_ANI_CLI_FLARESOLVERR_URL http://localhost:8191                        # fish
```

To run `alt-ani-cli` from any directory, link it into a directory on `PATH` (run from the repository root):

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/.venv/bin/alt-ani-cli" ~/.local/bin/alt-ani-cli
```

## Usage

```
alt-ani-cli [OPTIONS] [QUERY...]
```

Run without arguments for an interactive wizard (search → select series → pick episodes → choose player → quality → action).

### Flags

| Flag | Description |
|------|-------------|
| `QUERY` | Title to search on shinden.pl |
| `--url URL` | Skip search — use a direct series URL |
| `-c`, `--continue` | Resume from watch history (with `-d`: resume from download history — first episode not yet downloaded) |
| `-d`, `--download` | Download instead of playing |
| `-D`, `--delete-history` | Clear watch and download history and exit |
| `-e`, `--episode RANGE` | Episode number or range: `5`, `1-5`, `-1` (last), `"1 5 7"` (quote a list, or its numbers after the first are read as the query) |
| `-q`, `--quality QUALITY` | Quality: `best`, `worst`, `1080p`, `720p` … (default: interactive menu; `best` with `-S` or when stdin is not a terminal) |
| `-S`, `--select-nth N` | Auto-select N-th search result (1-based, skips menus); refused when results may be missing from the list |
| `-v`, `--vlc` | Use VLC instead of mpv |
| `--no-detach` | Run player in foreground (blocks terminal) and show its messages; does not write a log file |
| `--mpv-log` | Write mpv's log to a file (mpv only, off by default, no abbreviations); see [mpv log and privacy](#mpv-log-and-privacy) |
| `--debug` | Print stream diagnostics (hosts, quality, protocol, container, header names), do not launch player; full URLs and header values are never shown |
| `--player-name NAME` | Filter by player name (`CDA`, `Mp4upload`, …) |
| `--lang {pl,jp,en}` | Filter by audio language |
| `--subs {pl,en,none}` | Filter by subtitle language |
| `--allow-fallback` | When `--lang`/`--subs`/`--player-name` match nothing, use the full player list instead of failing |
| `--show-sources` | Interactive mode only — resolve and show each player's real host in the picker (slow: ~7 s per player due to antibot delay) |
| `--cookies-file PATH` | Netscape cookies file (for age-gated content) |
| `--cookies-browser NAME` | Extract cookies from browser (`chrome`, `firefox`, …) |
| `-V`, `--version` | Print the version and exit |

### Examples

```powershell
# Interactive wizard
alt-ani-cli

# Search and pick interactively
alt-ani-cli fate strange fake

# Auto-select first result, watch episode 1
alt-ani-cli -S 1 -e 1 soul eater

# Watch a specific series by URL
alt-ani-cli --url https://shinden.pl/series/65137-fate-strange-fake

# Download episodes 1–3 in 720p
alt-ani-cli -d -e 1-3 -q 720p --url https://shinden.pl/series/65137-fate-strange-fake

# Resume from history
alt-ani-cli -c

# Download the next missing episode of the most recently downloaded series
alt-ani-cli -c -d

# Polish dub only
alt-ani-cli --lang pl vinland saga

# Japanese audio + Polish subtitles
alt-ani-cli --lang jp --subs pl berserk

# CDA with age-gate — use browser cookies
alt-ani-cli --cookies-browser chrome --url https://shinden.pl/series/...
```

### mpv log and privacy

`--no-detach` and `--mpv-log` are independent; use either one or both when playback misbehaves:

```powershell
# mpv messages in the terminal and a log file
alt-ani-cli --no-detach --mpv-log -S 1 -e 1 soul eater
```

- `--mpv-log` writes `mpv-debug.log` in the cache directory: `%LOCALAPPDATA%\alt-ani-cli\alt-ani-cli\Cache` on Windows,
  `~/.cache/alt-ani-cli` (or `$XDG_CACHE_HOME/alt-ani-cli`) on Linux. The file can contain full URLs, tokens, cookies and
  credentials, so remove them before sharing it. VLC ignores the flag.
- `--no-detach` leaves mpv's own messages in the terminal. When playback fails, mpv may print the full stream URL there,
  including any token.

Without `--mpv-log` the CLI does not ask mpv for a log file, but your own mpv configuration still can. Earlier versions wrote
`mpv-debug.log` on every mpv run; an old file may remain after an update, and you can delete it by hand once mpv is closed.

### Resume from history

When continuing a series, the episode picker opens on the first unwatched episode and
shows only the unwatched ones. Watched episodes stay reachable — scrolling up reveals
them one by one (marked with ✓), growing the list up to 15 rows, after which it scrolls
as a sliding window.

### Player selection

Players are sorted automatically:

- **Watch mode**: PL audio → JP → EN
- **Download mode**: JP audio → EN → PL

Within the same audio language, PL subtitles come first, then EN, then the rest; after that the highest resolution wins.

Failed players are marked with `✗` and can be retried interactively.

The last entry of the player menu, "Otwórz odcinek w przeglądarce", opens the plain shinden.pl episode page in the
default browser. Opening it sends no additional player API requests (`--show-sources` may already have queried the API before
the menu appeared). The menu then comes back; an episode opened this way is not marked as watched.

### When no source works

When every listed source of an episode has failed to give a stream while watching, interactive mode asks what to do:

- **Wróć do odcinków** — the default, also on Esc; ends the queue and goes back to the episode list,
- **Otwórz odcinek w przeglądarce** — opens the episode page, then returns to the episode list,
- **Pomiń odcinek i kontynuuj** — shown only when the queue has more episodes; goes on to the next one.

The list respects the source filters, and an episode opened this way is not marked as watched. Downloads, `--debug` and
non-interactive runs do not show this menu.

### When shinden refuses the player API

All players of an episode share one shinden API. When it refuses access (HTTP 401/403/429, or a protection code such as
`turnstile`), trying another player would not help, so interactive mode stops the queue, shows the episode number, the cause
and the requested wait when shinden sent one, and offers two choices:

- **Wróć do odcinków** — the default, also on Esc; back to the episode list without another request,
- **Otwórz odcinek w przeglądarce** — opens the episode page, then returns to the episode list.

The refusal is not remembered: picking an episode again is a new attempt. The browser opens only when you choose it and gets
only the episode page address; if it cannot be started, the address is printed instead. Non-interactive runs keep exiting with code 1.

### Environment variables

| Variable | Description |
|----------|-------------|
| `ALT_ANI_CLI_FLARESOLVERR_URL` | FlareSolverr URL for Cloudflare bypass (e.g. `http://localhost:8191`) |
| `ANI_CLI_PLAYER` | Full path to the player executable: mpv/mpv.net, or VLC when `-v` is used |
| `ALT_ANI_CLI_ANTIBOT_DELAY` | Seconds to wait between API calls (default: `5.0`) |
| `ALT_ANI_CLI_XHR_BACKEND` | Player API backend: `new` (shinden.pl/xhr with the episode page token, default) or `api4` (legacy guest endpoint) |

## Downloads

Files are saved to `%USERPROFILE%\Videos\alt-ani-cli\` by default, on Linux to `alt-ani-cli` in the user's videos directory
(`XDG_VIDEOS_DIR`, usually `~/Videos`).

## History

Watch and download history is kept in a local SQLite file, `history.db`, in the application's data directory.
A `history.json` written by an earlier version is imported once on the first start: the JSON file is only read,
a `history.json.pre-sqlite.bak` copy is placed next to it, and entries that cannot be read are skipped.
`-D` clears the history without bringing the old file back. Details are in
[ADR-0002](docs/adr/0002-core-cli-split.md#history-migration).

The same file also holds state prepared for the Android client (watch progress, a download queue and an offline
library; [ADR-0004](docs/adr/0004-local-state-model.md)). `-D` does not remove it. When a database with
an older schema is upgraded, a verified copy `history.db.schema-<version>.<time>.bak` is written next to it first; a build
with the older schema refuses the upgraded file, and restoring that copy is the way back. Release 0.3.0 kept history in
`history.json` only.

## Development

For branching, integration, and release rules, see [ADR-0001](docs/adr/0001-branching-and-release-flow.md).

### Project layout

A uv workspace; architecture and layer rules are described in [ADR-0002](docs/adr/0002-core-cli-split.md).

| Path | What it is |
|------|------------|
| `packages/core` | `alt-ani-core` — the engine: Shinden integration, extractors, downloads, history. No terminal, no desktop paths |
| `apps/cli` | `alt-ani-cli-win` — this CLI: arguments, menus, mpv/VLC, paths, Polish texts |
| `apps/android` | Android app (Catalog tab: search → episode → Media3 playback on the engine; Settings tab: preferences; Tech tab: diagnostics) and `alt_ani_bridge`, a JSON facade over the engine ([ADR-0003](docs/adr/0003-android-feasibility.md)); not built or tested by CI |
| `tests` | One Python suite for the workspace, including `tests/architecture` (layer rules) and `tests/bridge`; the Android Kotlin tests are run with Gradle ([apps/android/README.md](apps/android/README.md)) |

One-time setup:

```powershell
uv sync                       # install all dependencies
uv run pre-commit install     # install git hooks
```

Day-to-day with [just](https://github.com/casey/just):

```powershell
just test           # run tests
just lint           # ruff check + format check, ty, import contracts, codespell, bandit
just format         # apply ruff formatting
just package        # build both wheels and check them in clean virtual environments
just test-live      # opt-in checks against live shinden.pl; all skipped without ALT_ANI_CLI_FLARESOLVERR_URL
just audit-live     # the same checks, but anything that did not run gives a non-zero exit code
just replay-failures "PATH_TO_LOG"  # replay resolve_result failures from a diagnostics session log
```

## Supported video hosts

Native extractors: mp4upload, streamtape, dood, Lycoris Cafe, Vidara/Viewdara, Playmate, Uqload, Flyf,
Streamcash, streamwish/filemoon/morencius family (JWPlayer).

CDA, sibnet, VK and pixeldrain go straight to yt-dlp, which supports them natively (CDA embed URLs are rewritten first).

Lycoris Cafe embeds are resolved through the host API and expose the available direct qualities (`1080p`, `720p`, `480p`) plus `source-mkv` when the API provides it.

All other hosts fall back to yt-dlp (1500+ supported sites).

**Not supported: voe.sx and bysesukior.com.** Their pages expose no video URL without running JavaScript in a browser, so
they fail fast with a clear message.

**Not supported: mega.nz.** MEGA serves end-to-end encrypted files (AES-128-CTR, decryption key
in the URL fragment), so this project cannot hand the stream directly to yt-dlp or mpv without a
custom decrypting proxy — the host fails fast with a clear message instead of attempting extraction.

> **TODO — full MEGA player support**: call the MEGA API for the direct (encrypted) file URL,
> decrypt AES-128-CTR on the fly through a local streaming proxy for mpv, and add a custom
> download path bypassing yt-dlp. Requires a new crypto dependency (e.g. `pycryptodome`).

## Security notes

**`GUEST_AUTH` token** — the value hardcoded in `alt_ani_core/config.py` is a public guest token issued by shinden.pl for unauthenticated API access.

It encodes the literal string `_guest_:0,5,21000000,255,4174293644` in Base64. Any visitor to shinden.pl receives the same token, so it is safe to commit and share openly.

**Episode page token** — the default player API uses the short-lived token each episode page carries. It is kept in memory for that episode only and is never written to history, caches or the diagnostics log.

**Diagnostics log and messages** — a player API error shows the server's code only when it is one of the six known block codes; any other code is left out. Series titles, episode titles and player names are written to the log, and shown in status messages, as they are, except for a part that becomes `<redacted>`:

- an address with a scheme, one that starts with `//` and a host, or a host with a path and a query or fragment (`cdn.example/video?abc`);
- the value of an `Authorization` (also `authorization=…`), `Cookie`, `Set-Cookie` or API key header, a JWT, or a pair such as `token=…`, whose value in straight quotes is hidden up to the closing quote, spaces included;
- the word after `Basic` when it decodes to `user:password`, and the word after `Basic` or `Bearer` when it is built like a token: a digit between letters, an underscore, `=` padding, several inner capitals, 20 letters and digits in a row, or 16 characters with a digit.

This recognises shapes, not secrets. An opaque token alone in a title, a short one after `Bearer` without such a shape (`Bearer abcdef`, `Bearer abc123`) or a path without a query looks like ordinary text and stays; an ordinary title built like one of the above is partly hidden. Menus of series, episodes and players, watch history and the title given to the player keep the exact text.

A downloaded file is still named after the exact title, without most punctuation. When the title holds a part hidden by the rules above, messages about the file show `<redacted>` in place of the whole title (`…/<redacted> - ep1.mp4`), or `<redacted>` alone when the name on disk is not the expected one; the file on disk is not renamed. Read a log before sharing it, and remember that a folder listing shows the real names.

**What to attach to a bug report** — the command without private arguments, the version, the error message and the few log lines around the failure are usually enough. Before posting:

- Session logs are written without stream URLs, headers or tokens, apart from what the limits above let through in a name.
  They do show what you watched and when, and may contain local paths with your user name.
- A Python traceback in the terminal can show local paths and real file names, including a credential left in a file name.
- Logs written before titles and player names were cleaned may hold credentials in those names. `just replay-failures` prints the names as stored, so check its output too. Old files are never rewritten; delete them if in doubt.
- Do not attach `mpv-debug.log`, player output from `--no-detach`, `cf_clearance.json`, the history database or full playback URLs. Your own mpv or yt-dlp configuration may write further logs.
- Output of the scripts in `tools/` is meant for development; read it as carefully as a log.

## Developer tools

Scripts in `tools/` are used during development to inspect the shinden.pl API. They are not required for normal use.

| Script | Purpose |
|--------|---------|
| `tools/debug_embed.py <url>` | Scans a player JS bundle for CDN domains and HLS/token patterns — used to reverse-engineer new embed hosts |
| `tools/replay_failed_resolvers.py <log>` | Replays `resolve_result ok=False` entries from a diagnostics session log against live hosts, showing a BEFORE/NOW comparison per case — also available as `just replay-failures <log>` |
| `tools/check_packaging.py` | Builds both wheels and checks entry points, packaged content and a terminal-free engine in clean virtual environments — also `just package` |
| `tools/offline_queue.py` | Tries the offline download executor by hand on throwaway data served from a local file |
| `tools/audit_live.py` | Runs `tests/live` strictly and ends with a `LIVE AUDIT: <status>` line — also `just audit-live` |

Run `uv run python tools/audit_live.py` directly when the exact exit code matters: `just` may replace it with its own on Windows.
Exit codes:

| Code | Status | Meaning |
|------|--------|---------|
| 0 | `PASS` | every live test ran and passed |
| 10 | `NOT_EXECUTABLE` | `ALT_ANI_CLI_FLARESOLVERR_URL` is not set, or no test passed because all were skipped |
| 11 | `PARTIAL` | the tests that ran passed, but some were skipped or deselected |
| 5 | `NOT_EXECUTABLE` | pytest collected no live tests |
| 1–4, 6 | `FAIL` | pytest's own code: failures or errors, interruption, internal error, usage error, warning limit exceeded |

The audit always runs the whole of `tests/live`. It takes no arguments and stops with code 4 before any request when it gets
some or when `PYTEST_ADDOPTS` is set; `addopts` from `pyproject.toml` is ignored. To run a part of the suite, use pytest or
`just test-live`. It cannot tell that a test was removed from the repository, or left out by a `conftest.py`, other pytest
settings or a plugin, and `PASS` covers only what the tests assert — it does not confirm playback.

Before the status line the audit prints what the passed tests measured, one `LIVE DATA` line per record. The numbers are
information only and never change the status. An example with made-up values:

```text
LIVE DATA series series_id=61064 hits=4 total=4 pages_fetched=1 complete=yes incomplete_reason=none episode_id=227851 sources=9
LIVE DATA catalogue_page series_id=12 page=1 rows=100 playable=0 unavailable=100
LIVE DATA parse_time backend=selectolax rows=100,100 bytes_max=74028 p95_ms=3.8
LIVE DATA parse_time backend=stdlib rows=100,100 bytes_max=74028 p95_ms=11.1
LIVE AUDIT: PASS passed=15 failed=0 errors=0 skipped=0 deselected=0
```

| Record | Fields |
|--------|--------|
| `series` | search hits collected (`hits`) and the site's own counter (`total`), result pages read, completeness, the episode checked and its usable `sources` |
| `catalogue_page` | raw `rows` on one page of a long episode list, split into `playable` and `unavailable` |
| `parse_time` | episode list parsing on this computer per HTML backend: `rows` on each page, largest page in bytes, 95th percentile in milliseconds |

`unknown` means the page gave no such value, which is not the same as `0`; `unrecognised` replaces a value the report does not expect.

```powershell
uv run python tools/debug_embed.py https://example-embed-host.com/e/abc123
just replay-failures "$env:LOCALAPPDATA\alt-ani-cli\alt-ani-cli\Cache\diagnostics\session_20260919_232825_752907.log"
```
