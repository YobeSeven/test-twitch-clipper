# components/downloads/collect.py
# -*- coding: utf-8 -*-

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, Generator, Iterable, List, Optional

from .twitch_client import TwitchClient


# --------------------------- Helpers temps ---------------------------

def _to_rfc3339(d: dt.datetime) -> str:
    """Convertit un datetime en RFC3339 (UTC 'Z'). Accepte naïf → considère UTC."""
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------- Résolutions (jeux / streamers) ---------------------------

def resolve_game_ids_from_names(tw: TwitchClient, names_csv: str) -> List[str]:
    """
    Résout des noms de jeux en game_ids (meilleur match par nom exact, sinon 1er résultat).
    Retourne une liste unique, ordre d'apparition.
    """
    seen = set()
    ids: List[str] = []
    for raw in (names_csv or "").split(","):
        name = raw.strip()
        if not name:
            continue
        data = tw.search_categories(name)
        target = name.lower()
        gid: Optional[str] = None
        for c in data:
            if (c.get("name") or "").strip().lower() == target:
                gid = c.get("id")
                break
        if not gid and data:
            gid = data[0].get("id")
        if gid and gid not in seen:
            seen.add(gid)
            ids.append(gid)
    return ids


def iter_top_games_ids(tw: TwitchClient, limit_games: int) -> List[str]:
    """
    Retourne les game_ids des catégories populaires (jusqu'à limit_games).
    """
    res: List[str] = []
    after: Optional[str] = None
    while len(res) < limit_games:
        payload = tw.get_games_top(first=100, after=after)
        data = payload.get("data", [])
        if not data:
            break
        for g in data:
            gid = g.get("id")
            if gid:
                res.append(gid)
                if len(res) >= limit_games:
                    break
        after = payload.get("pagination", {}).get("cursor")
        if not after:
            break
    return res


def resolve_streamers_only_to_ids(tw: TwitchClient, names_or_ids: List[str]) -> List[str]:
    """
    Convertit une liste de 'logins OU IDs' en IDs (uniques).
    - Garde intacts les éléments déjà IDs (suite de chiffres).
    - Résout les logins restants via /users.
    """
    raw = [s.strip() for s in (names_or_ids or []) if s and s.strip()]
    ids = [s for s in raw if s.isdigit()]
    logins = [s.lower() for s in raw if not s.isdigit()]
    if logins:
        login2id = tw.get_users_by_logins(logins)
        ids.extend([uid for lg, uid in login2id.items() if uid])
    # uniques en conservant l'ordre d'apparition des IDs finaux
    seen: set = set()
    ordered: List[str] = []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            ordered.append(i)
    return ordered


# --------------------------- Itérateurs de collecte (clips) ---------------------------

def iter_clips_for_games(
    tw: TwitchClient,
    game_ids: Iterable[str],
    start: dt.datetime,
    end: dt.datetime,
    pool_cap: int = 1000,
) -> Generator[Dict[str, Any], None, None]:
    """
    Itérateur de clips par liste de game_ids sur [start, end].
    Paginer jusqu'à pool_cap éléments max (global).
    """
    started_at_s = _to_rfc3339(start)
    ended_at_s = _to_rfc3339(end)
    fetched = 0
    for gid in game_ids:
        after: Optional[str] = None
        while True:
            payload = tw.get_clips(
                game_id=gid,
                started_at=started_at_s,
                ended_at=ended_at_s,
                first=100,
                after=after,
            )
            data = payload.get("data", [])
            if not data:
                break
            for clip in data:
                yield clip
                fetched += 1
                if fetched >= pool_cap:
                    return
            after = payload.get("pagination", {}).get("cursor")
            if not after:
                break


def iter_clips_for_broadcaster(
    tw: TwitchClient,
    broadcaster_id: str,
    start: dt.datetime,
    end: dt.datetime,
    pool_cap: int = 1000,
) -> Generator[Dict[str, Any], None, None]:
    """
    Itérateur de clips pour un diffuseur unique sur [start, end].
    Paginer jusqu'à pool_cap éléments max (par diffuseur).
    """
    started_at_s = _to_rfc3339(start)
    ended_at_s = _to_rfc3339(end)
    after: Optional[str] = None
    fetched = 0
    while True:
        payload = tw.get_clips(
            broadcaster_id=broadcaster_id,
            started_at=started_at_s,
            ended_at=ended_at_s,
            first=100,
            after=after,
        )
        data = payload.get("data", [])
        if not data:
            break
        for clip in data:
            yield clip
            fetched += 1
            if fetched >= pool_cap:
                return
        after = payload.get("pagination", {}).get("cursor")
        if not after:
            break
