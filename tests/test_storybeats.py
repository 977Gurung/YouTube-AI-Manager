"""Story beats: cinematic text animations that follow the narration (v1.1)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_agents import produce_until, scripted


def W(text, t0=0.0, step=0.4):
    return [{"word": w, "start": round(t0 + i * step, 2), "end": round(t0 + i * step + step - 0.05, 2)} for i, w in enumerate(text.split())]


# =========================================================================== pure helpers (fast, run by check.sh)
def test_align_exact_fuzzy_and_missing():
    from app.agents.storybeats import align
    words = W("So, last year 3.4 billion phishing emails were sent every single day. Never click a login link.")
    assert align("3.4 billion phishing emails", words) == (3, 6)
    assert align("Never click the login link", words) == (12, 16)            # one word differs: still found
    assert align("never CLICK a LOGIN link!", words) == (12, 16)             # case / punctuation don't matter
    assert align("quantum computers break encryption", words) is None
    assert align("", words) is None and align("anything", []) is None


def test_values_units_and_counter_format():
    from app.agents.storybeats import fmt_value, parse_value, short_units
    assert parse_value("$4.5M") == ("$", 4.5, "M", 1, False)
    assert parse_value("2,000") == ("", 2000.0, "", 0, True)
    assert parse_value("81%") == ("", 81.0, "%", 0, False)
    assert parse_value("many") is None
    assert short_units("4.5 million") == "4.5M" and short_units("81 percent") == "81%" and short_units("3 billions") == "3B"
    assert fmt_value("", 1234.4, "", 0, True) == "1,234" and fmt_value("$", 2.25, "B", 1, False) == "$2.2B"


def test_validate_never_invents_numbers_or_moments():
    from app.agents.storybeats import TYPES, validate
    words = W("Attackers stole 1,200 passwords last week. Your password is already leaked.")
    raw = [{"type": "stat", "anchor": "Attackers stole 1,200 passwords", "value": "1,200", "text": "passwords stolen"},
           {"type": "stat", "anchor": "Your password is already leaked", "value": "81%", "text": "invented"},
           {"type": "title", "anchor": "this sentence was never spoken", "text": "Ghost"},
           {"type": "podcast", "anchor": "Your password", "text": "unknown type"},
           {"type": "alert", "anchor": "Your password is already leaked", "text": "your password is leaked, act now please today"}]
    out = validate(raw, words, list(TYPES), "short")
    assert [b["type"] for b in out] == ["stat", "alert"]
    assert out[0]["value"] == "1,200" and out[0]["text"] == "PASSWORDS STOLEN"
    assert out[1]["text"] == "YOUR PASSWORD IS LEAKED, ACT NOW" and out[1]["start"] == pytest.approx(words[6]["start"] - 0.08)


def test_schedule_spacing_cap_and_opening_title():
    from app.agents.storybeats import schedule
    beats = [{"type": t, "start": s, "anchor_end": s + 1} for t, s in
             [("title", 0.2), ("alert", 2.0), ("stat", 9.0), ("quote", 15.0), ("alert", 21.0), ("stat", 27.0), ("title", 40.0)]]
    out = schedule([dict(b) for b in beats], "short", 45.0, {}, 4)
    assert len(out) == 4 and out[0]["type"] == "title" and out[0]["start"] == 0.2
    assert all(b["start"] - a["start"] >= 4.0 for a, b in zip(out, out[1:]))
    assert all(a["end"] <= b["start"] for a, b in zip(out, out[1:]))     # never overlap
    assert "alert" not in [b["type"] for b in out if b["start"] < 3]      # too close to the opening title
    long = [{"type": "chapter", "start": 30.0, "number": 1, "text": "Risks"}, {"type": "stat", "start": 31.0, "anchor_end": 32.0},
            {"type": "chapter", "start": 120.0, "number": 2, "text": "Fixes"}]
    kept = schedule(long, "long", 200.0, {}, 0)
    assert [b["type"] for b in kept] == ["chapter", "chapter"]            # chapters always win, even with no budget


def test_heuristic_rules_without_ai():
    from app.agents.storybeats import heuristic
    secs = [{"text": "Your phone is listening. Last year 81 percent of apps shared data with brokers."},
            {"text": "Never install apps from links in text messages. It was founded in 2019 by two students."}]
    beats = heuristic(secs, "Your Phone Is Listening", "short", ["title", "stat", "alert"])
    kinds = [b["type"] for b in beats]
    assert kinds[0] == "title" and "stat" in kinds and "alert" in kinds
    stat = next(b for b in beats if b["type"] == "stat")
    assert stat["value"] == "81%" and "2019" not in json.dumps([b.get("value") for b in beats])   # years aren't stats


def test_hide_captions_trims_and_drops():
    from app.agents.storybeats import hide_captions
    lines = ["[Events]",
             "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,before overlap",      # trimmed to end at 2.0
             "Dialogue: 0,0:00:02.20,0:00:02.60,Default,,0,0,0,,inside",              # dropped
             "Dialogue: 0,0:00:03.50,0:00:05.00,Default,,0,0,0,,after overlap",       # trimmed to start at 4.0
             "Dialogue: 0,0:00:06.00,0:00:07.00,Default,,0,0,0,,untouched"]
    out = hide_captions(lines, [(2.0, 4.0)])
    assert out[0] == "[Events]" and len(out) == 4
    assert out[1].startswith("Dialogue: 0,0:00:01.00,0:00:02.00,") and out[1].endswith("before overlap")
    assert out[2].startswith("Dialogue: 0,0:00:04.00,0:00:05.00,") and out[3].endswith("untouched")


def test_text_fitting_shrinks_then_breaks_lines():
    from app.agents.storybeats import _balance, fit
    assert _balance("NEVER CLICK LOGIN LINKS".split(), 2) == ["NEVER CLICK", "LOGIN LINKS"]
    lines, fs = fit("SHORT", 100, 1000, None)
    assert lines == ["SHORT"] and fs == 100
    lines, fs = fit("A MUCH LONGER HEADLINE THAN FITS", 100, 900, None)      # estimate: 0.5 em per char
    assert len(lines) == 2 and fs == 100
    lines, fs = fit("SUPERCALIFRAGILISTICEXPIALIDOCIOUS", 100, 900, None)
    assert lines == ["SUPERCALIFRAGILISTICEXPIALIDOCIOUS"] and fs < 60


def test_counter_counts_up_and_lands_on_the_spoken_value():
    from app.agents.storybeats import Canvas
    c = Canvas(1080, 1920, "#FFD400", "short", "Anton", "Liberation Sans", None, None)
    c.stat({"type": "stat", "start": 10.0, "end": 12.6, "value": "3.4B", "text": "PHISHING EMAILS A DAY"})
    nums = [float(m.group(1)) for e in c.events if ",Beat," in e for m in [re.search(r"\}(\d+\.\d)B$", e)] if m]
    assert nums == sorted(nums) and nums[-1] == 3.4 and len(nums) >= 16
    assert any("PHISHING EMAILS A DAY" in e.replace("\\N", " ") for e in c.events)
    assert c.events[0].startswith("Dialogue: 5,0:00:10.00,0:00:12.60,BeatBox")    # the dimming scrim behind it


# =========================================================================== through the captions agent
def _beat_windows(d: Path):
    return [(b["start"], b["end"]) for b in json.loads((d / "beats.json").read_text())]


def _caption_times(ass: str):
    from app.agents.storybeats import _secs
    return [(_secs(m.group(1)), _secs(m.group(2))) for m in re.finditer(r"^Dialogue: \d+,([^,]+),([^,]+),Default,", ass, re.M)]


def test_short_gets_story_beats_and_captions_step_aside(env):
    from app import db
    from app.agents import captions
    vid = scripted("short")
    produce_until(vid, "media")
    res = captions.run(vid)
    v = db.get_video(vid)
    d = Path(v["captions_ass"]).parent
    beats = json.loads((d / "beats.json").read_text())
    kinds = [b["type"] for b in beats]
    assert res["beats"] == len(beats) >= 2 and res["beat_source"] == "ai"
    assert kinds[0] == "title" and beats[0]["text"] == "YOUR PASSWORD IS LEAKED"
    assert "stat" not in kinds                                    # the AI's 81% was never spoken -> dropped
    assert all(b["source"] == "ai" for b in beats)
    ass = Path(v["captions_ass"]).read_text()
    assert "Style: Beat," in ass and "Style: BeatLabel," in ass and "Style: BeatBox," in ass
    for s, e in _caption_times(ass):                              # no word caption while a beat plays
        assert all(e <= ws + 0.01 or s >= we - 0.01 for ws, we in _beat_windows(d)), (s, e)


def test_story_beats_render_with_libass(env):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    from app import db
    from app.agents import captions
    vid = scripted("short")
    produce_until(vid, "media")
    captions.run(vid)
    d = Path(db.get_video(vid)["captions_ass"]).parent
    start = json.loads((d / "beats.json").read_text())[0]["start"] + 1.0
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=0x203040:s=1080x1920:d={start + 0.5:.2f}",
                        "-vf", "ass=captions.ass", "-ss", f"{start:.2f}", "-frames:v", "1", "beat.png"], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    from PIL import Image
    px = Image.open(d / "beat.png").convert("L").getextrema()
    assert px[1] > 200                                            # bright title text was drawn on the plain background


def test_long_video_gets_chapter_beats_from_the_script(env):
    from app import db
    from app.agents import captions
    env.set(video__story__branding__end_card=False)            # the end card would take the last chapter's spot
    vid = scripted("long")
    produce_until(vid, "media")
    res = captions.run(vid)
    d = Path(db.get_video(vid)["captions_ass"]).parent
    beats = json.loads((d / "beats.json").read_text())
    chapters = [b for b in beats if b["type"] == "chapter"]
    assert [c["text"] for c in chapters] == ["What the law covers", "What changes for users", "What happens next", "Wrap-up"]
    assert all(c["source"] == "script" for c in chapters) and res["beats"] == len(beats)
    assert "CHAPTER 02" in (d / "captions.ass").read_text()


def test_ai_failure_falls_back_to_rules_and_channel_can_turn_it_off(env):
    from app import db
    from app.agents import captions
    vid = scripted("short")
    produce_until(vid, "media")
    env.web.brain.bad_json = 99                                    # the model only answers with prose
    res = captions.run(vid)
    env.web.brain.bad_json = 0
    assert res["beats"] >= 1 and res["beat_source"] == "rules"
    d = Path(db.get_video(vid)["captions_ass"]).parent
    assert json.loads((d / "beats.json").read_text())[0]["type"] == "title"

    env.set_channel("tech-simplified", story=False)
    vid2 = scripted("short")
    produce_until(vid2, "media")
    res2 = captions.run(vid2)
    assert res2["beats"] == 0 and "Style: Beat," not in Path(db.get_video(vid2)["captions_ass"]).read_text()


def test_settings_turn_off_types_and_formats(env):
    from app.agents import captions
    env.set(video__story__types=["title"])
    vid = scripted("short")
    produce_until(vid, "media")
    assert captions.run(vid)["beat_types"] == ["title"]
    env.set(video__story__formats=["long"])
    vid2 = scripted("short")
    produce_until(vid2, "media")
    assert captions.run(vid2)["beats"] == 0
