"""v1.5: typography looks, new story-beat types, branding, colour looks, transitions, people in pictures, quota reset."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_agents import produce_until, scripted
from test_storybeats import W


def canvas(fmt="short"):
    from app.agents.storybeats import Canvas
    w, h = (1080, 1920) if fmt == "short" else (1920, 1080)
    return Canvas(w, h, "#FFD400", fmt, "Anton", "Liberation Sans", None, None)


# =========================================================================== looks / styles
def test_every_look_of_every_type_draws():
    from app.agents.storybeats import VARIANTS
    base = {"text": "YOUR PASSWORD IS LEAKED", "value": "81%", "items": ["CHECK THE SENDER", "TURN ON PASSKEYS"],
            "left": "PASSWORDS", "right": "PASSKEYS", "label": "SOURCE", "number": 2,
            "words": [{"w": x, "t": 1.0 + i * 0.2} for i, x in enumerate("the best scams look real".split())]}
    for fmt in ("short", "long"):
        for kind, styles in VARIANTS.items():
            for style in styles:
                c = canvas(fmt)
                c.draw({**base, "type": kind, "style": style, "start": 1.0, "end": 4.0})
                assert len(c.events) >= 2, (fmt, kind, style)
                assert all(e.startswith("Dialogue: ") and e.count(",") >= 9 for e in c.events)
                assert all(e.count("{") == e.count("}") for e in c.events), (kind, style)


def test_styles_rotate_and_respect_theme_and_percent_rule():
    from app.agents.storybeats import assign_styles
    beats = [{"type": "title"} for _ in range(6)] + [{"type": "stat", "value": "3.4B"}, {"type": "stat", "value": "81%"}]
    assign_styles(beats, {"theme": "auto"}, seed=0)
    titles = [b["style"] for b in beats if b["type"] == "title"]
    assert len(set(titles)) >= 5 and all(a != b for a, b in zip(titles, titles[1:]))
    assert beats[6]["style"] == "counter"                              # a bar only for a percentage
    assign_styles(beats, {"theme": "classic"}, seed=3)
    assert {b["style"] for b in beats if b["type"] == "title"} == {"trailer"}
    assign_styles(beats, {"styles": {"title": ["decode"]}}, seed=1)
    assert {b["style"] for b in beats if b["type"] == "title"} == {"decode"}


def test_new_types_are_checked_against_the_narration():
    from app.agents.storybeats import TYPES, validate
    words = W("There are three fixes: check the sender, type the address yourself and turn on passkeys. "
              "Passwords versus passkeys is not even close. The UAE Cyber Security Council warned about it.")
    raw = [{"type": "list", "anchor": "There are three fixes", "text": "3 fixes",
            "items": ["check the sender", "type the address", "turn on passkeys", "buy a new router"]},
           {"type": "list", "anchor": "There are three fixes", "items": ["sell your phone", "move abroad"]},
           {"type": "versus", "anchor": "Passwords versus passkeys", "left": "Passwords", "right": "Passkeys"},
           {"type": "versus", "anchor": "Passwords versus passkeys", "left": "Android", "right": "iPhone"},
           {"type": "lower_third", "anchor": "Cyber Security Council warned", "label": "source", "text": "UAE Cyber Security Council"},
           {"type": "lower_third", "anchor": "Cyber Security Council warned", "label": "source", "text": "Interpol"},
           {"type": "keyword", "anchor": "is not even close", "text": "no contest at all"}]
    out = validate(raw, words, list(TYPES), "short")
    kinds = [b["type"] for b in out]
    assert kinds == ["list", "versus", "lower_third", "keyword"]
    assert out[0]["items"] == ["CHECK THE SENDER", "TYPE THE ADDRESS", "TURN ON PASSKEYS"]   # invented item dropped
    assert out[1]["left"] == "PASSWORDS" and out[2]["label"] == "SOURCE" and out[3]["text"] == "NO CONTEST"


def test_decode_and_terminal_end_on_the_real_text():
    c = canvas()
    c.title_decode({"text": "ACCESS GRANTED", "start": 0, "end": 3})
    finals = [e for e in c.events if "0:00:00.95" in e.split(",")[1]]
    assert any(e.replace("\\N", " ").endswith("ACCESS GRANTED") for e in finals)
    c = canvas("long")
    c.alert_terminal({"text": "PHISHING LINK DETECTED", "start": 0, "end": 3})
    typed = [e.replace("\\N", " ") for e in c.events if "\\1c&H84DC3D&" in e]
    assert typed[-1].endswith("PHISHING LINK DETECTED") and typed[0].endswith("_")


def test_branding_progress_bar_lower_third_and_end_card():
    c = canvas("short")
    c.branding({"progress_bar": True, "lower_third": True, "end_card": True}, "Yubaraj Gurung", 45.0, [])
    text = "\n".join(c.events)
    assert "\\t(0,45000,\\fscx100)" in text and "SUBSCRIBE" in text and "SUBSCRIBED" in text
    assert "YUBARAJ GURUNG" not in text                               # Shorts: no lower third
    c = canvas("long")
    c.branding({"progress_bar": True, "lower_third": True, "end_card": True}, "Yubaraj Gurung", 300.0,
               [{"start": 0.3, "end": 3.3}])
    text = "\n".join(c.events)
    assert "YUBARAJ GURUNG" in text and "SUBSCRIBE FOR MORE" in text and "\\t(0,300000" not in text
    lt = next(e for e in c.events if "YUBARAJ GURUNG" in e)
    assert lt.split(",")[1] == "0:00:03.70"                            # after the opening beat


def test_font_pack_falls_back_and_tracks_used_files(tmp_path, monkeypatch):
    from app.agents import typography
    monkeypatch.setattr(typography, "font_dir", lambda: tmp_path)
    p = typography.FontPack(("Anton", "/x/Anton.ttf"), ("Liberation Sans", None))
    assert p.get("mono") == ("Anton", "/x/Anton.ttf", 0) and not p.used          # nothing installed: display font
    src = Path("/usr/share/fonts")
    ttf = next((f for f in src.rglob("*.ttf") if f.stat().st_size > 10000), None) if src.exists() else None
    if ttf:
        shutil.copy(ttf, tmp_path / "SpaceMono-Bold.ttf")
        p = typography.FontPack(("Anton", None), ("Liberation Sans", None))
        assert p.get("mono")[0] == "Space Mono" and p.get("mono")[2] == 1 and p.used


def test_story_beats_with_new_types_through_the_captions_agent(env):
    from app import db
    from app.agents import captions
    vid = scripted("short")
    produce_until(vid, "media")
    res = captions.run(vid)
    d = Path(db.get_video(vid)["captions_ass"]).parent
    beats = json.loads((d / "beats.json").read_text())
    assert all("style" in b for b in beats) and res["beat_styles"]
    assert res["branding_events"] >= 3                                 # progress bar + end card
    ass = (d / "captions.ass").read_text()
    assert "SUBSCRIBED" in ass


# =========================================================================== video: looks and transitions
def test_look_and_transition_plans(env):
    from app.agents import video
    assert "colorbalance" in video.look_filter({}) and video.look_filter({"look": "none"}) == ""
    assert video.look_filter({"look": "nonsense"}) == video.LOOKS["cinematic"]
    sec, kinds = video.transition_plan({}, "short", 5)
    assert sec == 0.35 and len(kinds) == 4 and len(set(kinds)) == 4
    assert video.transition_plan({"transitions": "cut"}, "long", 5) == (0.0, [])
    assert video.transition_plan({"transitions": "dissolve"}, "long", 3) == (0.6, ["dissolve", "dissolve"])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_transitions_keep_every_cut_on_time(tmp_path):
    """Three coloured clips of 1.0 / 1.5 / 1.2 s slots joined with 0.3 s transitions: total = sum of slots, and
    the middle of each slot shows that clip's colour."""
    from app.agents import video
    seg = tmp_path / "segments"
    seg.mkdir()
    slots, cols, sec = [1.0, 1.5, 1.2], ["red", "lime", "blue"], 0.3
    names = []
    for i, (s, c) in enumerate(zip(slots, cols)):
        n = f"segments/s{i}.mp4"
        dur = s + (sec if i < 2 else 0)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={c}:s=160x90:r=30:d={dur}",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", str(tmp_path / n)], check=True)
        names.append(n)
    video.join_segments(names, slots, ["dissolve", "smoothleft"], sec, tmp_path, chunk=2)   # 2 levels
    from app.util import probe_duration
    assert abs(probe_duration(tmp_path / "visuals.mp4") - sum(slots)) < 0.1
    for t, want in ((0.5, 0), (1.0 + 0.9, 1), (2.5 + 0.8, 2)):
        out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(tmp_path / "visuals.mp4"), "-frames:v", "1",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        rgb = out[len(out) // 2 * 0: 3]
        assert max(range(3), key=lambda k: rgb[k]) == [0, 1, 2][want], (t, list(rgb))


def test_produced_video_reports_look_and_transitions(env):
    from app import db
    from app.agents import video
    vid = scripted("short")
    produce_until(vid, "captions")
    res = video.run(vid)
    assert res["look"] == "cinematic" and res["transitions"] >= 1 and Path(res["path"]).exists()


# =========================================================================== people in the pictures
def test_people_rules_host_and_realism():
    from app.agents import imagegen
    assert "No people" not in imagegen.people_rules({}) and "half" in imagegen.people_rules({})
    assert "no people" in imagegen.people_rules({"people": "never"}).lower()
    assert "Abu Dhabi" in imagegen.people_rules({"people_context": "Abu Dhabi offices"})
    assert "HOST" in imagegen.people_rules({"host_character": "a presenter"})
    p, host = imagegen.with_people("HOST pointing at a screen, cinematic", {"host_character": "a calm presenter in a navy blazer"})
    assert host and p.startswith("a calm presenter in a navy blazer pointing") and "natural expression" in p
    p, host = imagegen.with_people("an engineer typing in a server room", {})
    assert not host and "detailed eyes" in p
    assert imagegen.with_people("a glowing padlock on a circuit board", {}) == ("a glowing padlock on a circuit board", False)
    assert imagegen.host_seed("a") == imagegen.host_seed("a") != imagegen.host_seed("b")


# =========================================================================== quota reset countdown
def test_quota_reset_is_next_pacific_midnight(env, monkeypatch):
    from datetime import datetime, timezone
    from app import db, usage
    monkeypatch.setattr(db, "now_utc", lambda: datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc))   # 23:30 PST
    assert usage.quota_reset_at() == "2026-12-20T08:00:00+00:00"
    monkeypatch.setattr(db, "now_utc", lambda: datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc))     # summer: PDT
    assert usage.quota_reset_at() == "2026-07-02T07:00:00+00:00"


def test_jobs_tab_shows_time_left_not_pacific_text(client):  # noqa: F811
    js = client.get("/static/activity.js").text
    assert "resets at midnight Pacific time" not in js and "resets in" in js and "reset_at" in js
    assert re.search(r'"reset_at"', client.get("/api/usage", headers=H).text)


from test_api_cli import H, client  # noqa: E402,F401 - fixture
