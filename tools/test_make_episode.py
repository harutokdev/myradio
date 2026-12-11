"""Tests for make_episode.py: run with  python -m pytest tools/test_make_episode.py"""
import json
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_episode as me  # noqa: E402
import voices  # noqa: E402

DRAFT = {
    "date": "2099-01-02", "lang": "ja", "title": "テストの回",
    "opening": [{"say": "おはようございます、テストです。", "show": "おはようございます、テストです。"}, "二文目です。"],
    "news": [
        {"label": "一本目", "url": "https://example.com/a", "points": ["要点A", "要点B"], "details": ["説明A", None],
         "lines": [{"say": "一本目の話です。", "show": "1本目の話です。"}],
         "link": {"url": "https://example.com/a", "title": "A"}},
        {"label": "二本目", "url": "https://example.com/b", "points": ["要点"],
         "lines": ["二本目の一文目。", "二本目の二文目。"], "link": {"url": "https://example.com/b"}},
    ],
    "closing": ["それではまた。"], "highlight": 1,
}


def write_draft(tmp_path, draft, name="draft.json"):
    p = tmp_path / name
    p.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
    return str(p)


@pytest.fixture
def station(tmp_path):
    root = tmp_path / "station"
    (root / "episodes").mkdir(parents=True)
    (root / "episodes.json").write_text(json.dumps([{"date": "2099-01-01", "ja": {"title": "前の回", "seconds": 80}}]),
                                        encoding="utf-8")
    return root


def test_timeline_uses_the_station_spacing():
    sr = me.SR
    spans, total = me.timeline([[sr, sr], [sr]])   # two 1-second lines in the opening, one in a news part
    assert [(p, s / sr, e / sr) for p, s, e in spans] == [(0, 0.6, 1.6), (0, 1.85, 2.85), (1, 3.9, 4.9)]
    assert total / sr == pytest.approx(4.9 + me.TAIL)


@pytest.mark.parametrize("change, message", [
    ({"date": "2099/01/02"}, "date"),
    ({"lang": "en"}, "lang"),
    ({"title": " "}, "title"),
    ({"news": []}, "news"),
    ({"opening": []}, "opening"),
    ({"highlight": 5}, "highlight"),
])
def test_bad_drafts_say_why(tmp_path, change, message):
    with pytest.raises(me.DraftError, match=message):
        me.load_draft(write_draft(tmp_path, {**DRAFT, **change}))


def test_news_needs_a_source_and_matching_details(tmp_path):
    no_url = {**DRAFT, "news": [{**DRAFT["news"][0], "url": "example.com"}]}
    with pytest.raises(me.DraftError, match="url"):
        me.load_draft(write_draft(tmp_path, no_url))
    bad_details = {**DRAFT, "news": [{**DRAFT["news"][0], "details": ["説明A"]}]}
    with pytest.raises(me.DraftError, match="details"):
        me.load_draft(write_draft(tmp_path, bad_details))


def test_plain_strings_become_say_and_show(tmp_path):
    ep = me.load_draft(write_draft(tmp_path, DRAFT))
    assert ep["opening"][1] == {"say": "二文目です。", "show": "二文目です。"}


def test_english_letters_in_say_are_flagged(tmp_path):
    ep = me.load_draft(write_draft(tmp_path, {**DRAFT, "closing": [{"say": "Claudeでした。", "show": "Claudeでした。"}]}))
    assert any("英字" in w for w in me.warnings_of(ep))


def test_add_to_list_keeps_newest_first_and_refuses_to_overwrite():
    eps = [{"date": "2099-01-03", "ja": {"title": "x", "seconds": 1}}, {"date": "2099-01-01", "ja": {"title": "y", "seconds": 1}}]
    out = me.add_to_list(eps, "2099-01-02", "ja", "z", 2, False)
    assert [e["date"] for e in out] == ["2099-01-03", "2099-01-02", "2099-01-01"]
    assert eps[1] == {"date": "2099-01-01", "ja": {"title": "y", "seconds": 1}}   # not changed in place
    with pytest.raises(me.DraftError, match="--force"):
        me.add_to_list(out, "2099-01-02", "ja", "z", 2, False)
    kept_other_lang = me.add_to_list([{"date": "2099-01-02", "en": {"title": "e", "seconds": 3}}], "2099-01-02", "ja", "z", 2, False)
    assert kept_other_lang == [{"date": "2099-01-02", "en": {"title": "e", "seconds": 3}, "ja": {"title": "z", "seconds": 2}}]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_whole_episode_with_the_silent_voice(tmp_path, station):
    draft = write_draft(tmp_path, DRAFT)
    name, seconds = me.make(draft, voices.Silent(), log=lambda s: None, root=str(station))
    assert name == "2099-01-02-ja"
    doc = json.loads((station / "episodes" / f"{name}.json").read_text(encoding="utf-8"))
    lt, segs = doc["lines_timed"], doc["segments"]
    assert len(lt) == 6 and doc["seconds"] == seconds and doc["highlight"] == 1
    assert all(a["end"] < b["start"] for a, b in zip(lt, lt[1:]))
    assert [s["kind"] for s in segs] == ["opening", "news", "news", "closing"] and [s["index"] for s in segs] == [None, 0, 1, None]
    assert segs[0]["start"] == me.LEAD and all(a["end"] == b["start"] for a, b in zip(segs, segs[1:]))
    assert [l["part"] for l in lt] == [0, 0, 1, 2, 2, 3]
    eps = json.loads((station / "episodes.json").read_text(encoding="utf-8"))
    assert eps[0] == {"date": "2099-01-02", "ja": {"title": "テストの回", "seconds": seconds}}
    mp3 = station / "audio" / f"{name}.mp3"
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=sample_rate,channels",
                            "-of", "json", str(mp3)], capture_output=True, text=True, check=True)
    info = json.loads(probe.stdout)
    assert info["streams"][0]["sample_rate"] == "24000" and info["streams"][0]["channels"] == 1
    assert float(info["format"]["duration"]) == pytest.approx(seconds, abs=0.1)
