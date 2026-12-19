"""
AWS Lambda entrypoint for filterpod.

Deploy this file alongside filterpod.py and dependencies (e.g. via a zip or container image).

Expected environment variables (recommended via Lambda env / Secrets Manager injection):
- SPOTIFY_CLIENT_ID
- SPOTIFY_CLIENT_SECRET
- SPOTIFY_REDIRECT_URI (can be any valid URI registered in the Spotify app; not used for browser flow in Lambda)
- SPOTIFY_TOKEN_CACHE_JSON (JSON contents of a Spotipy token cache that includes refresh_token)

Optional:
- SHOWS, PLAYLIST_NAME, PLAYLIST_DESCRIPTION
- MIN_REMAINING_MINUTES, MAX_EPISODES_PER_SHOW, MAX_PLAYLIST_EPISODES
- RERUN_KEYWORDS
- DRY_RUN, INCLUDE_PLAYED, PUBLIC_PLAYLIST, VERBOSE

Event payload (optional) can override env vars, e.g.:
{
  "dry_run": true,
  "max_per_show": 3,
  "max_total": 50,
  "shows": ["https://open.spotify.com/show/..."]
}
"""

from __future__ import annotations

import json
import logging
from typing import Any

from filterpod import run_filterpod

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _json_safe(obj: Any) -> Any:
    # run_filterpod already returns JSON-safe types, but keep this defensive.
    try:
        json.dumps(obj)
        return obj
    except Exception:
        return str(obj)


def _extract_config(event: dict[str, Any]) -> dict[str, Any]:
    """Use event as config overrides, but ignore common EventBridge/Scheduled event metadata."""
    if not isinstance(event, dict):
        return {}
    # EventBridge scheduled events include these top-level keys.
    eb_meta = {"version", "id", "detail-type", "source", "account", "time", "region", "resources", "detail"}
    if event.get("source") == "aws.events" or "detail-type" in event:
        # Allow explicit overrides nested under "config" for scheduled events.
        cfg = event.get("config")
        return cfg if isinstance(cfg, dict) else {}
    # Otherwise treat event as direct config, but strip obvious metadata if mixed in.
    return {k: v for k, v in event.items() if k not in eb_meta}


def handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    event = event or {}
    logger.info("filterpod lambda invoked (keys=%s)", list(event.keys()) if isinstance(event, dict) else type(event).__name__)

    config = _extract_config(event if isinstance(event, dict) else {})
    result = run_filterpod(config)
    status = 200 if result.get("ok") else 500

    # Keep the response compact for Lambda logs/console; full selection is included.
    response = {
        "statusCode": status,
        "body": _json_safe(result),
    }
    logger.info(
        "filterpod result ok=%s shows=%s fetched=%s selected=%s dry_run=%s playlist=%s",
        result.get("ok"),
        result.get("shows_count"),
        result.get("fetched_count"),
        result.get("selected_count"),
        result.get("dry_run"),
        result.get("playlist_url") or result.get("playlist_name"),
    )
    return response
