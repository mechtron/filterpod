#!/usr/bin/env python3
"""Test Spotify API auth and playlist permissions for filterpod.

Use this to debug local auth issues (for example 403 when creating playlists).
It reads the same .env settings as filterpod.py and uses the same OAuth scopes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import spotipy
from dotenv import load_dotenv
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth

from filterpod import SCOPES


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Test Spotify API auth/playlist permissions for filterpod.")
    p.add_argument("--config", default=".env", help="Path to .env file (default: .env)")
    p.add_argument("--cache-path", default=".cache-spotify-token", help="Path to Spotipy token cache file")
    p.add_argument("--name", default="filterpod-api-test", help="Name for test playlist to create")
    p.add_argument("--skip-create", action="store_true", help="Only test auth/read access; do not create a playlist")
    p.add_argument("--public", action="store_true", help="Create the test playlist as public (default: private)")
    p.add_argument("--interactive", action="store_true", help="Allow browser login if token is missing/invalid")
    p.add_argument("--show-token-keys", action="store_true", help="Print cached token keys/metadata (never prints token values)")
    return p.parse_args()


def mask(value: str | None, keep: int = 4) -> str:
    if not value:
        return "(missing)"
    if len(value) <= keep:
        return "*" * len(value)
    return value[:keep] + "..." + f"({len(value)} chars)"


def load_cache_metadata(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {"exists": False, "path": path}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {"exists": True, "path": path, "error": f"could not parse JSON: {e}"}

    if not isinstance(data, dict):
        return {"exists": True, "path": path, "error": f"unexpected cache format: {type(data).__name__}"}

    scope = data.get("scope")
    scopes = scope.split() if isinstance(scope, str) else []
    return {
        "exists": True,
        "path": path,
        "keys": sorted(data.keys()),
        "has_refresh_token": bool(data.get("refresh_token")),
        "has_access_token": bool(data.get("access_token")),
        "expires_at": data.get("expires_at"),
        "token_type": data.get("token_type"),
        "scope": scope,
        "scopes": scopes,
    }


def print_hint_for_403() -> None:
    print("\nHints for 403 Forbidden on playlist creation:")
    print("- In Spotify Developer Dashboard, ensure the app allows this Spotify account.")
    print("  If the app is in Development Mode, the authorizing user must be the owner or added under User Management.")
    print("- Ensure the cached token was created with playlist scopes. If in doubt, delete .cache-spotify-token and re-auth.")
    print("- Ensure SPOTIFY_CLIENT_ID/SECRET belong to the same Dashboard app you configured.")
    print("- Ensure SPOTIFY_REDIRECT_URI matches the Dashboard app exactly (default: http://127.0.0.1:8888/callback).")
    print("- Ensure you logged into the intended Spotify account during OAuth.")


def main() -> int:
    args = parse_args()
    load_dotenv(args.config)

    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")

    print("== filterpod Spotify API test ==")
    print(f"config:       {args.config}")
    print(f"cache_path:   {args.cache_path}")
    print(f"client_id:    {mask(client_id)}")
    print(f"client_secret:{' (set)' if client_secret else ' (missing)'}")
    print(f"redirect_uri: {redirect_uri}")
    print(f"scopes:       {' '.join(SCOPES)}")

    if not client_id or not client_secret:
        print("\nERROR: Missing SPOTIFY_CLIENT_ID or SPOTIFY_CLIENT_SECRET.")
        print("Set them in .env or your environment.")
        return 2

    cache_meta = load_cache_metadata(args.cache_path)
    print("\n== Token cache ==")
    print(f"exists:           {cache_meta.get('exists')}")
    if cache_meta.get("error"):
        print(f"error:            {cache_meta['error']}")
    if cache_meta.get("exists") and not cache_meta.get("error"):
        print(f"has_access_token: {cache_meta.get('has_access_token')}")
        print(f"has_refresh_token:{cache_meta.get('has_refresh_token')}")
        print(f"expires_at:       {cache_meta.get('expires_at')}")
        print(f"scope:            {cache_meta.get('scope')}")
        missing = [s for s in SCOPES if s not in set(cache_meta.get("scopes", []))]
        if missing:
            print(f"missing_scopes:   {', '.join(missing)}")
        else:
            print("missing_scopes:   (none)")
        if args.show_token_keys:
            print(f"keys:             {cache_meta.get('keys')}")

    if not cache_meta.get("exists") and not args.interactive:
        print("\nERROR: No token cache found. Run:")
        print("  python filterpod.py --dry-run")
        print("or rerun this script with --interactive")
        return 2

    cache_handler = CacheFileHandler(cache_path=args.cache_path)
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=" ".join(SCOPES),
        cache_handler=cache_handler,
        open_browser=args.interactive,
    )

    # Validate/refresh if possible before making API calls.
    cached = cache_handler.get_cached_token()
    token_info = auth.validate_token(cached)
    if not token_info:
        print("\nERROR: No valid Spotify token available.")
        if cache_meta.get("exists") and not cache_meta.get("has_refresh_token"):
            print("The cache exists but has no refresh_token; re-authenticate.")
        print("Try: python filterpod.py --dry-run   (or rerun this script with --interactive)")
        return 2

    sp = spotipy.Spotify(auth_manager=auth, requests_timeout=20, retries=2)

    try:
        print("\n== API checks ==")
        me = sp.current_user()
        user_id = me.get("id")
        display_name = me.get("display_name")
        print(f"current_user.id:           {user_id}")
        print(f"current_user.display_name: {display_name}")
        print(f"current_user.product:      {me.get('product')}")

        # Simple read check using the same auth/session.
        playlists = sp.current_user_playlists(limit=1)
        total = playlists.get("total") if isinstance(playlists, dict) else None
        print(f"current_user_playlists:    ok (total={total})")

        if args.skip_create:
            print("\nSKIP: playlist creation (--skip-create)")
            print("Auth/read checks passed.")
            return 0

        print(f"\nCreating test playlist: {args.name!r} (public={args.public}) ...")
        payload = {
            "name": args.name,
            "public": args.public,
            "description": "filterpod API permission test (safe to delete)",
        }
        created = None
        errors = []
        for endpoint in ("me/playlists", f"users/{user_id}/playlists"):
            try:
                created = sp._post(endpoint, payload=payload)
                print(f"create_endpoint:           {endpoint}")
                break
            except Exception as e:
                errors.append(f"{endpoint}: {e}")
        if created is None:
            raise RuntimeError("; ".join(errors))

        playlist_id = created.get("id") if isinstance(created, dict) else None
        playlist_url = ((created.get("external_urls") or {}).get("spotify")) if isinstance(created, dict) else None
        print("Playlist create:           OK")
        print(f"playlist.id:               {playlist_id}")
        print(f"playlist.url:              {playlist_url}")
        print("\nSuccess. You can delete the test playlist in Spotify if you don't want it.")
        return 0

    except SpotifyException as e:
        print("\nSPOTIFY API ERROR")
        print(f"http_status: {e.http_status}")
        print(f"code:        {e.code}")
        print(f"msg:         {e.msg}")
        print(f"reason:      {getattr(e, 'reason', None)}")
        # spotipy exposes the URL on the exception in some versions
        url = getattr(e, "url", None)
        if url:
            print(f"url:         {url}")
        if e.http_status == 403:
            print_hint_for_403()
        return 1
    except Exception as e:
        print(f"\nERROR: {e}")
        msg = str(e)
        if "403" in msg or "Forbidden" in msg:
            print_hint_for_403()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
