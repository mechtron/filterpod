# filterpod

A small Python script that builds a Spotify playlist of podcast episodes you actually want to listen to.

It connects to the Spotify Web API and creates/updates a playlist (default: **"Podcast Queue"**) with filtered episodes, sorted newest-first.

## What it filters out

- **Premium / member-only / not playable** episodes (when Spotify exposes this via `is_playable`, paywall flags, or restriction hints)
- **Almost-finished episodes** (e.g. only a few minutes left, often credits/ads) using Spotify's resume position
- **Likely re-runs/replays** using keyword heuristics (configurable) and duplicate-title detection

> Note: Spotify's API does not expose every podcast platform's paywall metadata consistently. The script uses the signals available from the API and errs on the side of skipping episodes marked unplayable/paywalled.

## Setup

### 1) Create a Spotify Developer app

1. Go to https://developer.spotify.com/dashboard
2. Create an app
3. Add this Redirect URI in the app settings:
   - `http://127.0.0.1:8888/callback`
4. Copy the **Client ID** and **Client Secret**

### 2) Configure environment

```bash
cd /Users/corey/dev/filterpod
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and fill in your Spotify credentials.

### 3) Run

Dry run (no playlist changes):

```bash
python filterpod.py --dry-run --verbose
```

Create/update the playlist:

```bash
python filterpod.py
```

The first run will open a browser for Spotify login/consent and cache a token in `.cache-spotify-token`.

## Configuration

All settings can be set in `.env` (see `.env.example`) and some can be overridden via CLI flags.

Key options:

- `SHOWS` – comma-separated show URLs/URIs/IDs to include. If empty, uses **all shows in your Spotify library**.
- `MIN_REMAINING_MINUTES` – skip in-progress episodes with less than this much time left (default: `3`)
- `MAX_EPISODES_PER_SHOW` – max episodes to pull per show (default: `5`)
- `MAX_PLAYLIST_EPISODES` – max total episodes in the playlist (default: `100`)
- `RERUN_KEYWORDS` – comma-separated keywords used to detect reruns/replays

CLI examples:

```bash
# Be stricter about "almost finished" episodes
python filterpod.py --min-remaining-minutes 5

# Only pull top 2 per show, 30 total
python filterpod.py --max-per-show 2 --max-total 30

# Preview decisions
python filterpod.py --dry-run --verbose
```

## How it works (high level)

1. Authenticates with Spotify using OAuth (Spotipy)
2. Reads your saved shows (or `SHOWS` from config)
3. Fetches recent episodes for each show (with `market=from_token` for playability info)
4. Filters episodes using resume/playability/paywall/keyword/duplicate-title rules
5. Creates or updates a playlist with the filtered episode URIs (newest first)

## Limitations / notes

- **Paywall detection is best-effort.** Spotify's API fields vary by market/show; some premium-only episodes may not be explicitly flagged.
- **Rerun detection is heuristic.** Keyword matching + duplicate normalized titles catches common cases, but not all.
- The script replaces the playlist contents each run (so it stays fresh).
- This is designed for personal use on your own account.

## Possible next improvements

- Add a local SQLite history of episodes you've already listened to (to suppress reruns across title variations)
- Add per-show rules (e.g., different `min_remaining` or keywords per podcast)
- Add a "only unplayed" or "include in-progress" mode toggle
- Schedule via `cron`/launchd to refresh automatically
