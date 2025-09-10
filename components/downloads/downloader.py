# components/downloads/downloader.py
# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional, Tuple

import requests
from tqdm import tqdm

__all__ = [
    "derive_mp4_url_from_thumbnail",
    "ytdlp_format_from_quality",
    "download_clip_via_ytdlp",
    "download_binary",
    "clip_has_audio_via_ytdlp_metadata",
    "mp4_has_audio_pure",
    "has_audio_stream",
    "download_clip_or_fallback",
]


# --------------------------- Helpers URL/format ---------------------------

def derive_mp4_url_from_thumbnail(thumbnail_url: str) -> Optional[str]:
    """
    Les clips Twitch ont souvent une miniature de la forme:
      https://clips-media-assets2.twitch.tv/AT-cm%7C12345-...-preview-480x272.jpg
    On peut en déduire un .mp4 direct:
      https://clips-media-assets2.twitch.tv/AT-cm%7C12345-....mp4
    """
    if not thumbnail_url:
        return None
    mp4 = re.sub(r"-preview-.*\.jpg$", ".mp4", thumbnail_url)
    return mp4 if mp4.endswith(".mp4") else None


def ytdlp_format_from_quality(q: str) -> Optional[str]:
    """
    Construit un 'format selector' pour yt-dlp selon une qualité demandée.
    - "720p" -> bestvideo[height<=720]+bestaudio/best[height<=720]
    - "1080p" -> idem
    - "best" / "worst"
    - "" -> None (laisser yt-dlp choisir)
    """
    q = (q or "").strip().lower()
    if not q:
        return None
    if q.endswith("p") and q[:-1].isdigit():
        h = int(q[:-1])
        return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]"
    if q in ("best", "worst"):
        return q
    return None


# --------------------------- Téléchargements ---------------------------

def download_clip_via_ytdlp(
    clip_url: str,
    out_path: Path,
    *,
    video_quality: str = "",
    retries: int = 2,
) -> bool:
    """
    Télécharge un clip via yt-dlp (si dispo). Retourne True si le fichier existe et > 0 octet.
    """
    try:
        import yt_dlp  # type: ignore
    except Exception:
        return False

    fmt = ytdlp_format_from_quality(video_quality)
    ydl_opts = {
        "outtmpl": str(out_path),
        "quiet": True,
        "noprogress": True,
        "retries": 3,
        "concurrent_fragment_downloads": 3,
        "ignoreerrors": True,
    }
    if fmt:
        ydl_opts["format"] = fmt

    attempt = 0
    while attempt < max(1, retries):
        attempt += 1
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([clip_url])
            return out_path.exists() and out_path.stat().st_size > 0
        except Exception:
            time.sleep(1.2 * attempt)
    return False


def download_binary(url: str, out_path: Path, *, retries: int = 2) -> bool:
    """
    Fallback : téléchargement HTTP direct (streaming) avec barre de progression tqdm.
    """
    attempt = 0
    while attempt < max(1, retries):
        attempt += 1
        try:
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", 0))
                with open(out_path, "wb") as f, tqdm(
                    total=total if total > 0 else None,
                    unit="B",
                    unit_scale=True,
                    desc=out_path.name,
                ) as pbar:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            if total > 0:
                                pbar.update(len(chunk))
            return out_path.exists() and out_path.stat().st_size > 0
        except Exception:
            time.sleep(1.2 * attempt)
    return False


# --------------------------- Audio checks ---------------------------

def clip_has_audio_via_ytdlp_metadata(clip_url: str) -> Optional[bool]:
    """
    Pré-check via yt-dlp (sans télécharger) : True si un format annonce de l'audio,
    False si tous les formats ont 'acodec=none', None si yt-dlp indisponible/erreur.
    """
    try:
        import yt_dlp  # type: ignore
    except Exception:
        return None

    try:
        ydl_opts = {"quiet": True, "noprogress": True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clip_url, download=False)
        fmts = info.get("formats") or []
        for f in fmts:
            acodec = f.get("acodec")
            if acodec and acodec != "none":
                return True
        return False
    except Exception:
        return None


