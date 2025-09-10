# components/downloads/filters.py
# -*- coding: utf-8 -*-

from __future__ import annotations

import datetime as dt
import difflib
import re
from typing import Any, Dict, List, Optional, Tuple


__all__ = [
    "clip_age_hours",
    "passes_basic_filters",
    "passes_title_advanced",
    "language_ok",
    "compute_scores",
    "dedupe_clips",
    "greedy_fill",
    "compile_regex_or_none",
]


# --------------------------- Helpers ---------------------------

def _parse_datetime_iso(s: str, default: dt.datetime) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except Exception:
        return default


def clip_age_hours(clip: Dict[str, Any], *, now: Optional[dt.datetime] = None) -> float:
    """
    Âge du clip en heures (clampé à >= 0.25h pour éviter les VPH délirants sur des clips très récents).
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    created = _parse_datetime_iso(clip.get("created_at") or "", now)
    return max((now - created).total_seconds() / 3600.0, 0.25)


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, (a or "").lower(), (b or "").lower()).ratio()


def compile_regex_or_none(pattern: str) -> Optional[re.Pattern]:
    pat = (pattern or "").strip()
    if not pat:
        return None
    try:
        return re.compile(pat, re.IGNORECASE)
    except Exception:
        return None


# --------------------------- Filtres ---------------------------

def passes_basic_filters(
    clip: Dict[str, Any],
    *,
    min_views: int,
    min_duration: float,
    max_duration: float,
    banned_words: Optional[List[str]] = None,
) -> bool:
    """
    Filtre de base : vues mini, durée min/max, mots bannis dans le titre (simple substring).
    """
    if int(clip.get("view_count", 0)) < min_views:
        return False

    dur = float(clip.get("duration", 0.0))
    if dur < min_duration or dur > max_duration:
        return False

    if banned_words:
        title = (clip.get("title") or "").lower()
        for w in banned_words:
            if w and w.lower() in title:
                return False

    return True


def passes_title_advanced(
    clip: Dict[str, Any],
    *,
    require_any: List[str],
    require_all: List[str],
    banned_regex: Optional[re.Pattern],
    require_regex: Optional[re.Pattern],
) -> bool:
    """
    Filtres avancés sur le titre :
      - require_any : au moins un mot demandé doit apparaitre
      - require_all : tous les mots demandés doivent apparaitre
      - banned_regex : rejette si le motif est présent
      - require_regex : rejette si le motif n'est pas présent
    """
    title = clip.get("title") or ""
    low = title.lower()

    if require_any and not any(w.lower() in low for w in require_any):
        return False

    if require_all and not all(w.lower() in low for w in require_all):
        return False

    if banned_regex:
        try:
            if banned_regex.search(title):
                return False
        except Exception:
            # motif invalide → on considère que ça ne matche pas
            pass

    if require_regex:
        try:
            if not require_regex.search(title):
                return False
        except Exception:
            # motif invalide → sécurité : on rejette
            return False

    return True


def language_ok(
    clip: Dict[str, Any],
    channel: Optional[Dict[str, Any]],
    lang_clip: str,
    lang_channel: str,
) -> bool:
    """
    Vérifie la langue du clip (champ 'language') et/ou la langue de la chaîne
    (channel['broadcaster_language']). Si la chaîne n’a pas de langue, on n’exclut pas.
    """
    if not lang_clip and not lang_channel:
        return True

    ok_clip = True
    ok_chan = True

    if lang_clip:
        ok_clip = ((clip.get("language") or "").lower() == lang_clip.lower())

    if lang_channel:
        b_lang = (channel.get("broadcaster_language") or "").lower() if channel else ""
        ok_chan = (not b_lang) or (b_lang == lang_channel.lower())

    return ok_clip and ok_chan


# --------------------------- Scoring ---------------------------

def compute_scores(clips: List[Dict[str, Any]]) -> None:
    """
    Annote chaque clip avec un score '_score' basé sur :
      - vues normalisées (poids 0.65)
      - vues/heure normalisées (poids 0.25)
      - adéquation de durée (proche de 30s) (poids 0.10)
    """
    if not clips:
        return

    now = dt.datetime.now(dt.timezone.utc)
    views = [int(c.get("view_count", 0)) for c in clips]
    ages_h = [clip_age_hours(c, now=now) for c in clips]
    vph = [views[i] / ages_h[i] for i in range(len(clips))]

    v_max = max(views) or 1
    vph_max = max(vph) or 1

    for i, c in enumerate(clips):
        dur = float(c.get("duration", 0.0))
        duration_score = max(0.0, 1.0 - abs(dur - 30.0) / 30.0)  # pic ~30s
        v_norm = views[i] / v_max
        vph_norm = vph[i] / vph_max
        c["_score"] = float(0.65 * v_norm + 0.25 * vph_norm + 0.10 * duration_score)


# --------------------------- Déduplication ---------------------------

def dedupe_clips(
    clips: List[Dict[str, Any]],
    *,
    dedupe_window: int = 30,
) -> List[Dict[str, Any]]:
    """
    Déduplique les clips :
      1) Par (video_id, bucket d'offset) → garde le meilleur par groupe (score puis vues)
      2) Pour le reste (sans video_id/off), dédoublonne par similarité de titre (par streamer)
    """
    if not clips:
        return []

    buckets: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    leftovers: List[Dict[str, Any]] = []

    for c in clips:
        vid = c.get("video_id")
        off = c.get("vod_offset")
        if vid and isinstance(off, int):
            bucket = (vid, int(off // max(dedupe_window, 1)))
            buckets.setdefault(bucket, []).append(c)
        else:
            leftovers.append(c)

    kept: List[Dict[str, Any]] = []

    def keyfn(x: Dict[str, Any]):
        return (float(x.get("_score", 0.0)), int(x.get("view_count", 0)))

    for group in buckets.values():
        kept.append(sorted(group, key=keyfn, reverse=True)[0])

    leftovers_by_streamer: Dict[str, List[Dict[str, Any]]] = {}
    for c in leftovers:
        b = c.get("broadcaster_id") or ""
        leftovers_by_streamer.setdefault(b, []).append(c)

    for lst in leftovers_by_streamer.values():
        lst_sorted = sorted(lst, key=keyfn, reverse=True)
        selected: List[Dict[str, Any]] = []
        for cand in lst_sorted:
            t = cand.get("title") or ""
            if not any(_similar(t, (s.get("title") or "")) >= 0.92 for s in selected):
                selected.append(cand)
        kept.extend(selected)

    return kept


# --------------------------- Sélection finale ---------------------------

def greedy_fill(
    clips_sorted: List[Dict[str, Any]],
    *,
    min_total_duration: float,
    limit: int,
    max_per_streamer: int = 0,
    hard_limit: bool = False,
) -> List[Dict[str, Any]]:
    """
    Sélectionne des clips dans l'ordre fourni jusqu’à atteindre min_total_duration (et limit).
    Respecte un quota max par streamer si demandé.
    """
    total = 0.0
    chosen: List[Dict[str, Any]] = []
    per_streamer: Dict[str, int] = {}

    for c in clips_sorted:
        if hard_limit and len(chosen) >= limit:
            break

        key = (c.get("broadcaster_name") or c.get("broadcaster_id") or "_")
        if max_per_streamer > 0 and per_streamer.get(key, 0) >= max_per_streamer:
            continue

        chosen.append(c)
        per_streamer[key] = per_streamer.get(key, 0) + 1
        total += float(c.get("duration", 0.0))

        if total >= min_total_duration and (limit <= 0 or len(chosen) >= limit):
            break

    if not hard_limit and total < min_total_duration:
        for c in clips_sorted[len(chosen):]:
            key = (c.get("broadcaster_name") or c.get("broadcaster_id") or "_")
            if max_per_streamer > 0 and per_streamer.get(key, 0) >= max_per_streamer:
                continue
            chosen.append(c)
            per_streamer[key] = per_streamer.get(key, 0) + 1
            total += float(c.get("duration", 0.0))
            if total >= min_total_duration:
                break

    return chosen
