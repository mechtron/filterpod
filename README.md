# filterpod

A small Python app/script that builds a Spotify playlist of podcast episodes you actually want to listen to.

It connects to the Spotify Web API and creates/updates a playlist (default: **"Podcast Queue"**) with filtered episodes, sorted newest-first (with optional favorite shows prioritized at the top).

## What it filters out

- **Premium / member-only / not playable** episodes (when Spotify exposes this via `is_playable`, paywall flags, or restriction hints)
- **Almost-finished episodes** (e.g. only a few minutes left, often credits/ads) using Spotify's resume position
- **Likely re-runs/replays** using keyword heuristics (configurable) and duplicate-title detection

> Note: Spotify's API does not expose every podcast platform's paywall metadata consistently. The script uses the signals available from the API and errs on the side of skipping episodes marked unplayable/paywalled.

## Project layout

- `filterpod.py` – core logic + local CLI
- `lambda_function.py` – AWS Lambda handler (`handler`)
- `template.yaml` – AWS SAM template (scheduled Lambda)
- `.env.example` – local config template

---

## Local setup (CLI)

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

---

## AWS Lambda deployment (free-tier friendly)

The code is Lambda-ready (`lambda_function.handler`). The main challenge with Spotify on Lambda is **auth**: Spotify OAuth requires an initial interactive login to get a refresh token. Lambda should then run non-interactively using that cached token.

### Free-tier settings (recommended)

To stay comfortably within AWS Lambda's free tier, use a small/occasional setup:

- **Memory:** `128 MB` (set in `template.yaml`)
- **Timeout:** `30 seconds` (usually plenty; Spotify API calls are small)
- **Schedule:** `rate(12 hours)` or `rate(1 day)` (default in template is 12 hours)
- **Architecture:** `arm64` (good performance/cost profile)
- **Secret storage:** prefer **SSM Parameter Store** parameter for the token cache JSON to avoid Secrets Manager charges outside trial
- **No VPC:** do **not** attach the function to a VPC (avoids NAT Gateway costs and keeps Spotify API access simple)
- **No extra services:** only Lambda + EventBridge schedule + logs/SSM parameter are needed
- **Scope the work:** set `SHOWS` to only the podcasts you care about (fewer API calls, faster runs)

With a daily or twice-daily schedule, usage is tiny compared to the monthly Lambda free tier (requests + compute). CloudWatch Logs will store a small amount of logs; set a short log retention period (e.g. 7-14 days) if you want to minimize log storage cost.

### How auth works on Lambda

- Locally, run once to generate `.cache-spotify-token` (Spotipy cache file).
- Provide that token cache JSON to Lambda via one of:
  - `SPOTIFY_TOKEN_SSM_PARAM` (recommended for free tier: SSM Parameter Store parameter containing the JSON), or
  - `SPOTIFY_TOKEN_CACHE_JSON` (env var / secret-injected env var), or
  - `SPOTIFY_TOKEN_SECRET_ID` (Secrets Manager secret containing the JSON; may cost outside trial)
- In Lambda, `filterpod.py` seeds the token cache into `/tmp` and Spotipy refreshes the access token automatically.

**Important:** the cached token JSON must include a `refresh_token`.

### Required Lambda environment variables

- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_CLIENT_SECRET`
- `SPOTIFY_REDIRECT_URI` (must match one registered in your Spotify app; value itself isn't used for browser auth in Lambda)
- One token source: `SPOTIFY_TOKEN_CACHE_JSON` **or** `SPOTIFY_TOKEN_SECRET_ID` **or** `SPOTIFY_TOKEN_SSM_PARAM`

Optional:

- `SHOWS` (comma-separated show URLs/IDs; empty = all saved shows in your library)
- `FAVORITE_SHOWS` (comma-separated show URLs/IDs to prioritize at the top; order matters)
- `PLAYLIST_NAME` (default `Podcast Queue`)
- `PLAYLIST_DESCRIPTION`
- `PLAYLIST_ID` (use an existing playlist instead of creating/finding by name)
- `MIN_REMAINING_MINUTES` (default `10`)
- `MAX_EPISODES_PER_SHOW` (default `5`)
- `MAX_PLAYLIST_EPISODES` (default `100`)
- `RERUN_KEYWORDS` (comma-separated)
- `DRY_RUN`, `INCLUDE_PLAYED`, `PUBLIC_PLAYLIST`, `VERBOSE` (`true`/`false`)

### Lambda event payload (optional overrides)

You can invoke the function with a JSON event to override config for a single run:

```json
{
  "dry_run": true,
  "max_per_show": 2,
  "max_total": 30,
  "shows": ["https://open.spotify.com/show/..."]
}
```

The handler returns:

```json
{
  "statusCode": 200,
  "body": { "...": "run result including selected episodes and playlist URL" }
}
```

### Option A: Deploy with AWS SAM (recommended)

This repo includes `template.yaml` for a scheduled Lambda (defaults tuned for free-tier usage).

Prereqs:
- AWS SAM CLI installed
- AWS credentials configured

Build & deploy:

```bash
cd /Users/corey/dev/filterpod
sam build
sam deploy --guided
```

During guided deploy, provide:
- Spotify client ID/secret
- Token source (recommended): `SPOTIFY_TOKEN_SSM_PARAM` (SSM parameter name holding the `.cache-spotify-token` JSON)
  - or `SPOTIFY_TOKEN_CACHE_JSON` directly
- schedule (default is every 12 hours)

The template creates an EventBridge schedule that invokes the function automatically.

#### Free-tier tip: store token in SSM Parameter Store

Create a SecureString parameter with the contents of `.cache-spotify-token` (JSON) and pass its name as `SPOTIFY_TOKEN_SSM_PARAM` (for example `/filterpod/spotify_token_cache`). This avoids Secrets Manager charges outside trial.

If you use `SPOTIFY_TOKEN_SECRET_ID` / `SPOTIFY_TOKEN_SSM_PARAM`, make sure the Lambda role has permission to read that secret/parameter (the SAM template includes basic policies when those params are set).

### Option B: Zip deployment (manual)

1. Build the deployment zip (on the same OS/arch family as your Lambda target when possible; for pure-Python deps this is usually fine on macOS):

```bash
cd /Users/corey/dev/filterpod
make lambda-package
# or: ./scripts/build-lambda-package.sh
```

This creates `dist/filterpod-lambda.zip`.

2. Create a Lambda function (Python 3.12) and upload `dist/filterpod-lambda.zip`
3. Set handler to `lambda_function.handler`
4. Set env vars (including `SPOTIFY_TOKEN` / token source vars)
5. Add an EventBridge schedule trigger if you want automatic refreshes

### Option C: Container image

You can also package as a Lambda container image (useful for dependency consistency). Use a Python base image, copy the code, `pip install -r requirements.txt`, and set CMD to `lambda_function.handler`.

---

## Configuration (CLI and Lambda)

- `SHOWS` – comma-separated show URLs/URIs/IDs. If empty, uses **all shows in your Spotify library**.
- `FAVORITE_SHOWS` – comma-separated show URLs/URIs/IDs to prioritize at the top of the playlist (order matters)
- `PLAYLIST_ID` – optional existing playlist ID to update (skips create/find-by-name)
- `MIN_REMAINING_MINUTES` – skip in-progress episodes with less than this much time left (default: `10`)
- `MAX_EPISODES_PER_SHOW` – max episodes to pull per show (default: `5`)
- `MAX_PLAYLIST_EPISODES` – max total episodes in the playlist (default: `100`)
- `RERUN_KEYWORDS` – comma-separated keywords used to detect reruns/replays

CLI examples:

```bash
# Be stricter about "almost finished" episodes
python filterpod.py --min-remaining-minutes 5

# Only pull top 2 per show, 30 total
python filterpod.py --max-per-show 2 --max-total 30

# Prioritize favorite podcasts at the top
python filterpod.py --favorite-shows "https://open.spotify.com/show/AAA,https://open.spotify.com/show/BBB"

# Update a specific existing playlist
python filterpod.py --playlist-id YOUR_PLAYLIST_ID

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
- For Lambda, keep `SPOTIFY_TOKEN_CACHE_JSON` in a secret store (Secrets Manager / SSM SecureString) rather than plain text when possible.
- Spotify tokens/refresh behavior can change; if refresh fails, regenerate `.cache-spotify-token` locally and update the secret.
- If Spotify returns `403 Forbidden` when creating playlists (even with correct scopes), your app may be in Development Mode and the account is not allowed in User Management, or the token belongs to a different app/account. Use `python test-api.py` to diagnose. Workaround: create the playlist manually in Spotify and run with `--playlist-id <id>` (or set `PLAYLIST_ID`).

## Possible next improvements

- Add a local SQLite/DynamoDB history of listened episodes (to suppress reruns across title variations)
- Add per-show rules (e.g., different `min_remaining` or keywords per podcast)
- Store the refreshed token cache back to Secrets Manager/SSM after refresh (token rotation hygiene)
- Add a "only unplayed" or "include in-progress" mode toggle
