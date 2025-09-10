#!/usr/bin/env python3
# -*- coding: utf-8 -*-

r"""
Twitch Clips Harvester — main (modulaire)

Architecture :
- components/downloads/twitch_client.py  → client Helix (auth + endpoints)
- components/downloads/collect.py        → collecte clips (par jeux / par diffuseur), résolutions ids
- components/downloads/filters.py        → filtres, scoring, dédup, sélection
- components/downloads/downloader.py     → téléchargements (yt-dlp + fallback), vérif audio
- components/downloads/utils.py          → logs, IO json, temps, slugs, dossiers
- components/downloads/naming.py         → noms de fichiers & titres proposés

Exemples :
  python main.py fetch --mode top-broadcasters --streamers-only "kamet0,squeezie" --window 48h --sort views
  python main.py fetch --mode game --game "Overwatch" --window 24h --language-clip fr --sort score
"""

from __future__ import annotations

import os
import argparse
import datetime as dt
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

# Modules internes
from components.downloads.twitch_client import TwitchClient
from components.downloads.collect import (
    resolve_game_ids_from_names,
    iter_top_games_ids,
    iter_clips_for_games,
    iter_clips_for_broadcaster,
    resolve_streamers_only_to_ids,
)
from components.downloads.filters import (
    clip_age_hours,
    passes_basic_filters,
    passes_title_advanced,
    language_ok,
    compute_scores,
    dedupe_clips,
    greedy_fill,
    compile_regex_or_none,
)
from components.downloads.downloader import download_clip_or_fallback
from components.downloads.utils import (
    info, warn, ok, step, StageTimer,
    load_json, save_json,
    ensure_video_dirs,
    parse_window,
    parse_csv_list,
)
from components.downloads.naming import compose_filename, proposed_title

# YAML (optionnel) pour config.yaml
try:
    import yaml  # type: ignore
except Exception:
    yaml = None

# --------------------------- Chemins ---------------------------

ROOT = Path(__file__).resolve().parent
VIDEO_DIR = ROOT / "video"
CLIPS_DIR = VIDEO_DIR / "clips"
INDEX_PATH = ROOT / "downloaded_clips.json"   # index global anti-doublons (par id)
SELECTED_LOG = ROOT / "selected_clips.json"   # journal du dernier batch
CONFIG_PATH = ROOT / "config.yaml"            # paramètres par défaut (optionnel)

# --------------------------- Config défaut ---------------------------

def load_config_defaults() -> Dict[str, Any]:
    base = {
        "mode": "game",            # "game" | "top-games" | "top-broadcasters"
        "game": None,              # utilisé si mode=game
        "games_limit": 10,         # si mode=top-games
        "window": "24h",
        # Filtres de base
        "min_views": 0,
        "min_duration": 0.0,
        "max_duration": 600.0,
        "banned": "",
        "language_clip": "",
        "language_channel": "",
        # Filtres avancés
        "min_vph": 0.0,
        "streamers_only": "",
        "require_words_any": "",
        "require_words_all": "",
        "banned_regex": "",
        "require_regex": "",
        # Tri / pool / sélection
        "sort": "score",           # "score" | "views" | "recent"
        "pool_cap": 1200,
        "min_total_duration": 480, # 8 minutes
        "limit": 20,
        "max_per_streamer": 0,
        "dedupe_window": 30,
        "hard_limit": False,
        # top-broadcasters
        "top_broadcasters": 10,
        "broadcaster_min_clips": 2,
        "include_games": "",       # CSV (aide la découverte si pas de streamers_only)
        # audio & fichiers
        "require_audio": False,
        "filename_pattern": "{broadcaster}_{action}_{cid}.mp4",
        # bannis
        "ban_streamers": "",
        # téléchargement
        "video_quality": "",
        "download_retries": 3,
        # logs
        "verbose": False,
    }
    if yaml and CONFIG_PATH.exists():
        try:
            y = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
            base.update(y.get("fetch", {}))
        except Exception:
            pass
    return base

# --------------------------- Commande principale ---------------------------

