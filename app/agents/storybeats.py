"""Story beats: cinematic motion-graphic text that follows the story, on top of the running captions.

The AI (or, without it, simple rules) picks the key moments of the narration and what to show:
  title    - a film-trailer title: blur-in, letter spacing settling, light sweep, accent line (+ letterbox in 16:9)
  stat     - a number that counts up to the spoken figure, with a label ("4.5M" -> "PASSWORDS LEAKED")
  quote    - a quote card whose words appear in time with the voice
  alert    - a security warning: red banner, glitch, shake, blinking WARNING label
  chapter  - long videos: chapter number + title wiping in at each new chapter (from the script, no AI needed)
Each beat is anchored to the exact spoken words (faster-whisper timings), the picture is dimmed a little behind
it and the word captions step aside while it plays. Numbers are never invented: a stat must be in the narration.
Output: extra styles + events merged into captions.ass (burned in by the video agent) and beats.json."""
from __future__ import annotations

import difflib
import json
import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from .. import llm
from ..config import resolve_path, settings
from ..util import clean_spoken, hex_to_ass, ts_ass

log = logging.getLogger("ytm.story")

TYPES = ("title", "stat", "quote", "alert", "chapter", "keyword", "list", "versus", "lower_third")
# v1.5: each beat type has several looks ("styles"); a video rotates through them so no two look alike
VARIANTS = {"title": ["trailer", "slam", "decode", "marker", "split"], "stat": ["counter", "bar"],
            "quote": ["card", "editorial"], "alert": ["banner", "terminal"], "chapter": ["wipe"],
            "keyword": ["echo"], "list": ["steps"], "versus": ["split"], "lower_third": ["bar"]}
THEMES = {"auto": {},
          "cinematic": {"title": ["trailer", "split", "slam"], "quote": ["editorial", "card"], "alert": ["banner"]},
          "tech": {"title": ["decode", "slam", "split", "trailer"], "alert": ["terminal", "banner"], "quote": ["card", "editorial"]},
          "bold": {"title": ["slam", "marker", "split"], "quote": ["card"], "alert": ["banner"]},
          "editorial": {"title": ["trailer", "marker"], "quote": ["editorial"], "alert": ["banner"]},
          "classic": {"title": ["trailer"], "stat": ["counter"], "quote": ["card"], "alert": ["banner"]}}
GREEN, CYAN = "#3DDC84", "#4FD1E0"
END_CARD = {"short": 2.6, "long": 6.0}       # seconds of "SUBSCRIBE" at the end
RED, YELLOW, WHITE, BLACK = "#E5243B", "#FFD400", "#FFFFFF", "#000000"


# ----------------------------------------------------------------------------------------- config
def config(channel_cfg: dict | None, fmt: str) -> dict:
    base = dict(settings.get("video.story", {}) or {})
    ch = (channel_cfg or {}).get("story")
    if ch is False:
        base["enabled"] = False
    elif isinstance(ch, dict):
        base.update(ch)
    base.setdefault("enabled", True)
    base.setdefault("types", list(TYPES))
    if fmt not in (base.get("formats") or ["short", "long"]):
        base["enabled"] = False
    return base


# ----------------------------------------------------------------------------------------- helpers
def _norm(w: str) -> str:
    return re.sub(r"[^0-9a-z%$]+", "", w.lower())


def align(anchor: str, words: list[dict], min_ratio: float = 0.6) -> tuple[int, int] | None:
    """Find the anchor phrase in the spoken words. Returns (first, last) word index or None."""
    a = [t for t in (_norm(x) for x in anchor.split()) if t]
    if not a or not words:
        return None
    w = [_norm(x["word"]) for x in words]
    aset, best, best_ratio = set(a), None, 0.0
    span = len(a) + 2
    for i, t in enumerate(w):
        if t not in aset:
            continue
        window = w[i:i + span]
        blocks = [b for b in difflib.SequenceMatcher(None, a, window, autojunk=False).get_matching_blocks() if b.size]
        ratio = sum(b.size for b in blocks) / len(a)
        if ratio > best_ratio + 1e-9:
            best_ratio = ratio
            best = (i + blocks[0].b, i + blocks[-1].b + blocks[-1].size - 1)
        if ratio >= 0.999:
            break
    return best if best and best_ratio >= min_ratio else None


_NUM = re.compile(r"^(?P<pre>[^\d]*?)(?P<num>\d[\d,]*(?:\.\d+)?)(?P<suf>.*)$")


def parse_value(value: str) -> tuple[str, float, str, int, bool] | None:
    """'$4.5M' -> ('$', 4.5, 'M', 1, False); '1,200' -> ('', 1200, '', 0, True)."""
    m = _NUM.match(str(value or "").strip())
    if not m:
        return None
    num = m.group("num")
    decimals = len(num.split(".")[1]) if "." in num else 0
    try:
        return m.group("pre").strip(), float(num.replace(",", "")), m.group("suf").strip(), decimals, "," in num
    except ValueError:
        return None


def fmt_value(pre: str, x: float, suf: str, decimals: int, commas: bool) -> str:
    s = f"{x:,.{decimals}f}" if commas else f"{x:.{decimals}f}"
    sep = " " if suf and suf[0].isalpha() and len(suf) > 2 else ""
    return f"{pre}{s}{sep}{suf}".strip()


UNITS = {"percent": "%", "thousand": "K", "million": "M", "millions": "M", "billion": "B", "billions": "B", "trillion": "T"}


def short_units(value: str) -> str:
    """'4.5 million' -> '4.5M', '81 percent' -> '81%'."""
    v = value.strip()
    for word, sym in UNITS.items():
        v = re.sub(rf"\s*\b{word}\b", sym, v, flags=re.I)
    return v


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _esc(s: str) -> str:
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


@lru_cache(maxsize=16)
def _font_file(family: str) -> str | None:
    if family and Path(family).is_file():
        return family
    if shutil.which("fc-match"):
        try:
            out = subprocess.run(["fc-match", "-f", "%{file}", family], capture_output=True, text=True, timeout=10).stdout.strip()
            return out or None
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def _win_ratio(path: str) -> float | None:
    """em size per ASS font size. libass sizes fonts by the OS/2 win ascent + descent, so read them from the file."""
    import struct
    try:
        data = Path(path).read_bytes()
        n = struct.unpack(">H", data[4:6])[0]
        tables = {data[12 + 16 * i:16 + 16 * i]: struct.unpack(">I", data[20 + 16 * i:24 + 16 * i])[0] for i in range(n)}
        upm = struct.unpack(">H", data[tables[b"head"] + 18:tables[b"head"] + 20])[0]
        os2 = tables[b"OS/2"]
        win_a, win_d = struct.unpack(">HH", data[os2 + 74:os2 + 78])
        return upm / (win_a + win_d) if win_a + win_d else None
    except (OSError, KeyError, struct.error, IndexError):
        return None


@lru_cache(maxsize=64)
def _metrics(path: str | None):
    if not path:
        return None
    try:
        from PIL import ImageFont
        f = ImageFont.truetype(path, 100)
        ratio = _win_ratio(path)
        if ratio is None:
            asc, desc = f.getmetrics()
            ratio = 100.0 / (asc + desc)
        return f, ratio
    except Exception:  # noqa: BLE001 - fall back to an estimate
        return None


def text_width(text: str, fs: float, font_path: str | None, spacing: float = 0.0) -> float:
    """Width of one line as libass draws it (ASS font size = ascent + descent, not the em size)."""
    m = _metrics(font_path)
    if m:
        f, ratio = m
        w = f.getlength(text) * fs * ratio / 100.0           # getlength is at a 100 px em
    else:
        w = len(text) * fs * 0.5
    return w + spacing * max(0, len(text) - 1)


def fit(text: str, base: float, max_w: float, font_path: str | None, spacing: float = 0.0,
        max_lines: int = 2) -> tuple[list[str], float]:
    """Lines and font size so the text fits max_w: fewest lines that keep the size near `base`."""
    words = text.split() or [""]
    best = None
    for n in range(1, min(max_lines, len(words)) + 1):
        lines = _balance(words, n)
        widest = max(text_width(l, base, font_path, spacing) for l in lines) or 1.0
        fs = min(base, base * max_w / widest)
        if best is None or fs > best[1] * 1.06:          # an extra line only when it buys real size
            best = (lines, fs)
        if fs >= base * 0.99:
            break
    return best


def _balance(words: list[str], n: int) -> list[str]:
    """Split words into n lines with the shortest possible longest line."""
    if n <= 1 or len(words) <= 1:
        return [" ".join(words)]
    from itertools import combinations
    n = min(n, len(words))
    best, best_len = None, 1e9
    for cuts in combinations(range(1, len(words)), n - 1):
        edges = (0, *cuts, len(words))
        lines = [" ".join(words[edges[k]:edges[k + 1]]) for k in range(n)]
        longest = max(len(l) for l in lines)
        if longest < best_len:
            best, best_len = lines, longest
    return best


# ----------------------------------------------------------------------------------------- planning
SYSTEM = ("You are the motion-graphics editor of a YouTube channel. You decide which moments of a narration "
          "deserve an animated on-screen graphic that tells the story, and you return JSON only.")


