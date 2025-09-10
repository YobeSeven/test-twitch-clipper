# components/downloads/utils.py
# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import re
import time
import datetime as dt
from pathlib import Path
from typing import Any, Dict, Tuple, Optional, List


# --------------------------- Logs & timers ---------------------------

def _ts() -> str:
    return time.strftime("%H:%M:%S")

def info(msg: str) -> None:
    print(f"[{_ts()}] {msg}")

def step(i: int, n: int, msg: str) -> None:
    print(f"\n[{_ts()}] [{i}/{n}] {msg}")

def warn(msg: str) -> None:
    print(f"[{_ts()}] [WARN] {msg}")

def ok(msg: str) -> None:
    print(f"[{_ts()}] [OK] {msg}")

class StageTimer:
    def __init__(self, name: str):
        self.name = name
        self.t0 = time.time()
    def done(self) -> None:
        dt_s = time.time() - self.t0
        ok(f"{self.name} terminé en {dt_s:.1f}s")


# --------------------------- Fichiers ---------------------------

def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default

def save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------- Dossiers projet ---------------------------

def ensure_video_dirs(base_dir: Path) -> None:
    """
    Crée les dossiers vidéo attendus sous base_dir / 'video'.
    """
    (base_dir / "video" / "intro").mkdir(parents=True, exist_ok=True)
    (base_dir / "video" / "outro").mkdir(parents=True, exist_ok=True)
    (base_dir / "video" / "clips").mkdir(parents=True, exist_ok=True)
    (base_dir / "video" / "finale").mkdir(parents=True, exist_ok=True)


# --------------------------- Temps & formats ---------------------------

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)

def to_rfc3339(d: dt.datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")

def parse_window(window: str) -> Tuple[dt.datetime, dt.datetime]:
    """
    '1h', '24h', '7d' → (start_utc, end_utc)
    """
    end = now_utc()
    w = (window or "").strip().lower()
    if w.endswith("h"):
        hours = int(w[:-1] or "1")
        start = end - dt.timedelta(hours=hours)
    elif w.endswith("d"):
        days = int(w[:-1] or "1")
        start = end - dt.timedelta(days=days)
    else:
        raise ValueError("Fenêtre non reconnue. Utilise 1h, 24h, 7d…")
    return start, end


# --------------------------- Texte & parsing ---------------------------

def safe_slug(text: str, max_len: int = 60) -> str:
    """
    Nettoie une chaîne pour usage en nom de fichier.
    """
    text = re.sub(r"[^\w\-\. ]+", "", (text or ""), flags=re.UNICODE).strip()
    text = re.sub(r"\s+", "_", text)
    return text[:max_len] if len(text) > max_len else text

def parse_csv_list(s: Optional[str]) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]
