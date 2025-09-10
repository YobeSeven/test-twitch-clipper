# components/downloads/naming.py
# -*- coding: utf-8 -*-

from __future__ import annotations

from typing import Any, Dict, Optional

from .utils import safe_slug


__all__ = ["compose_filename", "proposed_title"]


def compose_filename(pattern: str, clip: Dict[str, Any], game_name: Optional[str]) -> str:
    """
    Construit un nom de fichier à partir d'un pattern.
    Variables disponibles dans 'pattern' :
      - {broadcaster} : nom du streamer (sanitizé)
      - {action}      : titre du clip (sanitizé)
      - {cid}         : id du clip
      - {game}        : nom du jeu/catégorie (sanitizé)
    Exemple de pattern :
      "{broadcaster}_{game}_{action}_{cid}.mp4"
    """
    broadcaster = safe_slug(clip.get("broadcaster_name") or clip.get("broadcaster_id") or "streamer", 50)
    action = safe_slug(clip.get("title") or "moment", 60)
    cid = clip.get("id") or "clip"
    game = safe_slug(game_name or "", 40)
    return pattern.format(broadcaster=broadcaster, action=action, cid=cid, game=game)


def proposed_title(clip: Dict[str, Any], game_name: Optional[str]) -> str:
    """
    Titre “proposé” (lisible) pour YouTube/TikTok (à affiner selon ton branding).
    """
    b = clip.get("broadcaster_name") or "Streamer"
    t = clip.get("title") or "Moment fort"
    return f"{b} — [{game_name}] {t}" if game_name else f"{b} — {t}"