def _prompt(narration: str, title: str, fmt: str, n: int, types: list[str]) -> str:
    kinds = {
        "title": 'title - a cinematic headline for a turning point or the hook. "text": max 5 words.',
        "stat": 'stat - a number that is SPOKEN in the narration. "value": the number exactly as spoken, digits only plus '
                'symbols/units (e.g. "4.5M", "81%", "$3B", "2,000"). "text": what it counts, max 4 words.',
        "quote": 'quote - a short powerful sentence worth reading on screen. "anchor" = the exact words, 5-14 words. "text": same words.',
        "alert": 'alert - a warning or a danger the viewer must notice (scam, attack, mistake to avoid). "text": max 5 words.',
        "keyword": 'keyword - one or two punchy words that sum up a moment ("HACKED", "GAME OVER"). "text": 1-2 words.',
        "list": 'list - when the narration lists steps, tips or reasons. "text": short heading (max 4 words), '
                '"items": 2-4 items of max 5 words each, taken from what is said.',
        "versus": 'versus - when two things are compared or contrasted. "left" and "right": max 3 words each, both said in the narration.',
        "lower_third": 'lower_third - names a source, place, product or role the narration mentions. "label": 1-2 words '
                       '(SOURCE, LOCATION, TOOL, WHO), "text": max 6 words, as said.',
    }
    allowed = "\n".join(f"- {kinds[t]}" for t in types if t in kinds)
    first = 'The first beat must be a "title" on the hook (the first sentence).' if fmt == "short" and "title" in types else ""
    return f"""Video: "{title}" ({'YouTube Short' if fmt == 'short' else 'long-form video'}).

Narration:
\"\"\"{narration}\"\"\"

Pick up to {n} story beats, spread across the whole narration, in the order they are spoken. Types:
{allowed}
"anchor": 3-8 consecutive words COPIED EXACTLY from the narration, where the graphic should appear.
Never invent numbers or facts. Use a stat only if that number is in the narration. {first}
Mix different types; do not use the same type twice in a row.
Return JSON: {{"beats": [{{"type": "{'|'.join(t for t in types if t in kinds)}", "anchor": "...", "text": "...", "value": "stat only",
  "items": ["list only"], "left": "versus only", "right": "versus only", "label": "lower_third only"}}]}}"""


ALERT_WORDS = {"warning", "never", "danger", "dangerous", "scam", "scams", "hack", "hacked", "hackers", "attack", "attackers",
               "breach", "leaked", "stolen", "steal", "phishing", "ransomware", "malware", "fake", "risk", "careful", "don't", "stop"}
_SPOKEN_NUM = re.compile(r"(?<![\w.])([$€£]?\d[\d,]*(?:\.\d+)?\s?(?:%|percent|k|m|b|million|billion|thousand|trillion)?)(?![\w])", re.I)


def heuristic(sections: list[dict], title: str, fmt: str, types: list[str]) -> list[dict]:
    """No AI available: a title on the hook, spoken numbers as stats, warning sentences as alerts."""
    beats: list[dict] = []
    text = " ".join(s["text"] for s in sections)
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    if "title" in types and sentences:
        hook = sentences[0]
        beats.append({"type": "title", "anchor": " ".join(hook.split()[:6]),
                      "text": " ".join((title or hook).split()[:5])})
    for s in sentences[1:]:
        ws = s.split()
        if "stat" in types:
            m = _SPOKEN_NUM.search(s)
            if m and len(_digits(m.group(1))) and not re.fullmatch(r"(19|20)\d\d", m.group(1).strip()):
                after = s[m.end():].split()
                label = " ".join(re.sub(r"[^\w'-]", "", w) for w in after[:3]).strip()
                val = re.sub(r"\s?percent", "%", m.group(1).strip(), flags=re.I)
                before = s[:m.start()].split()[-3:]
                beats.append({"type": "stat", "anchor": " ".join(before + [m.group(1)] + after[:2]),
                              "value": val, "text": label or "AND COUNTING"})
                continue
        if "alert" in types and {_norm(w) for w in ws} & {_norm(x) for x in ALERT_WORDS} and len(ws) >= 4:
            beats.append({"type": "alert", "anchor": " ".join(ws[:6]), "text": " ".join(ws[:5])})
    return beats


def chapters(sections: list[dict], timings: list[dict]) -> list[dict]:
    out, last = [], None
    for s, t in zip(sections, timings or []):
        ch = s.get("chapter")
        if ch and ch != last and str(ch).lower() not in ("intro", "outro"):
            out.append({"type": "chapter", "text": str(ch), "start": float(t["start"]) + 0.15, "number": len(out) + 1})
        last = ch
    return out


def plan(v: dict, words: list[dict], scfg: dict, duration: float) -> list[dict]:
    fmt = v["format"]
    sections = (v.get("script") or {}).get("sections") or []
    types = [t for t in scfg.get("types", TYPES) if t in TYPES]
    per = float(scfg.get("short_every_sec" if fmt == "short" else "long_every_sec", 10 if fmt == "short" else 45))
    cap = int(scfg.get("max_short" if fmt == "short" else "max_long", 6 if fmt == "short" else 14))
    n = max(1, min(cap, int(duration / per) + 1))
    title = v.get("title") or v.get("topic") or ""
    raw, source = [], "rules"
    if scfg.get("use_llm", True):
        narration = " ".join(s["text"] for s in sections)
        try:
            data = llm.chat_json(SYSTEM, _prompt(narration[:9000], title, fmt, n, [t for t in types if t != "chapter"]), temperature=0.4)
            raw = [b for b in data.get("beats") or [] if isinstance(b, dict)]
            source = "ai"
        except Exception as e:  # noqa: BLE001 - beats are decoration: fall back to rules
            log.warning("story beat planning by the AI failed (%s) - using simple rules", str(e)[:200])
    if not raw:
        raw, source = heuristic(sections, title, fmt, types), "rules"
    beats = validate(raw, words, types, fmt)
    if "chapter" in types and fmt == "long":
        beats += chapters(sections, v.get("timings") or [])
    beats = schedule(beats, fmt, duration, scfg, n)
    for b in beats:
        b["source"] = "script" if b["type"] == "chapter" else source
    return beats


def validate(raw: list[dict], words: list[dict], types: list[str], fmt: str) -> list[dict]:
    out = []
    for b in raw:
        kind = str(b.get("type", "")).lower().strip()
        if kind not in types or kind == "chapter":
            continue
        anchor = clean_spoken(str(b.get("anchor") or b.get("text") or ""))
        pos = align(anchor, words)
        if not pos:
            log.info("story beat dropped (anchor not in the voice-over): %s", anchor[:60])
            continue
        i, j = pos
        text = clean_spoken(str(b.get("text") or "")).strip(" \"'“”")
        beat = {"type": kind, "start": max(0.0, words[i]["start"] - 0.08), "anchor_end": words[j]["end"], "i": i, "j": j}
        if kind == "stat":
            value = str(b.get("value") or "").strip()
            pv = parse_value(value)
            near = " ".join(w["word"] for w in words[max(0, i - 6):j + 8])
            spoken = re.sub(r"(?<=\d),(?=\d{3})", "", near)
            if not pv or not _digits(value) or _digits(value) not in _digits(spoken):
                log.info("story stat dropped (number not spoken): %s", value)
                continue
            beat["value"] = short_units(value)[:14]
            beat["text"] = " ".join(text.split()[:4]).upper() or ""
        elif kind == "quote":
            spoken = [w["word"] for w in words[i:j + 1]]
            if len(spoken) < 3:
                continue
            beat["words"] = [{"w": w["word"], "t": w["start"]} for w in words[i:min(j + 1, i + 16)]]
            beat["text"] = " ".join(spoken[:16])
        elif kind == "keyword":
            beat["text"] = " ".join((text or anchor).split()[:2]).upper()[:16]
        elif kind in ("list", "versus", "lower_third"):
            near = {_norm(w["word"]) for w in words[max(0, i - 40):j + 60]}
            spoken = lambda t: _said(t, near)  # noqa: E731
            if kind == "list":
                items = [" ".join(clean_spoken(str(x)).split()[:5]) for x in (b.get("items") or []) if str(x).strip()]
                items = [x for x in items if spoken(x)][:4]
                if len(items) < 2:
                    log.info("story list dropped (items not in the narration)")
                    continue
                beat["items"] = [x.upper() for x in items]
                beat["text"] = " ".join(text.split()[:4]).upper()
            elif kind == "versus":
                left, right = (" ".join(clean_spoken(str(b.get(k) or "")).split()[:3]) for k in ("left", "right"))
                if not (left and right and spoken(left) and spoken(right)):
                    log.info("story versus dropped (sides not in the narration)")
                    continue
                beat["left"], beat["right"] = left.upper(), right.upper()
                beat["text"] = f"{beat['left']} VS {beat['right']}"
            else:
                if not (text and spoken(text)):
                    log.info("story lower third dropped (not in the narration): %s", text[:40])
                    continue
                beat["text"] = " ".join(text.split()[:6]).upper()
                beat["label"] = " ".join(clean_spoken(str(b.get("label") or "")).split()[:2]).upper() or "NOTE"
        else:
            text = text or anchor
            beat["text"] = " ".join(text.split()[:6]).upper()
        if beat["text"] or kind == "stat":
            out.append(beat)
    return out


DUR = {"short": {"title": 2.3, "stat": 2.6, "quote": 1.2, "alert": 2.4, "chapter": 3.0,
                 "keyword": 1.7, "list": 1.6, "versus": 2.8, "lower_third": 3.0},
       "long": {"title": 3.0, "stat": 3.2, "quote": 1.5, "alert": 3.0, "chapter": 3.4,
                "keyword": 2.2, "list": 2.0, "versus": 3.4, "lower_third": 3.6}}
PRIORITY = {"chapter": 0, "stat": 2, "list": 2, "versus": 3, "alert": 3, "keyword": 4, "quote": 4, "lower_third": 5, "title": 5}


