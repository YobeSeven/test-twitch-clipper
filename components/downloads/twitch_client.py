# components/downloads/twitch_client.py
# -*- coding: utf-8 -*-

# C’est la classe TwitchClient responsable des appels à l’API Helix (auth, clips, chaînes, jeux…). On la réutilisera partout.

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import requests


TWITCH_OAUTH_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_API_BASE = "https://api.twitch.tv/helix"


class TwitchClient:
    """
    Client minimal et robuste pour l'API Twitch Helix.
    - Auth automatique via client_credentials
    - Retry simple sur erreurs HTTP
    - Méthodes utilitaires: clips, channels, games, users (logins → ids)
    """

    def __init__(self, client_id: str, client_secret: str, max_retries: int = 2):
        self.client_id = client_id
        self.client_secret = client_secret
        self.session = requests.Session()
        self.max_retries = max_retries
        self.token: Optional[str] = None

    # ----------------- Auth -----------------

    def authenticate(self) -> None:
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
        }
        r = self.session.post(TWITCH_OAUTH_URL, data=data, timeout=20)
        r.raise_for_status()
        self.token = r.json()["access_token"]

    def _headers(self) -> Dict[str, str]:
        if not self.token:
            raise RuntimeError("Missing OAuth token (call authenticate() first)")
        return {"Client-ID": self.client_id, "Authorization": f"Bearer {self.token}"}

    # ----------------- Core GET avec retry -----------------

    def get(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{TWITCH_API_BASE}/{path.lstrip('/')}"
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                time.sleep(1.2 * attempt)
            r = self.session.get(url, headers=self._headers(), params=params, timeout=30)

            # Jeton expiré → on réauthentifie une fois
            if r.status_code == 401:
                self.authenticate()
                r = self.session.get(url, headers=self._headers(), params=params, timeout=30)

            try:
                r.raise_for_status()
                return r.json()
            except requests.HTTPError as e:
                if attempt >= self.max_retries:
                    raise e
        return {}

    # ----------------- Endpoints Helix utiles -----------------

    def search_categories(self, query: str, first: int = 25) -> List[Dict[str, Any]]:
        """Recherche de catégories/jeux par nom."""
        payload = self.get("search/categories", {"query": query, "first": min(100, first)})
        return payload.get("data", [])

    def get_games_top(self, first: int = 100, after: Optional[str] = None) -> Dict[str, Any]:
        """Jeux/catégories les plus populaires (pagination)."""
        params: Dict[str, Any] = {"first": min(100, first)}
        if after:
            params["after"] = after
        return self.get("games/top", params)

    def get_games_by_ids(self, ids: List[str]) -> Dict[str, str]:
        """
        Retourne {id: name} pour une liste de game_ids.
        L'endpoint accepte plusieurs id=..., on regroupe par lots (~100 max).
        """
        result: Dict[str, str] = {}
        if not ids:
            return result

        chunk = 100
        for i in range(0, len(ids), chunk):
            part = ids[i : i + chunk]
            params = [("id", gid) for gid in part]
            url = f"{TWITCH_API_BASE}/games"
            r = self.session.get(url, headers=self._headers(), params=params, timeout=30)
            r.raise_for_status()
            data = r.json().get("data", [])
            for g in data:
                result[g["id"]] = g["name"]
        return result

    def get_clips(self, **params) -> Dict[str, Any]:
        """
        Récupère des clips. Un des paramètres 'game_id'/'broadcaster_id'/'id' est requis.
        Params utiles: first (<=100), started_at, ended_at, after (pagination).
        """
        p: Dict[str, Any] = {"first": min(100, int(params.get("first", 100)))}
        for k in ("id", "game_id", "broadcaster_id", "started_at", "ended_at", "after"):
            if params.get(k) is not None:
                p[k] = params[k]
        return self.get("clips", p)

    def get_channel_info(self, broadcaster_id: str) -> Optional[Dict[str, Any]]:
        """Infos d'une chaîne (langue, titre, catégorie courante…)."""
        data = self.get("channels", {"broadcaster_id": broadcaster_id}).get("data", [])
        return data[0] if data else None

    def get_channels_batch(self, broadcaster_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Récupère en lot les infos de chaînes. Retourne {broadcaster_id: channel_info}.
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not broadcaster_ids:
            return out

        chunk = 100
        for i in range(0, len(broadcaster_ids), chunk):
            part = broadcaster_ids[i : i + chunk]
            params = [("broadcaster_id", bid) for bid in part]
            url = f"{TWITCH_API_BASE}/channels"
            r = self.session.get(url, headers=self._headers(), params=params, timeout=30)
            r.raise_for_status()
            data = r.json().get("data", [])
            for ch in data:
                out[ch.get("broadcaster_id")] = ch
        return out

    def get_users_by_logins(self, logins: List[str]) -> Dict[str, str]:
        """
        Convertit des logins (ex: 'kamet0') en IDs. Retourne {login_lower: user_id}.
        """
        out: Dict[str, str] = {}
        if not logins:
            return out

        chunk = 100
        for i in range(0, len(logins), chunk):
            part = logins[i : i + chunk]
            params = [("login", lg.lower()) for lg in part]
            url = f"{TWITCH_API_BASE}/users"
            r = self.session.get(url, headers=self._headers(), params=params, timeout=30)
            r.raise_for_status()
            data = r.json().get("data", [])
            for u in data:
                login = (u.get("login") or "").lower()
                uid = u.get("id")
                if login and uid:
                    out[login] = uid
        return out