def mp4_has_audio_pure(path: Path) -> Optional[bool]:
    """
    Parse MP4 (boxes) et retourne True si une piste 'soun' existe (handler_type),
    False si aucune piste audio, None si parsing échoue.
    """
    try:
        with open(path, "rb") as f:
            size = path.stat().st_size

            def read_u32(off):
                f.seek(off)
                b = f.read(4)
                return int.from_bytes(b, "big") if len(b) == 4 else None

            def read_type(off):
                f.seek(off + 4)
                b = f.read(4)
                try:
                    return b.decode("ascii")
                except Exception:
                    return ""

            def walk(off, end):
                while off < end:
                    sz = read_u32(off)
                    typ = read_type(off)
                    if not sz or sz < 8:
                        return None
                    hdr = 8
                    if sz == 1:  # largesize
                        f.seek(off + 8)
                        largesz = int.from_bytes(f.read(8), "big")
                        sz = largesz
                        hdr = 16
                    box_end = off + sz if sz != 0 else end

                    if typ in ("moov", "trak", "mdia"):
                        res = walk(off + hdr, box_end)
                        if res is not None:
                            return res
                    elif typ == "hdlr":
                        f.seek(off + hdr + 8)  # FullBox(4) + pre_defined(4)
                        htype = f.read(4)
                        if htype == b"soun":
                            return True
                    off = box_end
                return False

            return walk(0, size)
    except Exception:
        return None


def has_audio_stream(path: Path) -> Optional[bool]:
    """
    True si piste audio détectée, False si non, None si indéterminé.
    Cascade : ffprobe -> parse MP4 pur-Python.
    """
    ffprobe = os.getenv("FFPROBE") or shutil.which("ffprobe")
    if ffprobe:
        try:
            cmd = [
                ffprobe,
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                str(path),
            ]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if out.returncode == 0 and "audio" in (out.stdout or "").lower():
                return True
            if out.returncode == 0:
                return False
        except Exception:
            pass
    return mp4_has_audio_pure(path)


# --------------------------- Orchestration ---------------------------

def download_clip_or_fallback(
    *,
    clip_url: str,
    thumbnail_url: str,
    out_path: Path,
    video_quality: str = "",
    retries: int = 2,
    require_audio: bool = False,
    verbose: bool = False,
) -> Tuple[bool, str]:
    """
    Tente de télécharger un clip :
      1) Pré-check audio via yt-dlp (si require_audio + yt-dlp)
      2) yt-dlp (format qualité si demandé)
      3) Fallback direct MP4 (dérivé de la miniature)
      4) Vérif audio post-téléchargement si require_audio
    Retourne (ok, message).
    """
    # 1) Pré-check audio (si demandé)
    if require_audio and clip_url:
        pre = clip_has_audio_via_ytdlp_metadata(clip_url)
        if pre is False:
            return (False, "Formats annoncés sans audio (pré-check)")

    # 2) yt-dlp
    ok = False
    if clip_url:
        ok = download_clip_via_ytdlp(clip_url, out_path, video_quality=video_quality, retries=retries)
        if verbose and ok:
            return (True, "Téléchargé via yt-dlp")

    # 3) Fallback MP4 depuis miniature
    if not ok:
        mp4 = derive_mp4_url_from_thumbnail(thumbnail_url or "")
        if not mp4:
            return (False, "URL MP4 introuvable depuis la miniature")
        ok = download_binary(mp4, out_path, retries=retries)
        if not ok:
            return (False, "Téléchargement fallback MP4 échoué")

    # 4) Vérif audio post-téléchargement
    if require_audio:
        has = has_audio_stream(out_path)
        if has is False:
            try:
                out_path.unlink(missing_ok=True)
            except Exception:
                pass
            return (False, "Fichier sans piste audio (suppression)")
        if has is None and verbose:
            return (True, "Téléchargé (audio non vérifiable)")
    return (True, "Téléchargé")