def _said(text: str, near: set[str]) -> bool:
    """At least half of the words that carry meaning (longer than 3 letters) were spoken nearby."""
    content = [t for t in (_norm(x) for x in text.split()) if len(t) > 3] or [t for t in (_norm(x) for x in text.split()) if t]
    return bool(content) and sum(1 for t in content if t in near) >= max(1, (len(content) + 1) // 2)


def assign_styles(beats: list[dict], scfg: dict, seed: int = 0) -> None:
    """Pick a look per beat: the theme's pool for that type (or every look), rotating so consecutive beats differ."""
    theme = THEMES.get(str(scfg.get("theme", "auto")).lower(), {})
    custom = scfg.get("styles") if isinstance(scfg.get("styles"), dict) else {}
    turn: dict[str, int] = {}
    last = None
    for b in beats:
        pool = [x for x in (custom.get(b["type"]) or theme.get(b["type"]) or VARIANTS.get(b["type"], ["default"]))
                if x in VARIANTS.get(b["type"], [])] or VARIANTS.get(b["type"], ["default"])[:1]
        if b["type"] == "stat" and not _is_pct(b.get("value", "")):
            pool = [x for x in pool if x != "bar"] or ["counter"]
        k = turn.get(b["type"], seed % max(1, len(pool)))
        style = pool[k % len(pool)]
        if style == last and len(pool) > 1:
            k += 1
            style = pool[k % len(pool)]
        turn[b["type"]] = k + 1
        b["style"] = last = style


def _is_pct(value: str) -> bool:
    pv = parse_value(value)
    return bool(pv) and pv[2] == "%" and 0 < pv[1] <= 100


def schedule(beats: list[dict], fmt: str, duration: float, scfg: dict, n: int) -> list[dict]:
    """Durations, minimum spacing and a cap on how many: chapters first, the opening title, then the rest."""
    gap = float(scfg.get("short_min_gap_sec" if fmt == "short" else "long_min_gap_sec", 4.0 if fmt == "short" else 15.0))
    for b in beats:
        d = DUR[fmt][b["type"]]
        if b["type"] == "quote":
            d = min(6.5, max(2.6, b["anchor_end"] - b["start"] + d))
        elif b["type"] == "list":
            d = min(5.8, d + 0.85 * len(b.get("items") or []))
        b["duration"] = d
    beats.sort(key=lambda b: b["start"])
    opening = next((b for b in beats if b["type"] == "title" and b["start"] < 3.0), None)
    ranked = sorted(beats, key=lambda b: (0 if b is opening else 1 + PRIORITY[b["type"]], b["start"]))
    kept: list[dict] = []
    n_chapters = sum(1 for b in beats if b["type"] == "chapter")
    for b in ranked:
        if len(kept) >= n + n_chapters:
            break
        need = 1.0 if b["type"] == "chapter" else gap
        if all(abs(b["start"] - k["start"]) >= (1.0 + k["duration"] if "chapter" in (b["type"], k["type"]) else need)
               for k in kept) and b["start"] < duration - 1.2:
            kept.append(b)
    kept.sort(key=lambda b: b["start"])
    for a, b in zip(kept, kept[1:]):
        a["duration"] = min(a["duration"], max(1.2, b["start"] - a["start"] - 0.25))
    for b in kept:
        b["duration"] = round(min(b["duration"], max(0.8, duration - 0.3 - b["start"])), 2)
        b["start"] = round(b["start"], 2)
        b["end"] = round(b["start"] + b["duration"], 2)
    return kept


# ----------------------------------------------------------------------------------------- rendering
class Canvas:
    def __init__(self, w: int, h: int, brand: str, fmt: str, display_font: str, label_font: str,
                 display_path: str | None, label_path: str | None, pack=None):
        from .typography import FontPack
        self.pack = pack or FontPack((display_font, display_path), (label_font, label_path))
        self.w, self.h, self.fmt = w, h, fmt
        self.short = fmt == "short"
        self.brand = brand
        self.dfont, self.lfont = display_font, label_font
        self.dpath, self.lpath = display_path, label_path
        self.events: list[str] = []
        self.unit = min(w, h)                    # 1080 for both formats
        self.cx = w // 2
        self.cy = int(h * (0.40 if self.short else 0.46))
        self.maxw = w * (0.86 if self.short else 0.74)

    def ev(self, layer: int, t0: float, t1: float, style: str, text: str) -> None:
        if t1 - t0 >= 0.02:
            self.events.append(f"Dialogue: {layer},{ts_ass(t0)},{ts_ass(t1)},{style},,0,0,0,,{text}")

    @staticmethod
    def c(hex_: str) -> str:
        return hex_to_ass(hex_)[:2] + hex_to_ass(hex_)[4:] + "&"       # &HBBGGRR&

    def rect(self, x: float, y: float, w: float, h: float) -> str:
        return f"m 0 0 l {w:.0f} 0 {w:.0f} {h:.0f} 0 {h:.0f}"

    def scrim(self, t0: float, t1: float, strength: str = "&H78&") -> None:
        ms = int((t1 - t0) * 1000)
        self.ev(5, t0, t1, "BeatBox", f"{{\\an7\\pos(0,0)\\1c&H000000&\\bord0\\shad0\\alpha&HFF&\\t(0,260,\\alpha{strength})"
                                      f"\\t({ms - 300},{ms},\\alpha&HFF&)\\p1}}{self.rect(0, 0, self.w, self.h)}")

    # -------------------------------------------------------------- title
    def title(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.24 if self.short else 0.18)
        track = base * 0.04
        lines, fs = fit(b["text"], base, self.maxw, self.dpath, track, max_lines=3 if self.short else 2)
        text = "\\N".join(_esc(l) for l in lines)
        widest = max(text_width(l, fs, self.dpath, track) for l in lines)
        block_h = fs * 1.02 * len(lines)
        self.scrim(t0, t1)
        if not self.short:                                    # letterbox bars slide in
            bh = int(self.h * 0.085)
            for y0, y1 in ((-bh, 0), (self.h, self.h - bh)):
                self.ev(6, t0, t1, "BeatBox", f"{{\\an7\\1c&H000000&\\bord0\\shad0\\move(0,{y0},0,{y1},0,380)"
                                              f"\\t({ms - 320},{ms},\\alpha&HFF&)\\p1}}{self.rect(0, 0, self.w, bh)}")
        pos = f"\\an5\\pos({self.cx},{self.cy})"
        fade = f"\\t({ms - 360},{ms},1.6,\\blur10\\alpha&HFF&\\fscx108\\fscy108)"
        # brand-colour glow behind
        self.ev(9, t0, t1, "Beat", f"{{{pos}\\fs{fs:.0f}\\fsp{track * 6:.1f}\\1c{self.c(self.brand)}\\3c{self.c(self.brand)}\\bord{fs * 0.07:.0f}"
                                   f"\\blur{fs * 0.28:.0f}\\alpha&HFF&\\t(80,600,0.6,\\alpha&H90&\\fsp{track:.1f})"
                                   f"\\t(600,{ms - 360},\\fscx104\\fscy104){fade}}}{text}")
        # main text: blur-in, letter spacing settles, slow push-in
        self.ev(10, t0, t1, "Beat", f"{{{pos}\\fs{fs:.0f}\\fsp{track * 6:.1f}\\blur14\\alpha&HFF&\\fscx116\\fscy116"
                                    f"\\t(0,520,0.55,\\blur0\\alpha&H00&\\fscx100\\fscy100\\fsp{track:.1f})"
                                    f"\\t(520,{ms - 360},\\fscx104\\fscy104){fade}}}{text}")
        # a band of brand colour sweeps across the letters
        x0, x1 = self.cx - widest / 2 - 40, self.cx + widest / 2 + 40
        y0, y1 = self.cy - block_h / 2 - 20, self.cy + block_h / 2 + 20
        band = max(40, fs * 0.7)
        self.ev(11, t0 + 0.55, min(t1, t0 + 1.6), "Beat",
                f"{{{pos}\\fs{fs:.0f}\\fsp{track:.1f}\\1c{self.c(self.brand)}\\bord0\\shad0\\blur1"
                f"\\clip({x0 - band:.0f},{y0:.0f},{x0:.0f},{y1:.0f})\\t(0,900,0.8,\\clip({x1:.0f},{y0:.0f},{x1 + band:.0f},{y1:.0f}))}}{text}")
        # accent line grows from the centre
        lw, lh = widest * 0.42, max(6, fs * 0.06)
        self.ev(10, t0 + 0.25, t1, "BeatBox", f"{{\\an5\\pos({self.cx},{self.cy + block_h / 2 + fs * 0.32:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0"
                                              f"\\fscx0\\t(0,520,0.5,\\fscx100)\\t({ms - 610},{ms - 250},\\alpha&HFF&)\\p1}}{self.rect(0, 0, lw, lh)}")

    # -------------------------------------------------------------- stat
    def stat(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        pv = parse_value(b["value"])
        pre, target, suf, dec, commas = pv
        final = fmt_value(pre, target, suf, dec, commas)
        base = self.unit * (0.36 if self.short else 0.34)
        _, fs = fit(final, base, self.maxw, self.dpath, max_lines=1)
        cy = self.cy - fs * 0.18
        self.scrim(t0, t1, "&H68&")
        count_s, steps = 0.95, 16
        for k in range(steps):                                # the counter: one frame-like event per step
            p = (k + 1) / steps
            x = target * (1 - (1 - p) ** 3)                   # ease-out
            s0, s1 = t0 + count_s * k / steps, t0 + count_s * (k + 1) / steps
            intro = "\\alpha&HFF&\\t(0,120,\\alpha&H00&)" if k == 0 else ""
            self.ev(10, s0, s1, "Beat", f"{{\\an5\\pos({self.cx},{cy:.0f})\\fs{fs:.0f}\\1c{self.c(self.brand)}\\blur{2 if k < steps - 2 else 0}{intro}}}"
                                        f"{_esc(fmt_value(pre, x, suf, dec, commas))}")
        hold = ms - int(count_s * 1000)
        self.ev(10, t0 + count_s, t1, "Beat", f"{{\\an5\\pos({self.cx},{cy:.0f})\\fs{fs:.0f}\\1c{self.c(self.brand)}\\fscx114\\fscy114"
                                              f"\\t(0,220,0.6,\\fscx100\\fscy100)\\t({hold - 320},{hold},\\alpha&HFF&\\blur8)}}{_esc(final)}")
        # a flash ring behind the number when the count lands
        self.ev(9, t0 + count_s, t0 + count_s + 0.5, "Beat", f"{{\\an5\\pos({self.cx},{cy:.0f})\\fs{fs:.0f}\\1c&HFFFFFF&\\3c{self.c(self.brand)}"
                                                            f"\\bord{fs * 0.05:.0f}\\shad0\\blur{fs * 0.15:.0f}\\alpha&H40&\\t(0,500,\\fscx135\\fscy135\\alpha&HFF&)}}{_esc(final)}")
        if b.get("text"):
            lfs = self.unit * (0.085 if self.short else 0.06)
            lines, lfs = fit(b["text"], lfs, self.maxw, self.lpath, lfs * 0.06, max_lines=2)
            ly = cy + fs * 0.62 + lfs * 0.6
            self.ev(10, t0 + 0.25, t1, "BeatLabel", f"{{\\an8\\move({self.cx},{ly + 30:.0f},{self.cx},{ly:.0f},0,420)\\fs{lfs:.0f}\\fsp{lfs * 0.06:.1f}"
                                                    f"\\alpha&HFF&\\t(0,380,\\alpha&H00&)\\t({ms - 600},{ms - 250},\\alpha&HFF&)}}"
                                                    + "\\N".join(_esc(l) for l in lines))

    # -------------------------------------------------------------- quote
    def quote(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.12 if self.short else 0.075)
        words = [w["w"] for w in b["words"]]
        lines, fs = fit(" ".join(words), base, self.w * (0.7 if self.short else 0.6), self.lpath, max_lines=4 if self.short else 3)
        widest = max(text_width(l, fs, self.lpath) for l in lines)
        pad, pad_v = fs * 0.85, fs * 0.6
        bw, bh = widest + pad * 2, fs * len(lines) + pad_v * 2
        bx, by = self.cx - bw / 2, self.cy - bh / 2
        self.scrim(t0, t1, "&H90&")
        slide = f"\\move({bx:.0f},{by + 40:.0f},{bx:.0f},{by:.0f},0,380)"
        out = f"\\t({ms - 330},{ms},\\alpha&HFF&)"
        self.ev(8, t0, t1, "BeatBox", f"{{\\an7{slide}\\1c&H120E0B&\\bord0\\shad0\\alpha&HFF&\\t(0,300,\\alpha&H28&){out}\\p1}}{self.rect(0, 0, bw, bh)}")
        self.ev(9, t0, t1, "BeatBox", f"{{\\an7{slide}\\1c{self.c(self.brand)}\\bord0\\shad0\\alpha&HFF&\\t(0,300,\\alpha&H00&){out}"
                                      f"\\p1}}{self.rect(0, 0, max(8, fs * 0.12), bh)}")
        qfs = fs * 3.2
        self.ev(10, t0 + 0.1, t1, "Beat", f"{{\\an7\\pos({bx + pad * 0.35:.0f},{by - qfs * 0.38:.0f})\\fs{qfs:.0f}\\1c{self.c(self.brand)}\\bord0"
                                          f"\\fscx40\\fscy40\\alpha&HFF&\\t(0,300,0.5,\\fscx100\\fscy100\\alpha&H00&){out}}}“")
        # words appear in time with the voice
        times, k = [w["t"] for w in b["words"]], 0
        rows = []
        for line in lines:
            parts = []
            for word in line.split():
                at = int(max(0.0, (times[k] if k < len(times) else times[-1]) - t0) * 1000)
                parts.append(f"{{\\alpha&HFF&\\t({at},{at + 160},\\alpha&H00&){out}}}{_esc(word)}")
                k += 1
            rows.append(" ".join(parts))
        self.ev(10, t0, t1, "BeatLabel", f"{{\\an7\\pos({bx + pad:.0f},{by + pad_v:.0f})\\fs{fs:.0f}\\q2\\bord0\\shad0{out}}}" + "\\N".join(rows))

    # -------------------------------------------------------------- alert
    def alert(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.12 if self.short else 0.1)
        icon = base * 1.25
        lines, fs = fit(b["text"], base, self.maxw - icon * 1.4, self.dpath, max_lines=2)
        widest = max(text_width(l, fs, self.dpath) for l in lines)
        bh = fs * 1.05 * len(lines) + fs * 0.9
        bw = min(self.w * 0.96, widest + icon * 1.4 + fs * 1.4)
        bx, by = self.cx - bw / 2, self.cy - bh / 2
        out = f"\\t({ms - 300},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&H70&")
        # red banner snaps open
        self.ev(8, t0, t1, "BeatBox", f"{{\\an5\\pos({self.cx},{self.cy})\\1c{self.c(RED)}\\bord0\\shad0\\fscx0\\t(0,180,0.5,\\fscx100){out}\\p1}}"
                                      f"{self.rect(0, 0, bw, bh)}")
        # warning triangle with "!"
        ix, iy = bx + fs * 0.55 + icon / 2, self.cy
        tri = f"m {icon / 2:.0f} 0 l {icon:.0f} {icon * 0.88:.0f} 0 {icon * 0.88:.0f}"
        self.ev(9, t0 + 0.12, t1, "BeatBox", f"{{\\an5\\pos({ix:.0f},{iy:.0f})\\1c{self.c(YELLOW)}\\bord0\\shad0\\fscx30\\fscy30"
                                             f"\\t(0,200,0.5,\\fscx100\\fscy100){out}\\p1}}{tri}")
        self.ev(10, t0 + 0.12, t1, "Beat", f"{{\\an5\\pos({ix:.0f},{iy + icon * 0.1:.0f})\\fs{icon * 0.62:.0f}\\1c&H000000&\\bord0\\shad0"
                                           f"\\alpha&HFF&\\t(120,200,\\alpha&H00&){out}}}!")
        tx = ix + icon / 2 + fs * 0.45 + widest / 2
        text = "\\N".join(_esc(l) for l in lines)
        shake = "\\t(0,60,\\frz-2.5)\\t(60,120,\\frz2)\\t(120,180,\\frz-1)\\t(180,240,\\frz0)"
        for dx, col in ((-7, "&HFFFF00&"), (7, "&H0000FF&")):          # chromatic glitch for the first frames
            self.ev(9, t0 + 0.05, t0 + 0.32, "Beat", f"{{\\an5\\pos({tx + dx:.0f},{self.cy:.0f})\\fs{fs:.0f}\\1c{col}\\bord0\\alpha&H50&}}{text}")
        self.ev(10, t0 + 0.05, t1, "Beat", f"{{\\an5\\pos({tx:.0f},{self.cy:.0f})\\fs{fs:.0f}\\1c&HFFFFFF&\\3c&H202020&\\bord{fs * 0.03:.0f}{shake}{out}}}{text}")
        # blinking WARNING label above the banner
        lfs = fs * 0.55
        blink = "".join(f"\\t({a},{a + 1},\\alpha&H{'FF' if k % 2 else '00'}&)" for k, a in enumerate(range(300, 1300, 250)))
        self.ev(10, t0 + 0.1, t1, "BeatLabel", f"{{\\an2\\pos({self.cx},{by - lfs * 0.35:.0f})\\fs{lfs:.0f}\\fsp{lfs * 0.25:.1f}\\1c{self.c(YELLOW)}"
                                               f"{blink}{out}}}WARNING")

    # -------------------------------------------------------------- chapter
    def chapter(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        nfs = self.unit * (0.24 if self.short else 0.24)
        tfs = self.unit * (0.1 if self.short else 0.1)
        x = self.w * (0.08 if not self.short else 0.1)
        y = self.h * (0.72 if not self.short else 0.36)
        lines, tfs = fit(b["text"].upper(), tfs, self.w * 0.7, self.dpath, tfs * 0.04, max_lines=2)
        title_w = max(text_width(l, tfs, self.dpath, tfs * 0.04) for l in lines)
        out = f"\\t({ms - 380},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&HA0&")
        num = f"{b.get('number', 1):02d}"
        self.ev(10, t0, t1, "Beat", f"{{\\an1\\move({x - 40:.0f},{y:.0f},{x:.0f},{y:.0f},0,500)\\fs{nfs:.0f}\\1a&HFF&\\3c{self.c(self.brand)}"
                                    f"\\bord{max(3, nfs * 0.025):.0f}\\shad0\\alpha&HFF&\\t(0,400,\\1a&HFF&\\3a&H00&){out}}}{num}")
        ty = y + tfs * 0.25
        tx = x + text_width(num, nfs, self.dpath) + nfs * 0.18
        rows = "\\N".join(_esc(l) for l in lines)
        bh = tfs * 1.05 * len(lines)
        self.ev(10, t0 + 0.2, t1, "Beat", f"{{\\an1\\pos({tx:.0f},{ty:.0f})\\fs{tfs:.0f}\\fsp{tfs * 0.04:.1f}"
                                          f"\\clip({tx:.0f},{ty - bh - 20:.0f},{tx:.0f},{ty + 20:.0f})"
                                          f"\\t(0,600,0.6,\\clip({tx:.0f},{ty - bh - 20:.0f},{tx + title_w + 30:.0f},{ty + 20:.0f})){out}}}{rows}")
        lfs = tfs * 0.5
        self.ev(10, t0 + 0.35, t1, "BeatLabel", f"{{\\an1\\pos({tx:.0f},{ty - bh - lfs * 0.3:.0f})\\fs{lfs:.0f}\\fsp{lfs * 0.4:.1f}\\1c{self.c(self.brand)}"
                                                f"\\alpha&HFF&\\t(0,300,\\alpha&H00&){out}}}CHAPTER {num}")
        self.ev(10, t0 + 0.3, t1, "BeatBox", f"{{\\an7\\pos({x:.0f},{y + nfs * 0.12:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fscx0"
                                             f"\\t(0,650,0.5,\\fscx100){out}\\p1}}{self.rect(0, 0, tx - x + title_w, max(5, tfs * 0.07))}")

    # ================================================================= v1.5 looks
    DEFAULT_LOOK = {"title": "trailer", "stat": "counter", "quote": "card", "alert": "banner", "chapter": "wipe"}

    def draw(self, b: dict) -> None:
        style = b.get("style") or self.DEFAULT_LOOK.get(b["type"], "")
        if style == self.DEFAULT_LOOK.get(b["type"]):
            getattr(self, b["type"])(b)
        else:
            getattr(self, f"{b['type']}_{style}")(b)

    def face(self, key: str) -> tuple[str, str | None]:
        """ASS tags selecting a font of the pack, and its file (for measuring)."""
        fam, path, bold = self.pack.get(key)
        return f"\\fn{fam}\\b{bold}", path

    @staticmethod
    def circle(r: float) -> str:
        k = 0.5523 * r
        return (f"m {r:.0f} 0 b {r + k:.0f} 0 {2 * r:.0f} {r - k:.0f} {2 * r:.0f} {r:.0f} "
                f"b {2 * r:.0f} {r + k:.0f} {r + k:.0f} {2 * r:.0f} {r:.0f} {2 * r:.0f} "
                f"b {r - k:.0f} {2 * r:.0f} 0 {r + k:.0f} 0 {r:.0f} b 0 {r - k:.0f} {r - k:.0f} 0 {r:.0f} 0")

    def _lines(self, text: str, base: float, key: str, max_w: float, max_lines: int, spacing: float = 0.0):
        tags, path = self.face(key)
        lines, fs = fit(text, base, max_w, path, spacing, max_lines=max_lines)
        return tags, path, lines, fs

    # -------------------------------------------------------------- title: kinetic word slam
    def title_slam(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        tags, path = self.face("archivo")
        base = self.unit * (0.2 if self.short else 0.15)
        words = b["text"].split()
        n = min(len(words), 3 if self.short else 2)
        lines = _balance(words, n)
        sizes = [min(base * 1.3, base * self.maxw / max(1.0, text_width(l, base, path))) for l in lines]
        total = sum(sz * 1.0 for sz in sizes)
        y = self.cy - total / 2
        self.scrim(t0, t1, "&H70&")
        g = 0
        out = f"\\t({ms - 260},{ms},\\alpha&HFF&\\fscx88\\fscy88\\blur6)"
        for k, (line, fs) in enumerate(zip(lines, sizes)):
            yc = y + fs * 0.5
            col = self.c(self.brand) if k % 2 else "&HFFFFFF&"
            lw = text_width(line, fs, path)
            x = self.cx - lw / 2
            for wd in line.split():
                ww = text_width(wd, fs, path)
                at = g * 115
                rot = (-7, 6, -4, 5)[g % 4]
                self.ev(10, t0, t1, "Beat", f"{{\\an5\\pos({x + ww / 2:.0f},{yc:.0f}){tags}\\fs{fs:.0f}\\1c{col}\\bord{fs * 0.025:.0f}"
                                            f"\\shad{fs * 0.05:.0f}\\4c&H000000&\\alpha&HFF&\\fscx175\\fscy175\\frz{rot}"
                                            f"\\t({at},{at + 150},0.5,\\alpha&H00&\\fscx100\\fscy100\\frz0){out}}}{_esc(wd)}")
                x += ww + text_width(" ", fs, path)
                g += 1
            y += fs

    # -------------------------------------------------------------- title: hacker decode
    def title_decode(self, b: dict) -> None:
        import random
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.145 if self.short else 0.1)
        tags, path, lines, fs = self._lines(b["text"], base, "mono", self.maxw, 3)
        text = "\\N".join(_esc(x) for x in lines)
        rnd = random.Random(b["text"])
        chars = "#$%&@01<>/=+*?ABCDEFXZ"
        steps, span = 16, 0.95
        letters = [(li, ci) for li, line in enumerate(lines) for ci, ch in enumerate(line) if ch != " "]
        self.scrim(t0, t1, "&H60&")
        pos = f"\\an5\\pos({self.cx},{self.cy})"
        for k in range(steps):
            done = set(letters[:int(len(letters) * k / steps)])
            rows = []
            for li, line in enumerate(lines):
                row = ""
                for ci, ch in enumerate(line):
                    if ch == " " or (li, ci) in done:
                        row += f"{{\\1c&HFFFFFF&\\alpha&H00&}}{_esc(ch)}"
                    else:
                        row += f"{{\\1c{self.c(CYAN)}\\alpha&H40&}}{rnd.choice(chars)}"
                rows.append(row)
            sa, sb = t0 + span * k / steps, t0 + span * (k + 1) / steps
            self.ev(10, sa, sb, "Beat", f"{{{pos}{tags}\\fs{fs:.0f}\\bord0\\shad0}}" + "\\N".join(rows))
        hold = ms - int(span * 1000)
        self.ev(9, t0 + span, t1, "Beat", f"{{{pos}{tags}\\fs{fs:.0f}\\1c{self.c(CYAN)}\\3c{self.c(CYAN)}\\bord{fs * 0.08:.0f}"
                                          f"\\blur{fs * 0.3:.0f}\\alpha&H70&\\t(0,400,\\alpha&HB0&)\\t({hold - 250},{hold},\\alpha&HFF&)}}{text}")
        self.ev(10, t0 + span, t1, "Beat", f"{{{pos}{tags}\\fs{fs:.0f}\\1c&HFFFFFF&\\bord0\\shad0"
                                           f"\\t({hold - 250},{hold},\\alpha&HFF&)}}{text}")
        widest = max(text_width(l, fs, path) for l in lines)
        bh = fs * 1.05 * len(lines)
        for yy in (self.cy - bh / 2 - fs * 0.35, self.cy + bh / 2 + fs * 0.35):          # HUD rules grow from the centre
            self.ev(10, t0, t1, "BeatBox", f"{{\\an5\\pos({self.cx},{yy:.0f})\\1c{self.c(CYAN)}\\bord0\\shad0\\fscx0"
                                           f"\\t(0,500,0.5,\\fscx100)\\t({ms - 300},{ms},\\fscx0)\\p1}}{self.rect(0, 0, widest + fs, max(3, fs * 0.04))}")
        last_w = text_width(lines[-1], fs, path)
        cx = self.cx + last_w / 2 + fs * 0.35
        cy = self.cy + bh / 2 - fs * 0.55
        blink = "".join(f"\\t({a},{a + 1},\\alpha&H{'FF' if k % 2 else '00'}&)" for k, a in enumerate(range(400, max(500, hold - 300), 260)))
        self.ev(10, t0 + span, t1, "Beat", f"{{\\an5\\pos({cx:.0f},{cy:.0f}){tags}\\fs{fs:.0f}\\1c{self.c(CYAN)}\\bord0{blink}"
                                           f"\\t({hold - 250},{hold},\\alpha&HFF&)}}_")

    # -------------------------------------------------------------- title: highlighter bars
    def title_marker(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.13 if self.short else 0.1)
        tags, path, lines, fs = self._lines(b["text"], base, "archivo", self.maxw * 0.9, 3 if self.short else 2)
        self.scrim(t0, t1, "&H80&")
        lh = fs * 1.22
        y = self.cy - lh * len(lines) / 2 + lh / 2
        for k, line in enumerate(lines):
            lw = text_width(line, fs, path)
            pad = fs * 0.32
            bw, bh = lw + pad * 2, fs * 1.08
            x0, y0 = self.cx - bw / 2, y - bh / 2
            at = k * 150
            self.ev(8, t0, t1, "BeatBox", f"{{\\an7\\pos({x0:.0f},{y0:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fax-0.12"
                                          f"\\clip({x0 - 40:.0f},{y0 - 10:.0f},{x0 - 40:.0f},{y0 + bh + 10:.0f})"
                                          f"\\t({at},{at + 320},0.6,\\clip({x0 - 40:.0f},{y0 - 10:.0f},{x0 + bw + 60:.0f},{y0 + bh + 10:.0f}))"
                                          f"\\t({ms - 320},{ms},\\clip({x0 + bw + 60:.0f},{y0 - 10:.0f},{x0 + bw + 60:.0f},{y0 + bh + 10:.0f}))"
                                          f"\\p1}}{self.rect(0, 0, bw, bh)}")
            self.ev(10, t0, t1, "Beat", f"{{\\an5\\move({self.cx},{y + 18:.0f},{self.cx},{y:.0f},{at + 140},{at + 420}){tags}\\fs{fs:.0f}"
                                        f"\\1c&H111111&\\bord0\\shad0\\fax-0.12\\alpha&HFF&\\t({at + 140},{at + 380},\\alpha&H00&)"
                                        f"\\t({ms - 300},{ms - 120},\\alpha&HFF&)}}{_esc(line)}")
            y += lh

    # -------------------------------------------------------------- title: split halves
    def title_split(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.25 if self.short else 0.19)
        tags, path, lines, fs = self._lines(b["text"], base, "bebas", self.maxw, 2)
        text = "\\N".join(_esc(l) for l in lines)
        widest = max(text_width(l, fs, path) for l in lines)
        bh = fs * 1.0 * len(lines)
        top, mid, bot = self.cy - bh / 2 - 20, self.cy, self.cy + bh / 2 + 20
        self.scrim(t0, t1, "&H6A&")
        enter_end = max(0.5, (t1 - t0) - 0.4)
        far = widest * 0.9 + 200
        for (ya, yb), sign in (((top, mid), -1), ((mid, bot), 1)):
            clip = f"\\clip(0,{ya:.0f},{self.w},{yb:.0f})"
            look = f"{tags}\\fs{fs:.0f}\\1c&HFFFFFF&\\bord0\\shad{fs * 0.04:.0f}\\4c&H000000&{clip}"
            self.ev(10, t0, t0 + enter_end, "Beat", f"{{\\an5\\move({self.cx + sign * far:.0f},{self.cy},{self.cx},{self.cy},0,480){look}}}{text}")
            self.ev(10, t0 + enter_end, t1, "Beat", f"{{\\an5\\move({self.cx},{self.cy},{self.cx - sign * far:.0f},{self.cy},0,380){look}"
                                                     f"\\t(0,380,\\alpha&HFF&)}}{text}")
        self.ev(11, t0 + 0.42, t0 + 1.1, "BeatBox", f"{{\\an5\\pos({self.cx},{mid:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fscx0"
                                                    f"\\t(0,220,\\fscx100)\\t(300,680,\\alpha&HFF&)\\p1}}{self.rect(0, 0, widest + 80, max(4, fs * 0.03))}")

    # -------------------------------------------------------------- keyword: outline to fill with echoes
    def keyword_echo(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        base = self.unit * (0.3 if self.short else 0.22)
        tags, path, lines, fs = self._lines(b["text"], base, "archivo", self.maxw, 2)
        text = "\\N".join(_esc(l) for l in lines)
        pos = f"\\an5\\pos({self.cx},{self.cy})"
        self.scrim(t0, t1, "&H68&")
        for k, sc in enumerate((140, 175, 215)):          # pulse rings of the word
            a = 300 + k * 90
            self.ev(8, t0, t1, "Beat", f"{{{pos}{tags}\\fs{fs:.0f}\\1a&HFF&\\3c{self.c(self.brand)}\\bord{fs * 0.018:.0f}\\shad0"
                                       f"\\alpha&HFF&\\t({a},{a + 1},\\3a&H30&)\\t({a},{a + 650},\\fscx{sc}\\fscy{sc}\\3a&HFF&)}}{text}")
        self.ev(10, t0, t1, "Beat", f"{{{pos}{tags}\\fs{fs:.0f}\\1c&HFFFFFF&\\1a&HFF&\\3c&HFFFFFF&\\bord{fs * 0.03:.0f}"
                                    f"\\shad{fs * 0.07:.0f}\\4c{self.c(self.brand)}\\4a&HFF&\\fscx135\\fscy135"
                                    f"\\t(0,280,0.5,\\fscx100\\fscy100)\\t(330,620,\\1a&H00&\\4a&H00&)"
                                    f"\\t({ms - 280},{ms},\\alpha&HFF&\\fscx80\\fscy80)}}{text}")

    # -------------------------------------------------------------- list: numbered steps
    def list_steps(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        items = b.get("items") or []
        tags, path = self.face("bebas")
        ntags, npath = self.face("anton")
        fs = self.unit * (0.085 if self.short else 0.062)
        r = fs * 0.5
        maxw = self.maxw - r * 2 - fs
        fs = min(fs, min(fs * maxw / max(1.0, text_width(x, fs, path)) for x in items))
        r = fs * 0.5
        row = fs * 1.55
        head = b.get("text") or ""
        hfs = fs * 0.7
        widest = max(text_width(x, fs, path) for x in items)
        bw = widest + r * 2 + fs * 1.6
        bh = row * len(items) + (hfs * 1.6 if head else 0) + fs * 0.6
        bx, by = self.cx - bw / 2, self.cy - bh / 2
        out = f"\\t({ms - 300},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&H80&")
        self.ev(7, t0, t1, "BeatBox", f"{{\\an7\\move({bx - 30:.0f},{by:.0f},{bx:.0f},{by:.0f},0,300)\\1c&H140F0C&\\bord0\\shad0"
                                      f"\\alpha&HFF&\\t(0,260,\\alpha&H38&){out}\\p1}}{self.rect(0, 0, bw, bh)}")
        y = by + fs * 0.5
        if head:
            self.ev(10, t0 + 0.1, t1, "BeatLabel", f"{{\\an7\\pos({bx + fs * 0.6:.0f},{y:.0f}){tags}\\fs{hfs:.0f}\\fsp{hfs * 0.08:.1f}"
                                                   f"\\1c{self.c(self.brand)}\\bord0\\shad0\\alpha&HFF&\\t(0,300,\\alpha&H00&){out}}}{_esc(head)}")
            y += hfs * 1.6
        step = min(0.85, max(0.35, ((t1 - t0) - 1.3) / max(1, len(items))))
        for k, item in enumerate(items):
            at = int((0.35 + k * step) * 1000)
            cy = y + row / 2
            cx = bx + fs * 0.6 + r
            self.ev(9, t0, t1, "BeatBox", f"{{\\an5\\pos({cx:.0f},{cy:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fscx0\\fscy0"
                                          f"\\t({at},{at + 180},0.5,\\fscx118\\fscy118)\\t({at + 180},{at + 300},\\fscx100\\fscy100){out}"
                                          f"\\p1}}{self.circle(r)}")
            self.ev(10, t0, t1, "Beat", f"{{\\an5\\pos({cx:.0f},{cy + r * 0.05:.0f}){ntags}\\fs{fs * 0.72:.0f}\\1c&H111111&\\bord0\\shad0"
                                        f"\\alpha&HFF&\\t({at + 120},{at + 260},\\alpha&H00&){out}}}{k + 1}")
            tx = cx + r + fs * 0.45
            self.ev(10, t0, t1, "Beat", f"{{\\an4\\move({tx + 40:.0f},{cy:.0f},{tx:.0f},{cy:.0f},{at + 80},{at + 380}){tags}\\fs{fs:.0f}"
                                        f"\\1c&HFFFFFF&\\bord0\\shad0\\alpha&HFF&\\t({at + 80},{at + 330},\\alpha&H00&){out}}}{_esc(item)}")
            y += row

    # -------------------------------------------------------------- versus
    def versus_split(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        tags, path = self.face("anton")
        base = self.unit * (0.13 if self.short else 0.1)
        room = self.maxw if self.short else self.w * 0.36
        sides = [b["left"], b["right"]]
        fss = [min(base, base * room / max(1.0, text_width(x, base, path))) for x in sides]
        out = f"\\t({ms - 300},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&H70&")
        if self.short:
            spots = [(self.cx, self.cy - self.unit * 0.24, self.cx, self.cy - self.unit * 0.24 - 300),
                     (self.cx, self.cy + self.unit * 0.24, self.cx, self.cy + self.unit * 0.24 + 300)]
        else:
            spots = [(self.w * 0.27, self.cy, -400, None), (self.w * 0.73, self.cy, self.w + 400, None)]
        for k, (side, fs) in enumerate(zip(sides, fss)):
            x, y, fx, fy = spots[k]
            fx, fy = (fx, y) if fy is None else (fx, fy)
            col = "&HFFFFFF&" if k == 0 else self.c(self.brand)
            at = k * 150
            self.ev(10, t0, t1, "Beat", f"{{\\an5\\move({fx:.0f},{fy:.0f},{x:.0f},{y:.0f},{at},{at + 420}){tags}\\fs{fs:.0f}\\1c{col}"
                                        f"\\bord{fs * 0.03:.0f}\\shad{fs * 0.05:.0f}\\4c&H000000&{out}}}{_esc(side)}")
        rr = self.unit * (0.075 if self.short else 0.06)
        self.ev(11, t0 + 0.45, t1, "BeatBox", f"{{\\an5\\pos({self.cx},{self.cy})\\1c{self.c(RED)}\\bord0\\shad0\\fscx0\\fscy0"
                                              f"\\t(0,200,0.5,\\fscx120\\fscy120)\\t(200,320,\\fscx100\\fscy100){out}\\p1}}{self.circle(rr)}")
        self.ev(12, t0 + 0.45, t1, "Beat", f"{{\\an5\\pos({self.cx},{self.cy}){tags}\\fs{rr * 1.05:.0f}\\1c&HFFFFFF&\\bord0\\shad0"
                                           f"\\frz-14\\fscx0\\fscy0\\t(60,260,0.5,\\fscx100\\fscy100\\frz0){out}}}VS")
        band = max(4, self.unit * 0.006)              # a thin divider through the VS badge
        if self.short:
            line = f"\\an5\\pos({self.cx},{self.cy})\\fscx0\\t(0,420,\\fscx100)"
            shape = self.rect(0, 0, self.w * 0.72, band)
        else:
            line = f"\\an5\\pos({self.cx},{self.cy})\\fscy0\\t(0,420,\\fscy100)"
            shape = self.rect(0, 0, band, self.h * 0.5)
        self.ev(9, t0 + 0.3, t1, "BeatBox", f"{{{line}\\1c{self.c(self.brand)}\\alpha&H50&\\bord0\\shad0{out}\\p1}}{shape}")

    # -------------------------------------------------------------- lower third
    def lower_third_bar(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        tags, path = self.face("archivo")
        ltags, lpath = self.face("bebas")
        fs = self.unit * (0.058 if self.short else 0.045)
        fs = min(fs, fs * (self.w * 0.8) / max(1.0, text_width(b["text"], fs, path)))
        lfs = fs * 0.75
        x = self.w * (0.07 if self.short else 0.06)
        y = self.h * (0.6 if self.short else 0.78)
        tw = text_width(b["text"], fs, path)
        lw = text_width(b["label"], lfs, lpath) + lfs
        bw, bh = tw + fs * 1.2, fs * 1.55
        accent = max(6, fs * 0.16)
        clip_in = (f"\\clip({x:.0f},{y - 200:.0f},{x:.0f},{y + bh + 10:.0f})"
                   f"\\t(0,380,0.6,\\clip({x:.0f},{y - 200:.0f},{x + bw + accent + 20:.0f},{y + bh + 10:.0f}))"
                   f"\\t({ms - 350},{ms},\\clip({x:.0f},{y - 200:.0f},{x:.0f},{y + bh + 10:.0f}))")
        self.ev(8, t0, t1, "BeatBox", f"{{\\an7\\pos({x:.0f},{y:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\p1}}{self.rect(0, 0, accent, bh)}")
        self.ev(8, t0, t1, "BeatBox", f"{{\\an7\\pos({x + accent:.0f},{y:.0f})\\1c&H17110D&\\alpha&H20&\\bord0\\shad0{clip_in}\\p1}}{self.rect(0, 0, bw, bh)}")
        self.ev(9, t0 + 0.15, t1, "BeatBox", f"{{\\an7\\pos({x + accent:.0f},{y - lfs * 1.25:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0{clip_in}"
                                             f"\\p1}}{self.rect(0, 0, lw, lfs * 1.2)}")
        self.ev(10, t0 + 0.15, t1, "BeatLabel", f"{{\\an4\\pos({x + accent + lfs * 0.5:.0f},{y - lfs * 0.62:.0f}){ltags}\\fs{lfs:.0f}"
                                                f"\\fsp{lfs * 0.06:.1f}\\1c&H111111&\\bord0\\shad0{clip_in}}}{_esc(b['label'])}")
        self.ev(10, t0, t1, "Beat", f"{{\\an4\\pos({x + accent + fs * 0.6:.0f},{y + bh / 2:.0f}){tags}\\fs{fs:.0f}\\1c&HFFFFFF&"
                                    f"\\bord0\\shad0{clip_in}}}{_esc(b['text'])}")

    # -------------------------------------------------------------- quote: editorial serif
    def quote_editorial(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        tags, path = self.face("serif_i")
        qtags, _ = self.face("serif")
        base = self.unit * (0.115 if self.short else 0.07)
        words = [w["w"] for w in b["words"]]
        lines, fs = fit(" ".join(words), base, self.w * (0.78 if self.short else 0.66), path, max_lines=5 if self.short else 3)
        widest = max(text_width(l, fs, path) for l in lines)
        lh = fs * 1.12
        bh = lh * len(lines)
        x0, y0 = self.cx - widest / 2, self.cy - bh / 2
        out = f"\\t({ms - 330},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&H88&")
        qfs = fs * 3.4
        self.ev(9, t0, t1, "Beat", f"{{\\an1\\pos({x0 - fs * 0.2:.0f},{y0 + fs * 0.9:.0f}){qtags}\\fs{qfs:.0f}\\1c{self.c(self.brand)}"
                                   f"\\bord0\\shad0\\alpha&HFF&\\t(0,300,\\alpha&H00&){out}}}\u201c")
        for yy, delay in ((y0 - fs * 0.55, 0), (y0 + bh + fs * 0.35, 120)):
            self.ev(9, t0, t1, "BeatBox", f"{{\\an7\\pos({x0:.0f},{yy:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fscx0"
                                          f"\\t({delay},{delay + 600},0.5,\\fscx100){out}\\p1}}{self.rect(0, 0, widest * 0.35, max(3, fs * 0.05))}")
        times, k, rows = [w["t"] for w in b["words"]], 0, []
        for line in lines:
            parts = []
            for word in line.split():
                at = int(max(0.0, (times[k] if k < len(times) else times[-1]) - t0) * 1000)
                parts.append(f"{{\\alpha&HFF&\\t({at},{at + 220},\\alpha&H00&){out}}}{_esc(word)}")
                k += 1
            rows.append(" ".join(parts))
        self.ev(10, t0, t1, "BeatLabel", f"{{\\an7\\pos({x0:.0f},{y0:.0f}){tags}\\fs{fs:.0f}\\q2\\1c&HFFFFFF&\\bord0"
                                         f"\\shad{max(1, fs * 0.03):.0f}\\4c&H000000&}}" + "\\N".join(rows))

    # -------------------------------------------------------------- alert: terminal window
    def alert_terminal(self, b: dict) -> None:
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        tags, path = self.face("mono")
        fs = self.unit * (0.078 if self.short else 0.05)
        body = "> " + b["text"]
        win_w = min(self.w * 0.92, max(self.w * 0.55, text_width(body, fs, path) + fs * 2.2))
        lines, fs = fit(body, fs, win_w - fs * 2.2, path, max_lines=3)
        bar = fs * 1.3
        bh = bar + fs * 1.25 * (len(lines) + 1) + fs * 0.9
        bx, by = self.cx - win_w / 2, self.cy - bh / 2
        out = f"\\t({ms - 300},{ms},\\alpha&HFF&)"
        self.scrim(t0, t1, "&H70&")
        self.ev(7, t0, t1, "BeatBox", f"{{\\an7\\pos({bx:.0f},{by:.0f})\\1c&H1A1511&\\bord0\\shad0\\alpha&H10&{out}\\p1}}{self.rect(0, 0, win_w, bh)}")
        self.ev(8, t0, t1, "BeatBox", f"{{\\an7\\pos({bx:.0f},{by:.0f})\\1c&H3A3330&\\bord0\\shad0{out}\\p1}}{self.rect(0, 0, win_w, bar)}")
        for k, col in enumerate(("#FF5F57", "#FEBC2E", "#28C840")):
            r = bar * 0.17
            self.ev(9, t0, t1, "BeatBox", f"{{\\an7\\pos({bx + bar * 0.45 + k * r * 3.2:.0f},{by + bar / 2 - r:.0f})\\1c{self.c(col)}"
                                          f"\\bord0\\shad0{out}\\p1}}{self.circle(r)}")
        self.ev(9, t0, t1, "BeatLabel", f"{{\\an5\\pos({self.cx},{by + bar / 2:.0f}){tags}\\fs{fs * 0.55:.0f}\\1c&H9A9A9A&\\bord0\\shad0{out}}}security.log")
        tx, ty = bx + fs * 1.1, by + bar + fs * 0.75
        blink = "".join(f"\\t({a},{a + 1},\\alpha&H{'FF' if k % 2 else '00'}&)" for k, a in enumerate(range(0, 2000, 300)))
        self.ev(10, t0 + 0.1, t1, "Beat", f"{{\\an7\\pos({tx:.0f},{ty:.0f}){tags}\\fs{fs:.0f}\\1c{self.c(RED)}\\bord0\\shad0{blink}{out}}}[!] WARNING")
        total_chars = sum(len(l) for l in lines)
        type_s = min(1.3, max(0.5, total_chars * 0.04))
        steps = max(4, min(26, total_chars))
        y2 = ty + fs * 1.25
        start = t0 + 0.4
        for k in range(steps + 1):
            n, rows = int(total_chars * k / steps), []
            for line in lines:
                rows.append(line[:max(0, n)])
                n -= len(line)
                if n <= 0:
                    break
            sa = start + type_s * k / steps
            last = k == steps
            sb = t1 if last else start + type_s * (k + 1) / steps
            fade = f"\\t({int((t1 - sa) * 1000) - 300},{int((t1 - sa) * 1000)},\\alpha&HFF&)" if last else ""
            self.ev(10, sa, sb, "Beat", f"{{\\an7\\pos({tx:.0f},{y2:.0f}){tags}\\fs{fs:.0f}\\1c{self.c(GREEN)}\\bord0\\shad0{fade}}}"
                                        + "\\N".join(_esc(r) for r in rows) + ("" if last else "_"))

    # -------------------------------------------------------------- stat: percentage bar
    def stat_bar(self, b: dict) -> None:
        self.stat(b)
        t0, t1 = b["start"], b["end"]
        ms = int((t1 - t0) * 1000)
        pv = parse_value(b["value"])
        pct = max(1.0, min(100.0, pv[1]))
        bw = self.maxw * 0.8
        bh = max(10, self.unit * 0.022)
        x0 = self.cx - bw / 2
        y0 = self.cy + self.unit * (0.34 if self.short else 0.3)
        out = f"\\t({ms - 320},{ms},\\alpha&HFF&)"
        self.ev(9, t0 + 0.2, t1, "BeatBox", f"{{\\an7\\pos({x0:.0f},{y0:.0f})\\1c&HFFFFFF&\\alpha&HC0&\\bord0\\shad0{out}\\p1}}{self.rect(0, 0, bw, bh)}")
        self.ev(10, t0 + 0.2, t1, "BeatBox", f"{{\\an7\\pos({x0:.0f},{y0:.0f})\\1c{self.c(self.brand)}\\bord0\\shad0\\fscx0"
                                             f"\\t(0,950,0.45,\\fscx{pct:.0f}){out}\\p1}}{self.rect(0, 0, bw, bh)}")

    # ================================================================= branding: progress bar, channel name, end card
    def branding(self, cfg: dict, channel_name: str, duration: float, beats: list[dict]) -> None:
        if cfg.get("progress_bar", True) and self.short:
            self.ev(3, 0, duration, "BeatBox", f"{{\\an7\\pos(0,0)\\1c{self.c(self.brand)}\\alpha&H20&\\bord0\\shad0\\fscx0"
                                              f"\\t(0,{int(duration * 1000)},\\fscx100)\\p1}}{self.rect(0, 0, self.w, max(6, self.unit * 0.008))}")
        name = (channel_name or "").upper()
        if cfg.get("lower_third", True) and not self.short and name:
            start = 1.5
            for b in beats:
                if b["start"] < start + 4.5 and b["end"] > start:
                    start = b["end"] + 0.4
            if start < 20:
                self.lower_third_bar({"start": start, "end": start + 4.0, "text": name, "label": "SUBSCRIBE FOR MORE"})
        if cfg.get("end_card", True) and duration > 8:
            span = END_CARD[self.fmt]
            t0 = max(0.0, duration - span)
            tags, path = self.face("archivo")
            fs = self.unit * (0.05 if self.short else 0.05)
            label = "SUBSCRIBE"
            w = text_width("SUBSCRIBED", fs, path) + fs * 2.2
            h = fs * 2.0
            cy = self.h * (0.17 if self.short else 0.8)
            x0 = self.cx - w / 2
            click = int(span * 1000 * 0.45)
            self.ev(14, t0, duration, "BeatBox", f"{{\\an7\\pos({x0:.0f},{cy - h / 2:.0f})\\1c{self.c(RED)}\\bord0\\shad0\\alpha&HFF&"
                                                f"\\t(0,250,\\alpha&H00&)\\t({click},{click + 120},\\1c&H555555&)\\p1}}{self.rect(0, 0, w, h)}")
            self.ev(15, t0, t0 + click / 1000, "Beat", f"{{\\an5\\pos({self.cx},{cy:.0f}){tags}\\fs{fs:.0f}\\1c&HFFFFFF&\\bord0\\shad0"
                                                     f"\\alpha&HFF&\\t(0,250,\\alpha&H00&)}}{label}")
            self.ev(15, t0 + click / 1000, duration, "Beat", f"{{\\an5\\pos({self.cx},{cy:.0f}){tags}\\fs{fs:.0f}\\1c&HFFFFFF&\\bord0\\shad0"
                                                           f"\\fscx90\\fscy90\\t(0,140,\\fscx100\\fscy100)}}SUBSCRIBED")
            if name and not self.short:
                ntags, npath = self.face("bebas")
                self.ev(15, t0, duration, "BeatLabel", f"{{\\an2\\pos({self.cx},{cy - h / 2 - fs * 0.3:.0f}){ntags}\\fs{fs * 0.9:.0f}"
                                                      f"\\fsp{fs * 0.08:.1f}\\1c&HFFFFFF&\\bord{max(1, fs * 0.04):.0f}\\alpha&HFF&"
                                                      f"\\t(0,300,\\alpha&H00&)}}{_esc(name)}")


def styles(c: Canvas) -> list[str]:
    o = max(2, int(c.unit * 0.004))
    return [
        f"Style: Beat,{c.dfont},80,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,1,{o},{o},5,0,0,0,1",
        f"Style: BeatLabel,{c.lfont},40,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,{o},{max(1, o // 2)},5,0,0,0,1",
        "Style: BeatBox,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
    ]


# ----------------------------------------------------------------------------------------- merging into captions.ass
_DLG = re.compile(r"^Dialogue:\s*(\d+),([^,]+),([^,]+),")


def _secs(ts: str) -> float:
    h, m, s = ts.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def hide_captions(lines: list[str], windows: list[tuple[float, float]]) -> list[str]:
    """Trim or drop caption events that overlap a beat, so the captions step aside while it plays."""
    out = []
    for line in lines:
        m = _DLG.match(line)
        if not m or not windows:
            out.append(line)
            continue
        s, e = _secs(m.group(2)), _secs(m.group(3))
        for ws, we in windows:
            if e <= ws or s >= we:
                continue
            if s < ws and ws - s >= 0.25:
                e = ws
            elif e > we and e - we >= 0.25:
                s = we
            else:
                s = e = 0
                break
        if e - s >= 0.04:
            head = f"Dialogue: {m.group(1)},{ts_ass(s)},{ts_ass(e)},"
            out.append(head + line[m.end():])
    return out


def header(w: int, h: int) -> str:
    return (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
            "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")


def merge(ass_path: Path, canvas: Canvas, beats: list[dict], hide: bool) -> None:
    text = ass_path.read_text(encoding="utf-8") if ass_path.exists() else header(canvas.w, canvas.h)
    lines = text.splitlines()
    if hide:
        lines = hide_captions(lines, [(b["start"], b["end"]) for b in beats])
    try:
        at = next(i for i, l in enumerate(lines) if l.strip().lower() == "[events]")
    except StopIteration:
        lines += ["", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
        at = len(lines) - 2
    while at > 0 and not lines[at - 1].strip():
        at -= 1
    lines[at:at] = styles(canvas)
    ass_path.write_text("\n".join(lines + canvas.events) + "\n", encoding="utf-8")


def fonts(d: Path, display_name: str | None) -> tuple[str, str, str | None, str | None]:
    """Display font (Anton when installed, copied next to the subtitles like the pop captions) and label font."""
    ccfg = settings.get("video.captions", {}) or {}
    scfg = settings.get("video.story", {}) or {}
    label = scfg.get("label_font") or ccfg.get("font", "Liberation Sans")
    disp_path = resolve_path(ccfg.get("pop_font_path") or settings.get("thumbnail.font_path", "./assets/fonts/Anton-Regular.ttf"))
    if display_name and Path(disp_path).is_file():
        (d / "fonts").mkdir(exist_ok=True)
        dst = d / "fonts" / Path(disp_path).name
        if not dst.exists():
            shutil.copyfile(disp_path, dst)
        return display_name, label, str(disp_path), _font_file(f"{label}:bold")
    fallback = ccfg.get("font", "Liberation Sans")
    return fallback, label, _font_file(f"{fallback}:bold"), _font_file(f"{label}:bold")


def build(v: dict, channel_cfg: dict, words: list[dict], ass_path: Path, w: int, h: int, brand: str,
          display_name: str | None, duration: float) -> dict:
    scfg = config(channel_cfg, v["format"])
    if not scfg.get("enabled") or not words:
        return {"beats": 0}
    beats = plan(v, words, scfg, duration)
    if not beats:
        return {"beats": 0}
    d = ass_path.parent
    dfont, lfont, dpath, lpath = fonts(d, display_name)
    canvas = Canvas(w, h, brand, v["format"], dfont, lfont, dpath, lpath)
    bcfg = scfg.get("branding", {}) if isinstance(scfg.get("branding"), dict) else {"enabled": scfg.get("branding", True)}
    if bcfg.get("enabled", True) and bcfg.get("end_card", True) and duration > 8:   # keep the end card clear
        free = duration - END_CARD[v["format"]] - 0.3
        beats = [b for b in beats if b["start"] < free - 0.8]
        for b in beats:
            if b["end"] > free:
                b["end"] = round(free, 2)
                b["duration"] = round(b["end"] - b["start"], 2)
    assign_styles(beats, scfg, int(v.get("id") or 0))
    drawn = []
    for b in beats:
        try:
            canvas.draw(b)
            drawn.append(b)
        except Exception as e:  # noqa: BLE001 - one odd beat must not cost the video
            log.warning("story beat %s (%s) skipped: %s", b.get("type"), b.get("style"), e)
    windows = len(canvas.events)
    if bcfg.get("enabled", True):
        try:
            name = (channel_cfg or {}).get("handle") or (channel_cfg or {}).get("display_name") or v.get("channel_name") or ""
            canvas.branding(bcfg, name, duration, drawn)
        except Exception as e:  # noqa: BLE001
            log.warning("branding skipped: %s", e)
    merge(ass_path, canvas, drawn, bool(scfg.get("hide_captions", True)))
    (d / "fonts").mkdir(exist_ok=True)
    for f in canvas.pack.used:                         # every face the beats use, next to the subtitles
        dst = d / "fonts" / f.name
        if not dst.exists():
            shutil.copyfile(f, dst)
    (d / "beats.json").write_text(json.dumps([{k: x[k] for k in ("type", "style", "start", "end", "text", "value", "items", "source") if k in x}
                                              for x in drawn], indent=1, ensure_ascii=False), encoding="utf-8")
    return {"beats": len(drawn), "beat_types": sorted({b["type"] for b in drawn}), "beat_styles": sorted({b.get("style", "") for b in drawn}),
            "beat_source": drawn[0]["source"] if drawn else None, "branding_events": len(canvas.events) - windows}
