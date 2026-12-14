"""Tests for voices.py (the engines' HTTP calls are faked): python -m pytest tools/test_voices.py"""
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voices  # noqa: E402

VOICEVOX_SPEAKERS = [
    {"name": "四国めたん", "speaker_uuid": "u-metan", "styles": [{"name": "ノーマル", "id": 2, "type": "talk"}]},
    {"name": "春日部つむぎ", "speaker_uuid": "u-tsumugi",
     "styles": [{"name": "ノーマル", "id": 8, "type": "talk"}, {"name": "ささやき", "id": 99, "type": "talk"}]},
]


class FakeResponse:
    def __init__(self, status=200, json_data=None, content=b""):
        self.status_code, self._json, self.content, self.text = status, json_data, content, ""

    def json(self):
        return self._json


@pytest.fixture
def calls(monkeypatch):
    """Records each request and answers like a VOICEVOX ENGINE."""
    seen = []

    def fake(method, url, timeout=None, **kw):
        seen.append((method, url, kw))
        if url.endswith("/speakers"):
            return FakeResponse(json_data=VOICEVOX_SPEAKERS)
        if url.endswith("/audio_query"):
            return FakeResponse(json_data={"accent_phrases": [], "speedScale": 1.0, "outputSamplingRate": 48000})
        if url.endswith("/synthesis"):
            return FakeResponse(content=b"RIFF-wav")
        return FakeResponse(status=404)

    monkeypatch.setattr(voices.requests, "request", fake)
    return seen


def test_settings_come_from_the_station_and_the_environment_wins():
    station = {"voice": {"engine": "voicevox", "speaker": "四国めたん", "speed": 1.1}}
    s = voices.settings(station, {})
    assert s == {"engine": "voicevox", "url": "http://127.0.0.1:50021", "speaker": "四国めたん", "style": None,
                 "speed": 1.1}
    s = voices.settings(station, {"VOICE_SPEAKER": "春日部つむぎ", "VOICE_URL": "http://engine:50021/"})
    assert s["speaker"] == "春日部つむぎ" and s["url"] == "http://engine:50021"


def test_settings_defaults_and_bad_values():
    assert voices.settings({}, {})["engine"] == "voicevox"
    assert voices.settings({}, {"VOICE_ENGINE": "coeiroink"})["speaker"] == "リリンちゃん"
    with pytest.raises(ValueError, match="エンジン"):
        voices.settings({"voice": {"engine": "nope"}}, {})
    with pytest.raises(ValueError, match="speed"):
        voices.settings({"voice": {"speed": "fast"}}, {})


def test_voicevox_reads_with_the_chosen_style(tmp_path, calls):
    v = voices.make_voice(voices.settings({"voice": {"speaker": "春日部つむぎ", "style": "ささやき", "speed": 1.2}}, {}))
    out = tmp_path / "a.wav"
    v.synth("こんにちは。", str(out))
    assert out.read_bytes() == b"RIFF-wav"
    (_, _, q), (_, _, s) = calls[1], calls[2]
    assert q["params"] == {"text": "こんにちは。", "speaker": 99}
    assert s["params"] == {"speaker": 99}
    assert s["json"]["speedScale"] == 1.2 and s["json"]["outputSamplingRate"] == voices.SR
    v.synth("二文目。", str(out))
    assert sum(url.endswith("/speakers") for _, url, _ in calls) == 1   # the speaker list is asked once


def test_voicevox_first_style_when_none_is_named(tmp_path, calls):
    v = voices.make_voice(voices.settings({"voice": {"speaker": "春日部つむぎ"}}, {}))
    v.synth("あ。", str(tmp_path / "a.wav"))
    assert calls[1][2]["params"]["speaker"] == 8


def test_a_missing_voice_or_style_says_what_is_there(tmp_path, calls):
    with pytest.raises(voices.EngineUnavailable, match="四国めたん"):
        voices.make_voice(voices.settings({"voice": {"speaker": "ずんだもん"}}, {})).synth("あ。", str(tmp_path / "a"))
    with pytest.raises(voices.EngineUnavailable, match="ささやき"):
        voices.make_voice(voices.settings({"voice": {"speaker": "春日部つむぎ", "style": "なし"}}, {})).synth(
            "あ。", str(tmp_path / "a"))


def test_an_engine_that_is_off_means_try_later(tmp_path, monkeypatch):
    def refuse(*a, **kw):
        raise requests.ConnectionError("refused")
    monkeypatch.setattr(voices.requests, "request", refuse)
    with pytest.raises(voices.EngineUnavailable, match="VOICEVOX"):
        voices.make_voice(voices.settings({}, {})).synth("あ。", str(tmp_path / "a"))


def test_check_reads_one_sentence_with_the_station_voice(tmp_path, monkeypatch):
    (tmp_path / "station.json").write_text('{"voice": {"speaker": "春日部つむぎ"}}', encoding="utf-8")

    def synth(self, text, path):
        with open(path, "wb") as f:
            f.write(b"RIFF" + b"\x00" * 2000)
    monkeypatch.setattr(voices.Voicevox, "synth", synth)
    assert "春日部つむぎ" in voices.check(str(tmp_path), {}, str(tmp_path / "c.wav"))


def test_check_fails_on_a_too_short_voice(tmp_path, calls):
    (tmp_path / "station.json").write_text('{"voice": {"speaker": "春日部つむぎ"}}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="短すぎる"):
        voices.check(str(tmp_path), {}, str(tmp_path / "c.wav"))   # the fake engine answers 8 bytes


def test_streaming_talk_styles_can_read(tmp_path, monkeypatch):
    """Newer engines mark talking styles "streaming_talk" (they read like "talk"); singing styles are left out."""
    speakers = [{"name": "小夜/SAYO", "speaker_uuid": "u-sayo",
                 "styles": [{"name": "ハミング", "id": 3001, "type": "frame_decode"},
                            {"name": "ノーマル", "id": 46, "type": "streaming_talk"}]}]
    seen = []

    def fake(method, url, timeout=None, **kw):
        seen.append(kw)
        if url.endswith("/speakers"):
            return FakeResponse(json_data=speakers)
        return FakeResponse(json_data={}, content=b"RIFF")
    monkeypatch.setattr(voices.requests, "request", fake)
    voices.make_voice(voices.settings({"voice": {"speaker": "小夜/SAYO"}}, {})).synth("あ。", str(tmp_path / "a"))
    assert seen[1]["params"]["speaker"] == 46