def cmd_fetch(args):
    load_dotenv()
    client_id = os.getenv("TWITCH_CLIENT_ID")
    client_secret = os.getenv("TWITCH_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SystemExit("TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET manquants dans .env")

    ensure_video_dirs(ROOT)
    index: Dict[str, Any] = load_json(INDEX_PATH, {})

    cfg = load_config_defaults()
    for k, v in vars(args).items():
        if v is not None:
            cfg[k] = v

    # -------- Etape 1 : Préparation
    step(1, 5, f"Préparation (mode={cfg['mode']}, fenêtre={cfg['window']})")
    tprep = StageTimer("Préparation")

    tw = TwitchClient(client_id, client_secret)
    tw.authenticate()

    # Fenêtre
    start, end = parse_window(str(cfg["window"]))

    # Jeux/catégories (selon mode)
    game_ids: List[str] = []
    include_games = str(cfg.get("include_games") or "").strip()

    if cfg["mode"] == "game":
        if not cfg["game"]:
            raise SystemExit("En mode 'game', --game est requis.")
        game_ids = resolve_game_ids_from_names(tw, str(cfg["game"]))
    elif cfg["mode"] == "top-games":
        game_ids = iter_top_games_ids(tw, int(cfg["games_limit"]))
    elif cfg["mode"] == "top-broadcasters":
        # utile seulement si découverte via jeux (pas de streamers_only)
        if include_games:
            game_ids = resolve_game_ids_from_names(tw, include_games)
        else:
            game_ids = iter_top_games_ids(tw, int(cfg["games_limit"]))
    else:
        raise SystemExit("mode inconnu. Utilise 'game' | 'top-games' | 'top-broadcasters'.")

    # Listes / regex
    banned_streamers = parse_csv_list(cfg.get("ban_streamers") or "")
    streamers_only = parse_csv_list(cfg.get("streamers_only") or "")
    banned_set = set([s.lower() for s in banned_streamers])
    only_set = set([s.lower() for s in streamers_only])

    require_any = parse_csv_list(cfg.get("require_words_any") or "")
    require_all = parse_csv_list(cfg.get("require_words_all") or "")
    banned_regex = compile_regex_or_none(cfg.get("banned_regex") or "")
    require_regex = compile_regex_or_none(cfg.get("require_regex") or "")

    tprep.done()

    # -------- Etape 2 : Collecte (pool)
    step(2, 5, "Collecte des clips (pool)")
    tcol = StageTimer("Collecte")
    pool: List[Dict[str, Any]] = []

    if cfg["mode"] in ("game", "top-games"):
        count_pool = 0
        for clip in iter_clips_for_games(tw, game_ids, start, end, int(cfg["pool_cap"])):
            pool.append(clip)
            count_pool += 1
            if cfg.get("verbose") and count_pool % 200 == 0:
                info(f"… {count_pool} clips collectés")

    elif cfg["mode"] == "top-broadcasters":
        if streamers_only:  # chemin direct par diffuseur(s)
            target_ids = resolve_streamers_only_to_ids(tw, streamers_only)
            if not target_ids:
                print("Aucun streamer résolu depuis --streamers-only (logins/IDs).")
                return
            # pour l'étape des filtres (inclusifs)
            for _id in target_ids:
                only_set.add(_id.lower())

            count_pool = 0
            for b_id in target_ids:
                if b_id.lower() in banned_set:
                    continue
                for c in iter_clips_for_broadcaster(tw, b_id, start, end, pool_cap=int(cfg["pool_cap"])):
                    bname = (c.get("broadcaster_name") or "").lower()
                    if bname in banned_set:
                        continue
                    pool.append(c)
                    count_pool += 1
                    if cfg.get("verbose") and count_pool % 200 == 0:
                        info(f"… {count_pool} clips collectés")
        else:
            # Découverte via jeux (si pas de streamers_only)
            broadcasters = discover_via_games_and_rank(
                tw=tw,
                game_ids=game_ids,
                start=start,
                end=end,
                pool_cap=int(cfg["pool_cap"]),
                lang_clip=str(cfg["language_clip"]),
                lang_channel=str(cfg["language_channel"]),
                min_views=int(cfg["min_views"]),
                min_dur=float(cfg["min_duration"]),
                max_dur=float(cfg["max_duration"]),
                banned=parse_csv_list(cfg.get("banned") or ""),
                top_n=int(cfg["top_broadcasters"]),
                broadcaster_min_clips=int(cfg["broadcaster_min_clips"]),
                banned_streamers=banned_streamers,
                streamers_only=streamers_only,
                require_any=require_any,
                require_all=require_all,
                banned_regex=banned_regex,
                require_regex=require_regex,
                min_vph=float(cfg.get("min_vph") or 0.0),
            )
            if not broadcasters:
                print("Aucun diffuseur éligible trouvé sur la fenêtre.")
                return

            count_pool = 0
            for b_id in broadcasters:
                if b_id.lower() in banned_set:
                    continue
                for c in iter_clips_for_broadcaster(tw, b_id, start, end, pool_cap=int(cfg["pool_cap"])):
                    bname = (c.get("broadcaster_name") or "").lower()
                    if bname in banned_set:
                        continue
                    pool.append(c)
                    count_pool += 1
                    if cfg.get("verbose") and count_pool % 200 == 0:
                        info(f"… {count_pool} clips collectés")

    info(f"Pool brut: {len(pool)} clips")
    tcol.done()
    if not pool:
        print("Aucun clip trouvé pour ces paramètres.")
        return

    # -------- Etape 3 : Filtres (dont langue batch)
    step(3, 5, "Filtres (vues/durée/mots + langue + inclusifs/exclusifs + VPH + regex)")
    tflt = StageTimer("Filtres")

    lang_clip = str(cfg["language_clip"])
    lang_channel = str(cfg["language_channel"])
    banned_words = parse_csv_list(cfg.get("banned") or "")

    # Batch langue si besoin (✅ CORRIGÉ)
    channel_cache: Dict[str, Dict[str, Any]] = {}
    if lang_clip or lang_channel:
        unique_ids = sorted({c.get("broadcaster_id") for c in pool if c.get("broadcaster_id")})
        channel_cache = tw.get_channels_batch(unique_ids)

    filtered: List[Dict[str, Any]] = []
    for c in pool:
        bname = (c.get("broadcaster_name") or "").lower()
        bid = (c.get("broadcaster_id") or "").lower()

        # inclusifs (si fournis)
        if only_set and (bname not in only_set) and (bid not in only_set):
            continue

        # exclusifs
        if bname in banned_set or bid in banned_set:
            continue

        if not passes_basic_filters(
            c,
            min_views=int(cfg["min_views"]),
            min_duration=float(cfg["min_duration"]),
            max_duration=float(cfg["max_duration"]),
            banned_words=banned_words
        ):
            continue

        # VPH filtre
        min_vph = float(cfg.get("min_vph") or 0.0)
        if min_vph > 0:
            views = int(c.get("view_count", 0))
            vph = views / clip_age_hours(c)
            if vph < min_vph:
                continue

        # Mots requis / regex
        if not passes_title_advanced(
            c,
            require_any=require_any,
            require_all=require_all,
            banned_regex=banned_regex,
            require_regex=require_regex
        ):
            continue

        # Langue
        if lang_clip or lang_channel:
            ch = channel_cache.get(c.get("broadcaster_id") or "")
            if not language_ok(c, ch, lang_clip, lang_channel):
                continue

        filtered.append(c)

    info(f"Après filtres: {len(filtered)} clips")
    tflt.done()
    if not filtered:
        print("Aucun clip ne correspond aux filtres.")
        return

    # -------- Etape 4 : Scoring + Dédup + Tri
    step(4, 5, "Scoring, déduplication et tri")
    tscore = StageTimer("Scoring+Dédup")
    compute_scores(filtered)
    deduped = dedupe_clips(filtered, dedupe_window=int(cfg["dedupe_window"]))

    sort_key = str(cfg["sort"]).lower()
    if sort_key == "views":
        deduped.sort(key=lambda c: int(c.get("view_count", 0)), reverse=True)
    elif sort_key == "recent":
        def to_dt(c):
            try:
                return dt.datetime.fromisoformat((c.get("created_at") or "").replace("Z", "+00:00"))
            except Exception:
                return dt.datetime.fromtimestamp(0, tz=dt.timezone.utc)
        deduped.sort(key=to_dt, reverse=True)
    else:  # score
        deduped.sort(key=lambda c: c.get("_score", 0.0), reverse=True)

    info(f"Après dédup: {len(deduped)} clips (tri={cfg['sort']})")
    tscore.done()

    # -------- Etape 5 : Sélection
    step(5, 5, f"Sélection (objectif ≥ {int(cfg['min_total_duration'])} s)")
    tsel = StageTimer("Sélection")
    selected = greedy_fill(
        deduped,
        min_total_duration=float(cfg["min_total_duration"]),
        limit=int(cfg["limit"]),
        max_per_streamer=int(cfg["max_per_streamer"]),
        hard_limit=bool(cfg["hard_limit"]),
    )
    total_sec = sum(float(c.get("duration", 0.0)) for c in selected)
    info(f"Sélection: {len(selected)} clips, total ≈ {int(total_sec)} s (~{total_sec/60:.1f} min)")
    tsel.done()

    if not selected:
        print("Impossible d'atteindre la durée minimale avec ces paramètres.")
        return

    # -------- Téléchargements
    require_audio = bool(cfg["require_audio"])
    filename_pattern = str(cfg["filename_pattern"] or "{broadcaster}_{action}_{cid}.mp4")
    video_quality = str(cfg.get("video_quality") or "")
    dl_retries = int(cfg.get("download_retries") or 2)

    # (Optionnel) résolution des noms de jeux pour les sélectionnés (mieux pour {game})
    try:
        unique_game_ids = sorted({c.get("game_id") for c in selected if c.get("game_id")})
        game_name_by_id = tw.get_games_by_ids(unique_game_ids) if unique_game_ids else {}
    except Exception:
        game_name_by_id = {}

    for clip in selected:
        cid = clip["id"]
        game_name = game_name_by_id.get(clip.get("game_id", ""), None) if clip.get("game_id") else None
        out_name = compose_filename(filename_pattern, clip, game_name)
        out_path = CLIPS_DIR / out_name

        if cfg.get("verbose"):
            info(f"Tél.: {clip.get('broadcaster_name')} | {clip.get('title')} → {out_path.name}")

        ok_dl, msg = download_clip_or_fallback(
            clip_url=clip.get("url") or "",
            thumbnail_url=clip.get("thumbnail_url") or "",
            out_path=out_path,
            video_quality=video_quality,
            retries=dl_retries,
            require_audio=require_audio,
            verbose=bool(cfg.get("verbose")),
        )
        if not ok_dl:
            warn(f"Echec ({cid}) : {msg}")
            continue

        # MAJ index
        index[cid] = {
            "path": str(out_path.relative_to(ROOT)),
            "proposed_title": proposed_title(clip, game_name),
            "file_name": out_path.name,
            "title": clip.get("title"),
            "view_count": clip.get("view_count"),
            "duration": clip.get("duration"),
            "created_at": clip.get("created_at"),
            "broadcaster_id": clip.get("broadcaster_id"),
            "broadcaster_name": clip.get("broadcaster_name"),
            "url": clip.get("url"),
            "game_id": clip.get("game_id"),
            "game_name": game_name,
            "language": clip.get("language"),
            "video_id": clip.get("video_id"),
            "vod_offset": clip.get("vod_offset"),
            "_score": clip.get("_score"),
        }
        save_json(INDEX_PATH, index)

    # Journal du batch
    save_json(SELECTED_LOG, [
        {
            "id": c["id"],
            "file_name": compose_filename(filename_pattern, c, game_name_by_id.get(c.get("game_id",""), None)),
            "proposed_title": proposed_title(c, game_name_by_id.get(c.get("game_id",""), None)),
            "url": c.get("url"),
            "views": c.get("view_count"),
            "duration": c.get("duration"),
            "created_at": c.get("created_at"),
            "broadcaster": c.get("broadcaster_name"),
            "score": round(float(c.get("_score", 0.0)), 3)
        }
        for c in selected
    ])

    print(f"\n✅ Téléchargements terminés ({len(selected)} fichiers) → {CLIPS_DIR}")
    print(f"Durée totale sélectionnée ≈ {int(total_sec)} s (~{total_sec/60:.1f} min).")

# --------------------------- Découverte via jeux (si pas de streamers_only) ---------------------------

def discover_via_games_and_rank(
    *,
    tw: TwitchClient,
    game_ids: List[str],
    start: dt.datetime,
    end: dt.datetime,
    pool_cap: int,
    lang_clip: str,
    lang_channel: str,
    min_views: int,
    min_dur: float,
    max_dur: float,
    banned: List[str],
    top_n: int,
    broadcaster_min_clips: int = 2,
    banned_streamers: List[str] | None = None,
    streamers_only: List[str] | None = None,
    require_any: List[str] | None = None,
    require_all: List[str] | None = None,
    banned_regex=None,
    require_regex=None,
    min_vph: float = 0.0,
) -> List[str]:
    """
    Logique 'discover_top_broadcasters_from_clips' :
    - balaye des jeux top → filtre → regroupe par diffuseur → classe et renvoie les meilleurs IDs
    """
    banned_set = set([s.strip().lower() for s in (banned_streamers or []) if s.strip()])
    only_lower = set([s.strip().lower() for s in (streamers_only or []) if s.strip()])

    # 1) pool via jeux
    pool: List[Dict[str, Any]] = [c for c in iter_clips_for_games(tw, game_ids, start, end, pool_cap)]
    if not pool:
        return []

    # 2) batch langue
    channel_cache: Dict[str, Dict[str, Any]] = {}
    if lang_clip or lang_channel:
        unique_ids = sorted({c.get("broadcaster_id") for c in pool if c.get("broadcaster_id")})
        channel_cache = tw.get_channels_batch(unique_ids)

    # 3) filtres
    filtered: List[Dict[str, Any]] = []
    for c in pool:
        bname = (c.get("broadcaster_name") or "").lower()
        bid = (c.get("broadcaster_id") or "").lower()

        if only_lower and (bname not in only_lower) and (bid not in only_lower):
            continue
        if bname in banned_set or bid in banned_set:
            continue

        if not passes_basic_filters(
            c, min_views=min_views, min_duration=min_dur, max_duration=max_dur, banned_words=banned
        ):
            continue

        if min_vph > 0:
            views = int(c.get("view_count", 0))
            vph = views / clip_age_hours(c)
            if vph < min_vph:
                continue

        if not passes_title_advanced(
            c, require_any=require_any or [], require_all=require_all or [],
            banned_regex=banned_regex, require_regex=require_regex
        ):
            continue

        if lang_clip or lang_channel:
            ch = channel_cache.get(c.get("broadcaster_id") or "")
            if not language_ok(c, ch, lang_clip, lang_channel):
                continue

        filtered.append(c)

    if not filtered:
        return []

    # 4) score par diffuseur (somme vues + médiane + count)
    by_b: Dict[str, Dict[str, Any]] = {}
    for c in filtered:
        b = c.get("broadcaster_id")
        if not b:
            continue
        d = by_b.setdefault(b, {"clips": [], "sum_views": 0, "views": []})
        v = int(c.get("view_count", 0))
        d["clips"].append(c); d["sum_views"] += v; d["views"].append(v)

    scored: List[tuple[str, float, int, int]] = []
    sums = [v["sum_views"] for v in by_b.values()] or [1]
    max_sum = max(sums) or 1

    for b_id, info in by_b.items():
        count = len(info["clips"])
        if count < broadcaster_min_clips:
            continue
        median = sorted(info["views"])[count // 2] if info["views"] else 0
        score = 0.6 * (info["sum_views"] / max_sum) + 0.3 * (median / (median or 1)) + 0.1 * (count / (count or 1))
        scored.append((b_id, score, info["sum_views"], count))

    scored.sort(key=lambda t: (t[1], t[2], t[3]), reverse=True)
    return [b for (b, _, __, ___) in scored[:top_n]]

# --------------------------- CLI ---------------------------

def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Twitch Clips Harvester (modulaire)")
    sub = p.add_subparsers(dest="command")

    f = sub.add_parser("fetch", help="Collecte et télécharge des clips selon paramètres")

    # Mode / périmètre
    f.add_argument("--mode", type=str, choices=["game", "top-games", "top-broadcasters"], help="Mode de balayage")
    f.add_argument("--game", type=str, help='Nom du jeu (ex: "Overwatch") si mode=game')
    f.add_argument("--games-limit", type=int, help="Nb de jeux à balayer si mode=top-games")
    f.add_argument("--include-games", type=str, help='CSV de jeux pour aider la découverte (si pas de streamers_only)')
    f.add_argument("--window", type=str, help='Fenêtre (ex: "1h", "24h", "7d")')

    # Filtres de base
    f.add_argument("--min-views", type=int, help="Seuil minimal de vues")
    f.add_argument("--min-duration", type=float, help="Durée minimale (s)")
    f.add_argument("--max-duration", type=float, help="Durée maximale (s)")
    f.add_argument("--banned", type=str, help="Mots interdits (titre) séparés par virgules")
    f.add_argument("--language-clip", type=str, help='Langue des clips, ex: "fr"')
    f.add_argument("--language-channel", type=str, help='Langue des chaînes, ex: "fr"')

    # Filtres avancés
    f.add_argument("--min-vph", type=float, help="Vues par heure minimale (popularité instantanée)")
    f.add_argument("--streamers-only", type=str, help='CSV de streamers à garder uniquement (logins et/ou IDs)')
    f.add_argument("--require-words-any", type=str, help='CSV de mots dont AU MOINS UN doit apparaitre dans le titre')
    f.add_argument("--require-words-all", type=str, help='CSV de mots qui doivent TOUS apparaitre dans le titre')
    f.add_argument("--banned-regex", type=str, help='Regex pour exclure des titres')
    f.add_argument("--require-regex", type=str, help='Regex requise pour accepter un titre')

    # Tri / pool / sélection
    f.add_argument("--sort", type=str, choices=["score", "views", "recent"], help="Critère de tri final")
    f.add_argument("--pool-cap", type=int, help="Taille du pool scanné (pagination avant tri)")
    f.add_argument("--limit", type=int, help="Nombre de clips cible (peut être dépassé si hard_limit=False)")
    f.add_argument("--min-total-duration", type=float, help="Durée totale minimale (s) à atteindre")
    f.add_argument("--max-per-streamer", type=int, help="Quota max par streamer (0 = sans limite)")
    f.add_argument("--dedupe-window", type=int, help="Fenêtre (s) pour fusionner des clips d'une même séquence")
    f.add_argument("--hard-limit", action="store_true", help="Ne jamais dépasser --limit, même si durée pas atteinte")

    # top-broadcasters
    f.add_argument("--top-broadcasters", type=int, help="Nombre de diffuseurs à retenir en mode top-broadcasters")
    f.add_argument("--broadcaster-min-clips", type=int, help="Nb minimal de clips/24-48h pour être éligible")
    # (⚠️ pas de doublon de --include-games ici)

    # Fichiers & audio
    f.add_argument("--require-audio", action="store_true", help="Ignorer les clips sans piste audio")
    f.add_argument("--filename-pattern", type=str, help='Pattern nom de fichier (ex: "{broadcaster}_{game}_{action}_{cid}.mp4")')

    # Bannir des streamers
    f.add_argument("--ban-streamers", type=str, help='CSV de streamers à bannir (noms et/ou IDs)')

    # Téléchargement
    f.add_argument("--video-quality", type=str, help='Qualité vidéo cible pour yt-dlp (ex: "720p", "1080p", "best")')
    f.add_argument("--download-retries", type=int, help="Tentatives de téléchargement (fallback et yt-dlp)")

    # Logs
    f.add_argument("--verbose", action="store_true", help="Afficher plus de logs pendant l'exécution")

    return p

def main():
    parser = build_argparser()
    args = parser.parse_args()
    if args.command == "fetch":
        cmd_fetch(args)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()

