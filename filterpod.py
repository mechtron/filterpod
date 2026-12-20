#!/usr/bin/env python3
"""
filterpod - Build a Spotify playlist of podcast episodes you actually want to listen to.

Filters out:
- premium/member-only or otherwise unplayable episodes (when detectable)
- episodes you've mostly finished (small remaining time)
- likely re-runs/replays (keyword heuristics + duplicate-title detection)

Works as:
- Local CLI: python filterpod.py --dry-run
- AWS Lambda: lambda_function.handler (see lambda_function.py)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Optional

import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth

try:
    from dotenv import load_dotenv
except Exception:  # optional for Lambda deployments
    def load_dotenv(*args, **kwargs):
        return False


SCOPES = [
    "user-library-read",
    "user-read-playback-position",
    "playlist-read-private",
    "playlist-modify-private",
    "playlist-modify-public",
]

DEFAULT_RERUN_KEYWORDS = [
    "rerun", "re-run", "replay", "encore", "rebroadcast",
    "classic episode", "from the archive", "best of",
]


@dataclass
class Episode:
    uri: str
    id: str
    name: str
    show_name: str
    show_id: str
    release_date: Optional[dt.date]
    duration_ms: int
    resume_position_ms: int
    fully_played: bool
    is_playable: Optional[bool]
    is_paywalled: bool
    description: str

    @property
    def remaining_ms(self) -> int:
        # Spotify's resume_point is the position to resume from.
        # If fully played, treat remaining as 0.
        if self.fully_played:
            return 0
        remaining = self.duration_ms - max(self.resume_position_ms, 0)
        return max(remaining, 0)

    @property
    def remaining_minutes(self) -> float:
        return self.remaining_ms / 60000.0

    @property
    def progress_ratio(self) -> float:
        if self.duration_ms <= 0:
            return 0.0
        return min(max(self.resume_position_ms / self.duration_ms, 0.0), 1.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "id": self.id,
            "name": self.name,
            "show_name": self.show_name,
            "show_id": self.show_id,
            "release_date": self.release_date.isoformat() if self.release_date else None,
            "duration_ms": self.duration_ms,
            "resume_position_ms": self.resume_position_ms,
            "fully_played": self.fully_played,
            "is_playable": self.is_playable,
            "is_paywalled": self.is_paywalled,
            "remaining_minutes": round(self.remaining_minutes, 2),
        }


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Create/update a filtered Spotify podcast playlist.")
    p.add_argument("--config", default=".env", help="Path to .env config file (default: .env)")
    p.add_argument("--dry-run", action="store_true", help="Show what would be added without modifying playlists")
    p.add_argument("--playlist-name", default=None, help="Override PLAYLIST_NAME")
    p.add_argument("--playlist-id", default=None, help="Use an existing playlist ID (skips playlist creation; useful if create is forbidden)")
    p.add_argument("--max-per-show", type=int, default=None, help="Override MAX_EPISODES_PER_SHOW")
    p.add_argument("--max-total", type=int, default=None, help="Override MAX_PLAYLIST_EPISODES")
    p.add_argument("--min-remaining-minutes", type=float, default=None, help="Override MIN_REMAINING_MINUTES")
    p.add_argument("--favorite-shows", default=None, help="Comma-separated show URLs/IDs to prioritize at the top")
    p.add_argument("--include-played", action="store_true", help="Include fully played episodes (default: exclude)")
    p.add_argument("--public", action="store_true", help="Make the playlist public (default: private)")
    p.add_argument("--verbose", action="store_true", help="Print filter decisions")
    return p.parse_args()


def getenv_list(name: str, default: Optional[list[str]] = None) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return list(default) if default else []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_date(value: Optional[str]) -> Optional[dt.date]:
    if not value:
        return None
    # Spotify release_date can be YYYY, YYYY-MM, or YYYY-MM-DD depending on precision.
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            d = dt.datetime.strptime(value, fmt).date()
            # Normalize partial dates to first of period for sorting stability.
            if fmt == "%Y-%m":
                return d.replace(day=1)
            if fmt == "%Y":
                return d.replace(month=1, day=1)
            return d
        except ValueError:
            continue
    return None


def chunked(items: list[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def normalize_title(title: str) -> str:
    """Normalize episode title to detect duplicates/re-runs with slightly different formatting."""
    t = title.lower().strip()
    # remove common rerun markers/prefixes
    t = re.sub(r"^(re-?run|replay|encore|rebroadcast)\s*[:\-]\s*", "", t)
    # remove bracketed prefixes like [Replay], (Encore)
    t = re.sub(r"^[\[(].{0,40}?[\])]\s*", "", t)
    # remove episode numbering patterns
    t = re.sub(r"\b(ep(isode)?\.?\s*\d+)\b", " ", t)
    t = re.sub(r"#\d+\b", " ", t)
    # collapse punctuation/whitespace
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def is_rerun_by_keywords(ep: Episode, keywords: list[str]) -> Optional[str]:
    hay = f"{ep.name}\n{ep.description}".lower()
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        # Match keyword as a token-ish phrase to reduce false positives a bit.
        pattern = r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])"
        if re.search(pattern, hay):
            return kw
    # Heuristic: titles starting with "Replay:" / "Rebroadcast:" etc.
    if re.match(r"^\s*(replay|rerun|re-run|encore|rebroadcast)\b", ep.name.lower()):
        return "title-prefix"
    return None


def extract_show_id(show_ref: str) -> str:
    """Accept a show ID, Spotify URI, or URL."""
    s = show_ref.strip()
    m = re.search(r"open\.spotify\.com/show/([A-Za-z0-9]+)", s)
    if m:
        return m.group(1)
    if s.startswith("spotify:show:"):
        return s.split(":")[-1]
    return s


def _is_lambda() -> bool:
    return bool(os.getenv("AWS_LAMBDA_FUNCTION_NAME") or os.getenv("AWS_EXECUTION_ENV"))


def _load_token_cache_json() -> str:
    """
    Load Spotify token cache JSON for non-interactive auth.

    Supported sources (first match wins):
    - SPOTIFY_TOKEN env var (raw JSON string; preferred in Lambda)
    - SPOTIFY_TOKEN_CACHE_JSON env var (raw JSON string; legacy/local-friendly name)
    - SPOTIFY_TOKEN_SECRET_ID env var (AWS Secrets Manager secret name/ARN; secret value is the JSON)
    - SPOTIFY_TOKEN_SSM_PARAM env var (AWS SSM Parameter Store name; parameter value is the JSON)
    """
    # Primary Lambda env var name (as requested) + backward-compatible fallback.
    token_cache_json = os.getenv("SPOTIFY_TOKEN", "").strip() or os.getenv("SPOTIFY_TOKEN_CACHE_JSON", "").strip()
    if token_cache_json:
        return token_cache_json

    secret_id = os.getenv("SPOTIFY_TOKEN_SECRET_ID", "").strip()
    if secret_id:
        try:
            import boto3  # available in AWS Lambda runtime
        except Exception as e:
            raise RuntimeError("SPOTIFY_TOKEN_SECRET_ID is set but boto3 is not available") from e
        client = boto3.client("secretsmanager")
        resp = client.get_secret_value(SecretId=secret_id)
        return (resp.get("SecretString") or "").strip()

    ssm_param = os.getenv("SPOTIFY_TOKEN_SSM_PARAM", "").strip()
    if ssm_param:
        try:
            import boto3  # available in AWS Lambda runtime
        except Exception as e:
            raise RuntimeError("SPOTIFY_TOKEN_SSM_PARAM is set but boto3 is not available") from e
        client = boto3.client("ssm")
        resp = client.get_parameter(Name=ssm_param, WithDecryption=True)
        return ((resp.get("Parameter") or {}).get("Value") or "").strip()

    return ""


def get_spotify_client(*, interactive: Optional[bool] = None) -> spotipy.Spotify:
    """
    Create a Spotify client.

    Auth options:
    - Local interactive (default outside Lambda): browser OAuth, token cached to .cache-spotify-token
    - Non-interactive/Lambda: provide SPOTIFY_TOKEN_CACHE_JSON (or Secrets Manager/SSM via
      SPOTIFY_TOKEN_SECRET_ID / SPOTIFY_TOKEN_SSM_PARAM). The value must be the JSON contents of a
      previously obtained Spotipy token cache (must include refresh_token). The cache is seeded into
      /tmp so Spotipy can refresh access tokens without a browser.
    """
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
    if not client_id or not client_secret:
        raise RuntimeError(
            "Missing SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET. "
            "Set them as environment variables (or in .env for local use)."
        )

    if interactive is None:
        interactive = not _is_lambda()

    # Use /tmp in Lambda (writable). Locally use a dotfile in cwd.
    default_cache_path = "/tmp/.cache-spotify-token" if _is_lambda() else os.path.join(os.getcwd(), ".cache-spotify-token")
    cache_path = os.getenv("SPOTIFY_CACHE_PATH", default_cache_path)
    cache_handler = CacheFileHandler(cache_path=cache_path)

    # Seed cache from env/secret store (for Lambda / CI / non-interactive use).
    token_cache_json = _load_token_cache_json()
    if token_cache_json:
        try:
            token_info = json.loads(token_cache_json)
            if isinstance(token_info, dict):
                cache_handler.save_token_to_cache(token_info)
        except Exception as e:
            raise RuntimeError(f"Spotify token cache JSON is not valid JSON: {e}") from e

    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=" ".join(SCOPES),
        open_browser=bool(interactive),
        cache_handler=cache_handler,
    )

    # In non-interactive environments, fail early with a clear message if we have no usable token.
    if not interactive:
        token = auth.validate_token(cache_handler.get_cached_token())
        if not token:
            raise RuntimeError(
                "No valid Spotify token available for non-interactive/Lambda use. "
                "Run locally once to authenticate, then set SPOTIFY_TOKEN (or SPOTIFY_TOKEN_CACHE_JSON) to the contents "
                "of the generated .cache-spotify-token file, or use SPOTIFY_TOKEN_SECRET_ID / SPOTIFY_TOKEN_SSM_PARAM."
            )

    return spotipy.Spotify(auth_manager=auth, requests_timeout=20, retries=3)


def fetch_library_shows(sp: spotipy.Spotify) -> list[dict]:
    shows: list[dict] = []
    results = sp.current_user_saved_shows(limit=50)
    while True:
        for item in results.get("items", []):
            show = item.get("show")
            if show:
                shows.append(show)
        if results.get("next"):
            results = sp.next(results)
        else:
            break
    return shows


def fetch_show(sp: spotipy.Spotify, show_id: str) -> dict:
    return sp.show(show_id, market="from_token")


def fetch_show_episodes(sp: spotipy.Spotify, show_id: str, limit_total: int = 50) -> list[dict]:
    # Fetch newest episodes (Spotify returns episodes in reverse chronological order by default).
    episodes: list[dict] = []
    results = sp.show_episodes(show_id, limit=min(50, limit_total), market="from_token")
    while True:
        for ep in results.get("items", []):
            if ep:
                episodes.append(ep)
            if len(episodes) >= limit_total:
                return episodes
        if results.get("next") and len(episodes) < limit_total:
            results = sp.next(results)
        else:
            break
    return episodes


def to_episode(ep: dict, show: dict) -> Episode:
    resume = ep.get("resume_point") or {}
    # Spotify may include 'is_paywalled' on some episode objects; treat missing as False.
    is_paywalled = bool(ep.get("is_paywalled")) or False
    # Some responses use restrictions; also look for 'payment'/'paywall' hints defensively.
    restrictions = ep.get("restrictions") or {}
    reason = (restrictions.get("reason") or "").lower()
    if "pay" in reason or "subscr" in reason or "premium" in reason:
        is_paywalled = True

    return Episode(
        uri=ep.get("uri") or "",
        id=ep.get("id") or "",
        name=ep.get("name") or "(untitled episode)",
        show_name=show.get("name") or "(unknown show)",
        show_id=show.get("id") or "",
        release_date=parse_date(ep.get("release_date")),
        duration_ms=int(ep.get("duration_ms") or 0),
        resume_position_ms=int(resume.get("resume_position_ms") or 0),
        fully_played=bool(resume.get("fully_played")),
        is_playable=ep.get("is_playable") if "is_playable" in ep else None,
        is_paywalled=is_paywalled,
        description=ep.get("description") or "",
    )


def filter_episodes(
    episodes: list[Episode],
    *,
    min_remaining_minutes: float,
    include_played: bool,
    rerun_keywords: list[str],
    verbose: bool = False,
    log: Optional[list[str]] = None,
) -> list[Episode]:
    kept: list[Episode] = []
    seen_titles: set[str] = set()

    # Sort newest first before dedupe so we keep the newest instance of a repeated title.
    episodes_sorted = sorted(
        episodes,
        key=lambda e: (e.release_date or dt.date.min, e.name),
        reverse=True,
    )

    def _log(msg: str) -> None:
        if verbose:
            print(msg)
        if log is not None:
            log.append(msg)

    for ep in episodes_sorted:
        reasons: list[str] = []

        if not ep.uri:
            reasons.append("missing-uri")

        if ep.is_paywalled:
            reasons.append("paywalled/premium")

        # is_playable can be false for region/availability/premium restrictions.
        if ep.is_playable is False:
            reasons.append("not-playable")

        if (not include_played) and ep.fully_played:
            reasons.append("fully-played")

        # Filter "almost finished" episodes (e.g., 2 min of closing notes left).
        # Only apply if there is a meaningful duration and the user has started it.
        if ep.duration_ms > 0 and ep.resume_position_ms > 0 and not ep.fully_played:
            if ep.remaining_minutes < min_remaining_minutes:
                reasons.append(f"only-{ep.remaining_minutes:.1f}m-left")

        # Rerun keyword heuristic
        rerun_kw = is_rerun_by_keywords(ep, rerun_keywords)
        if rerun_kw:
            reasons.append(f"rerun-keyword:{rerun_kw}")

        # Duplicate normalized title (common for reruns with same title)
        norm = normalize_title(ep.name)
        if norm:
            if norm in seen_titles:
                reasons.append("duplicate-title")

        if reasons:
            _log(f"SKIP  [{ep.show_name}] {ep.name}  ({'; '.join(reasons)})")
            # record title to suppress later dupes of the same content
            if norm and "duplicate-title" not in reasons:
                seen_titles.add(norm)
            continue

        if norm:
            seen_titles.add(norm)
        _log(f"KEEP  [{ep.show_name}] {ep.name}  ({ep.remaining_minutes:.1f}m left)")
        kept.append(ep)

    return kept


def get_or_create_playlist(sp: spotipy.Spotify, name: str, description: str, public: bool) -> str:
    me = sp.current_user()
    user_id = me["id"]

    # Find existing playlist owned by user with exact name.
    results = sp.current_user_playlists(limit=50)
    while True:
        for pl in results.get("items", []):
            if pl.get("name") == name and (pl.get("owner") or {}).get("id") == user_id:
                return pl["id"]
        if results.get("next"):
            results = sp.next(results)
        else:
            break

    payload = {
        "name": name,
        "public": public,
        "description": description[:300],
    }

    # Prefer /me/playlists (works for current user); fall back to /users/{id}/playlists.
    errors = []
    for endpoint in ("me/playlists", f"users/{user_id}/playlists"):
        try:
            created = sp._post(endpoint, payload=payload)
            if isinstance(created, dict) and created.get("id"):
                return created["id"]
            errors.append(f"{endpoint}: unexpected response {created!r}")
        except Exception as e:
            errors.append(f"{endpoint}: {e}")

    raise RuntimeError(
        f"Spotify denied playlist creation for user '{user_id}'. "
        f"Create a playlist named '{name}' manually in Spotify and rerun (the script will reuse it), "
        "or fix app access in Spotify Developer Dashboard (if app is in Development Mode, add this account under User Management; "
        "also ensure you are using the same app's client ID/secret). "
        f"Attempts: {' | '.join(errors)}"
    )


def replace_playlist_items(sp: spotipy.Spotify, playlist_id: str, uris: list[str]) -> None:
    # Replace in chunks. Spotify allows up to 100 URIs per request.
    # playlist_replace_items requires a list (can be empty) and replaces existing items.
    first_chunk = list(uris[:100])
    sp.playlist_replace_items(playlist_id, first_chunk)
    for chunk in chunked(list(uris[100:]), 100):
        sp.playlist_add_items(playlist_id, chunk)


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return default


def run_filterpod(config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """
    Core entrypoint used by both CLI and Lambda.

    Config keys (all optional; env vars are used as defaults):
      dry_run, playlist_name, playlist_description, min_remaining_minutes,
      max_per_show, max_total, include_played, public, verbose, shows (list or CSV string),
      rerun_keywords (list or CSV string)
    """
    cfg = config or {}

    def cfg_get(key: str, env_name: str, default: Any) -> Any:
        if key in cfg and cfg[key] is not None:
            return cfg[key]
        return os.getenv(env_name, default)

    playlist_name = str(cfg.get("playlist_name") or os.getenv("PLAYLIST_NAME", "Podcast Queue"))
    playlist_description = str(cfg.get("playlist_description") or os.getenv("PLAYLIST_DESCRIPTION", "Auto-curated podcast episodes (filtered)"))
    playlist_id_cfg = str(cfg.get("playlist_id") or os.getenv("PLAYLIST_ID", "")).strip()

    min_remaining = float(cfg.get("min_remaining_minutes") if cfg.get("min_remaining_minutes") is not None else os.getenv("MIN_REMAINING_MINUTES", "10"))
    max_per_show = int(cfg.get("max_per_show") if cfg.get("max_per_show") is not None else os.getenv("MAX_EPISODES_PER_SHOW", "5"))
    max_total = int(cfg.get("max_total") if cfg.get("max_total") is not None else os.getenv("MAX_PLAYLIST_EPISODES", "100"))
    dry_run = _coerce_bool(cfg.get("dry_run"), _env_bool("DRY_RUN", False))
    include_played = _coerce_bool(cfg.get("include_played"), _env_bool("INCLUDE_PLAYED", False))
    public = _coerce_bool(cfg.get("public"), _env_bool("PUBLIC_PLAYLIST", False))
    verbose = _coerce_bool(cfg.get("verbose"), _env_bool("VERBOSE", False))

    # Shows/rerun keywords/favorites can be list or CSV string
    shows_cfg = cfg.get("shows")
    if isinstance(shows_cfg, list):
        configured_shows = [extract_show_id(str(s)) for s in shows_cfg if str(s).strip()]
    elif isinstance(shows_cfg, str):
        configured_shows = [extract_show_id(s) for s in shows_cfg.split(",") if s.strip()]
    else:
        configured_shows = [extract_show_id(s) for s in getenv_list("SHOWS")]

    fav_cfg = cfg.get("favorite_shows")
    if isinstance(fav_cfg, list):
        favorite_show_ids = [extract_show_id(str(s)) for s in fav_cfg if str(s).strip()]
    elif isinstance(fav_cfg, str):
        favorite_show_ids = [extract_show_id(s) for s in fav_cfg.split(",") if s.strip()]
    else:
        favorite_show_ids = [extract_show_id(s) for s in getenv_list("FAVORITE_SHOWS")]

    rk_cfg = cfg.get("rerun_keywords")
    if isinstance(rk_cfg, list):
        rerun_keywords = [str(s).strip() for s in rk_cfg if str(s).strip()]
    elif isinstance(rk_cfg, str):
        rerun_keywords = [s.strip() for s in rk_cfg.split(",") if s.strip()]
    else:
        rerun_keywords = getenv_list("RERUN_KEYWORDS", DEFAULT_RERUN_KEYWORDS)

    # In Lambda, default to non-interactive auth. Locally allow browser auth.
    interactive = _coerce_bool(cfg.get("interactive"), not _is_lambda())
    sp = get_spotify_client(interactive=interactive)

    # Resolve shows
    shows: list[dict] = []
    show_errors: list[str] = []
    if configured_shows:
        for sid in configured_shows:
            try:
                shows.append(fetch_show(sp, sid))
            except Exception as e:
                show_errors.append(f"show {sid}: {e}")
    else:
        shows = fetch_library_shows(sp)

    if not shows:
        return {
            "ok": False,
            "error": "No shows found. Add shows to your Spotify library or set SHOWS.",
            "show_errors": show_errors,
        }

    selected: list[Episode] = []
    seen_episode_ids: set[str] = set()
    fetched_count = 0
    decision_log: list[str] = []

    for show in shows:
        show_id = show.get("id")
        if not show_id:
            continue
        try:
            raw_episodes = fetch_show_episodes(sp, show_id, limit_total=max(20, max_per_show * 5))
        except Exception as e:
            show_errors.append(f"episodes for {show.get('name', show_id)}: {e}")
            continue

        eps = [to_episode(ep, show) for ep in raw_episodes]
        fetched_count += len(eps)
        filtered = filter_episodes(
            eps,
            min_remaining_minutes=min_remaining,
            include_played=include_played,
            rerun_keywords=rerun_keywords,
            verbose=verbose,
            log=decision_log if verbose else None,
        )

        # Keep top N per show (already newest-first from filter)
        count_for_show = 0
        for ep in filtered:
            if ep.id and ep.id in seen_episode_ids:
                continue
            if ep.id:
                seen_episode_ids.add(ep.id)
            selected.append(ep)
            count_for_show += 1
            if count_for_show >= max_per_show:
                break

    # Sort: favorite shows first (in configured order), then newest first within each group.
    fav_rank = {sid: i for i, sid in enumerate(favorite_show_ids)}
    fav = [e for e in selected if e.show_id in fav_rank]
    rest = [e for e in selected if e.show_id not in fav_rank]
    fav.sort(
        key=lambda e: (
            fav_rank.get(e.show_id, 10**9),
            -((e.release_date or dt.date.min).toordinal()),
            e.show_name.lower(),
            e.name.lower(),
        )
    )
    rest.sort(key=lambda e: (e.release_date or dt.date.min, e.show_name.lower(), e.name.lower()), reverse=True)
    selected = (fav + rest)[:max_total]
    uris = [ep.uri for ep in selected if ep.uri]

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "playlist_name": playlist_name,
        "shows_count": len(shows),
        "fetched_count": fetched_count,
        "selected_count": len(selected),
        "favorite_show_ids": favorite_show_ids,
        "favorite_selected_count": sum(1 for ep in selected if ep.show_id in fav_rank),
        "selected": [ep.to_dict() for ep in selected],
        "show_errors": show_errors,
    }
    if verbose:
        result["decision_log"] = decision_log

    if dry_run or not uris:
        if not uris:
            result["message"] = "No episodes left after filtering."
        # Still resolve playlist URL if a fixed playlist was configured.
        if playlist_id_cfg:
            result["playlist_id"] = playlist_id_cfg
            result["playlist_url"] = f"https://open.spotify.com/playlist/{playlist_id_cfg}"
        return result

    if playlist_id_cfg:
        playlist_id = playlist_id_cfg
    else:
        playlist_id = get_or_create_playlist(sp, playlist_name, playlist_description, public=public)
    replace_playlist_items(sp, playlist_id, uris)

    result["playlist_id"] = playlist_id
    result["playlist_url"] = f"https://open.spotify.com/playlist/{playlist_id}"
    result["updated_count"] = len(uris)
    return result


def main() -> int:
    args = parse_args()
    # Load local .env for CLI usage; Lambda will use real environment variables.
    if args.config:
        load_dotenv(args.config)

    cfg: dict[str, Any] = {
        "dry_run": args.dry_run,
        "include_played": args.include_played,
        "public": args.public,
        "verbose": args.verbose,
        "interactive": True,  # local CLI default
    }
    if args.playlist_name is not None:
        cfg["playlist_name"] = args.playlist_name
    if args.playlist_id is not None:
        cfg["playlist_id"] = args.playlist_id
    if args.favorite_shows is not None:
        cfg["favorite_shows"] = args.favorite_shows
    if args.max_per_show is not None:
        cfg["max_per_show"] = args.max_per_show
    if args.max_total is not None:
        cfg["max_total"] = args.max_total
    if args.min_remaining_minutes is not None:
        cfg["min_remaining_minutes"] = args.min_remaining_minutes

    try:
        result = run_filterpod(cfg)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    if not result.get("ok"):
        print(result.get("error", "Unknown error"), file=sys.stderr)
        for err in result.get("show_errors", []):
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"Found {result['shows_count']} show(s). Fetched {result['fetched_count']} episode(s).")
    for i, ep in enumerate(result.get("selected", []), 1):
        date = ep.get("release_date") or "unknown-date"
        rem = f"{ep.get('remaining_minutes', 0):.0f}m left" if (ep.get("resume_position_ms") or 0) > 0 and not ep.get("fully_played") else "unplayed"
        flag = " [MAYBE-PAYWALLED]" if ep.get("is_paywalled") else ""
        print(f"{i:2d}. {date}  {ep['show_name']} — {ep['name']} ({rem}){flag}")

    if result.get("dry_run"):
        print("\nDry run: no playlist changes made.")
        return 0

    if result.get("playlist_url"):
        print(f"\nUpdated playlist '{result['playlist_name']}' with {result.get('updated_count', 0)} episode(s).")
        print(result["playlist_url"])
    else:
        print("\nNo playlist updated.")
        if result.get("message"):
            print(result["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
