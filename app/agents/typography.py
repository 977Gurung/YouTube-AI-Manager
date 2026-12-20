"""Font pack for the story beats (v1.5): display, serif, mono and handwritten faces, all free licences
(SIL Open Font License; Permanent Marker: Apache 2.0). `./ytm.sh fetch-fonts` downloads the missing ones into
assets/fonts; the upgrade does it too. A face that is missing falls back to Anton, then to the caption font,
so videos never fail over fonts."""
from __future__ import annotations

import logging
from pathlib import Path

from ..config import resolve_path, settings

log = logging.getLogger("ytm.fonts")
BASE = "https://github.com/google/fonts/raw/main/"

# key: (family name as libass sees it, file, path in the Google Fonts repository, bold flag for \b)
FONTS = {
    "anton":   ("Anton", "Anton-Regular.ttf", "ofl/anton/Anton-Regular.ttf", 0),
    "bebas":   ("Bebas Neue", "BebasNeue-Regular.ttf", "ofl/bebasneue/BebasNeue-Regular.ttf", 0),
    "archivo": ("Archivo Black", "ArchivoBlack-Regular.ttf", "ofl/archivoblack/ArchivoBlack-Regular.ttf", 0),
    "serif":   ("DM Serif Display", "DMSerifDisplay-Regular.ttf", "ofl/dmserifdisplay/DMSerifDisplay-Regular.ttf", 0),
    "serif_i": ("DM Serif Display", "DMSerifDisplay-Italic.ttf", "ofl/dmserifdisplay/DMSerifDisplay-Italic.ttf", 0),
    "mono":    ("Space Mono", "SpaceMono-Bold.ttf", "ofl/spacemono/SpaceMono-Bold.ttf", 1),
    "tech":    ("Russo One", "RussoOne-Regular.ttf", "ofl/russoone/RussoOne-Regular.ttf", 0),
    "sign":    ("Bungee", "Bungee-Regular.ttf", "ofl/bungee/Bungee-Regular.ttf", 0),
    "marker":  ("Permanent Marker", "PermanentMarker-Regular.ttf", "apache/permanentmarker/PermanentMarker-Regular.ttf", 0),
}


def font_dir() -> Path:
    return resolve_path(settings.get("video.story.font_dir", "./assets/fonts"))


def available() -> dict[str, Path]:
    d = font_dir()
    return {k: d / f[1] for k, f in FONTS.items() if (d / f[1]).is_file() and (d / f[1]).stat().st_size > 10000}


def fetch(timeout: int = 30) -> dict:
    """Download missing fonts. Returns {"have": [...], "downloaded": [...], "failed": [...]}."""
    import requests
    d = font_dir()
    d.mkdir(parents=True, exist_ok=True)
    have, got, failed = [], [], []
    for key, (_fam, file, repo_path, _b) in FONTS.items():
        dst = d / file
        if dst.is_file() and dst.stat().st_size > 10000:
            have.append(key)
            continue
        try:
            r = requests.get(BASE + repo_path, timeout=timeout, headers={"User-Agent": "YouTube-AI-Manager"})
            r.raise_for_status()
            if not r.content.startswith((b"\x00\x01\x00\x00", b"true", b"OTTO")) or len(r.content) < 10000:
                raise ValueError("not a font file")
            tmp = dst.with_suffix(".part")
            tmp.write_bytes(r.content)
            tmp.replace(dst)
            got.append(key)
        except Exception as e:  # noqa: BLE001
            failed.append(f"{key}: {str(e)[:80]}")
    return {"have": have, "downloaded": got, "failed": failed}


class FontPack:
    """Resolves a face key to (family, path, bold) with fallbacks; remembers which files a video needs."""

    def __init__(self, display: tuple[str, str | None], label: tuple[str, str | None]):
        self.files = available()
        self.display = display          # (family, path) used before v1.5 - Anton when installed
        self.label = label
        self.used: set[Path] = set()

    def get(self, key: str) -> tuple[str, str | None, int]:
        if key == "label":
            return self.label[0], self.label[1], 1
        if key in self.files:
            fam, _file, _p, bold = FONTS[key]
            self.used.add(self.files[key])
            return fam, str(self.files[key]), bold
        if key not in ("anton", "display") and "anton" in self.files:
            return self.get("anton")
        return self.display[0], self.display[1], 0

    def tag(self, key: str) -> str:
        fam, _p, bold = self.get(key)
        return f"\\fn{fam}\\b{bold}"
