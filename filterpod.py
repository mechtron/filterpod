#!/usr/bin/env python3
"""
filterpod - Build a Spotify playlist of podcast episodes you actually want to listen to.

Filters out:
- premium/member-only or otherwise unplayable episodes (when detectable)
- episodes you've mostly finished (small remaining time)
- likely re-runs/replays (keyword heuristics + duplicate-title detection)

Usage:
  python filterpod.py --dry-run
  python filterpod.py
  python filterpod.py --config .env
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from dataclasses import dataclass
from typing import Iterable, Optional

import spotipy
from dotenv import load_dotenv
from spotipy.oauth2 import SpotifyOAuth


SCOPES = [
    "user-library-read",
    "user-read-playback-position",
    "playlist-read-private",
    "playlist-modify-private",
    "playlist-modify-public",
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


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Create/update a filtered Spotify podcast playlist.")
    p.add_argument("--config", default=".env", help="Path to .env config file (default: .env)")
    p.add_argument("--dry-run", action="store_true", help="Show what would be added without modifying playlists")
    p.add_argument("--playlist-name", default=None, help="Override PLAYLIST_NAME")
    p.add_argument("--max-per-show", type=int, default=None, help="Override MAX_EPISODES_PER_SHOW")
    p.add_argument("--max-total", type=int, default=None, help="Override MAX_PLAYLIST_EPISODES")
    p.add_argument("--min-remaining-minutes", type=float, default=None, help="Override MIN_REMAINING_MINUTES")
    p.add_argument("--include-played", action="store_true", help="Include fully played episodes (default: exclude)")
    p.add_argument("--public", action="store_true", help="Make the playlist public (default: private)")
    p.add_argument("--verbose", action="store_true", help="Print filter decisions")
    return p.parse_args()


def getenv_list(name: str) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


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


def get_spotify_client() -> spotipy.Spotify:
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
    if not client_id or not client_secret:
        print("Missing SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET. Copy .env.example to .env and fill it in.", file=sys.stderr)
        sys.exit(2)

    cache_path = os.path.join(os.getcwd(), ".cache-spotify-token")
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=" ".join(SCOPES),
        open_browser=True,
        cache_path=cache_path,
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
) -> list[Episode]:
    kept: list[Episode] = []
    seen_titles: set[str] = set()

    # Sort newest first before dedupe so we keep the newest instance of a repeated title.
    episodes_sorted = sorted(
        episodes,
        key=lambda e: (e.release_date or dt.date.min, e.name),
        reverse=True,
    )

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
            else:
                # Only mark as seen if we might keep it; but easier to mark now to
                # suppress later duplicates regardless. We'll mark after decision.
                pass

        if reasons:
            if verbose:
                print(f"SKIP  [{ep.show_name}] {ep.name}  ({'; '.join(reasons)})")
            # Still record title to avoid keeping a later duplicate if this was filtered for other reasons?
            # Better only record when it's a true "seen" content title we accepted or it's clearly the same episode.
            if norm and "duplicate-title" not in reasons:
                # record the title so later dupes are caught
                seen_titles.add(norm)
            continue

        if norm:
            seen_titles.add(norm)
        if verbose:
            print(f"KEEP  [{ep.show_name}] {ep.name}  ({ep.remaining_minutes:.1f}m left)")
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

    created = sp.user_playlist_create(
        user=user_id,
        name=name,
        public=public,
        description=description[:300],
    )
    return created["id"]


def replace_playlist_items(sp: spotipy.Spotify, playlist_id: str, uris: list[str]) -> None:
    # Replace in chunks. Spotify allows up to 100 URIs per request.
    first_chunk = list(uris[:100])
    sp.playlist_replace_items(playlist_id, first_chunk)
    for chunk in chunked(list(uris[100:]), 100):
        sp.playlist_add_items(playlist_id, chunk)


def main() -> int:
    args = parse_args()
    load_dotenv(args.config)

    playlist_name = args.playlist_name or os.getenv("PLAYLIST_NAME", "Podcast Queue")
    playlist_description = os.getenv("PLAYLIST_DESCRIPTION", "Auto-curated podcast episodes (filtered)")
    min_remaining = (
        args.min_remaining_minutes
        if args.min_remaining_minutes is not None
        else float(os.getenv("MIN_REMAINING_MINUTES", "3"))
    )
    max_per_show = args.max_per_show if args.max_per_show is not None else int(os.getenv("MAX_EPISODES_PER_SHOW", "5"))
    max_total = args.max_total if args.max_total is not None else int(os.getenv("MAX_PLAYLIST_EPISODES", "100"))
    rerun_keywords = getenv_list("RERUN_KEYWORDS") or [
        "rerun", "re-run", "replay", "encore", "rebroadcast", "classic episode", "from the archive", "best of"
    ]
    configured_shows = [extract_show_id(s) for s in getenv_list("SHOWS")]

    sp = get_spotify_client()

    # Resolve shows
    shows: list[dict] = []
    if configured_shows:
        for sid in configured_shows:
            try:
                shows.append(fetch_show(sp, sid))
            except Exception as e:
                print(f"Warning: could not fetch show {sid}: {e}", file=sys.stderr)
    else:
        shows = fetch_library_shows(sp)

    if not shows:
        print("No shows found. Add shows to your Spotify library or set SHOWS in .env.")
        return 1

    print(f"Found {len(shows)} show(s). Fetching and filtering episodes...")

    selected: list[Episode] = []
    seen_episode_ids: set[str] = set()
    stats = {"fetched": 0, "kept": 0}

    for show in shows:
        show_id = show.get("id")
        if not show_id:
            continue
        try:
            raw_episodes = fetch_show_episodes(sp, show_id, limit_total=max(20, max_per_show * 5))
        except Exception as e:
            print(f"Warning: could not fetch episodes for {show.get('name', show_id)}: {e}", file=sys.stderr)
            continue

        eps = [to_episode(ep, show) for ep in raw_episodes]
        stats["fetched"] += len(eps)
        filtered = filter_episodes(
            eps,
            min_remaining_minutes=min_remaining,
            include_played=args.include_played,
            rerun_keywords=rerun_keywords,
            verbose=args.verbose,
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

    # Global sort: newest first across all shows
    selected.sort(key=lambda e: (e.release_date or dt.date.min, e.show_name.lower(), e.name.lower()), reverse=True)
    selected = selected[:max_total]
    stats["kept"] = len(selected)

    if not selected:
        print("No episodes left after filtering. Try loosening filters (e.g. --min-remaining-minutes 1).")
        return 1

    print(f"\nSelected {stats['kept']} episode(s) (from {stats['fetched']} fetched):")
    for i, ep in enumerate(selected, 1):
        date = ep.release_date.isoformat() if ep.release_date else "unknown-date"
        rem = f"{ep.remaining_minutes:.0f}m left" if ep.resume_position_ms > 0 and not ep.fully_played else "unplayed"
        flag = " [MAYBE-PAYWALLED]" if ep.is_paywalled else ""
        print(f"{i:2d}. {date}  {ep.show_name} — {ep.name} ({rem}){flag}")

    uris = [ep.uri for ep in selected if ep.uri]

    if args.dry_run:
        print("\nDry run: no playlist changes made.")
        return 0

    playlist_id = get_or_create_playlist(sp, playlist_name, playlist_description, public=args.public)
    replace_playlist_items(sp, playlist_id, uris)

    playlist_url = f"https://open.spotify.com/playlist/{playlist_id}"
    print(f"\nUpdated playlist '{playlist_name}' with {len(uris)} episode(s).")
    print(playlist_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
