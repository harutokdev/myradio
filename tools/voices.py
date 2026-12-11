"""Voice engines for tools/make_episode.py: each reads one sentence into a WAV file.

Which engine and voice: station.json "voice", e.g.
  {"engine": "voicevox", "speaker": "春日部つむぎ", "style": "ノーマル", "speed": 1.1}
and environment variables override it (VOICE_ENGINE, VOICE_URL, VOICE_SPEAKER, VOICE_STYLE, VOICE_SPEED).
  voicevox   VOICEVOX ENGINE (the app, or its engine alone, e.g. the docker image voicevox/voicevox_engine)
  coeiroink  COEIROINK v2 (the app)
  silent     no voice: silence as long as the sentence would roughly take (for trying the steps)
Each voice has its own terms (credit lines such as "VOICEVOX:春日部つむぎ"): put them in station.json "credits".
"""
import os
import wave

import requests

SR = 24000
DEFAULT_URLS = {"voicevox": "http://127.0.0.1:50021", "coeiroink": "http://127.0.0.1:50032"}
DEFAULT_SPEAKERS = {"voicevox": "春日部つむぎ", "coeiroink": "リリンちゃん"}
ENV_KEYS = {"engine": "VOICE_ENGINE", "url": "VOICE_URL", "speaker": "VOICE_SPEAKER", "style": "VOICE_STYLE",
            "speed": "VOICE_SPEED"}
REQUEST_TIMEOUT = 120
TALK_TYPES = ("talk", "streaming_talk")   # styles that read text (newer VOICEVOX ENGINEs say streaming_talk)


class EngineUnavailable(RuntimeError):
    """The voice cannot be made now (the engine is off, or the voice is not installed): try again later."""


def write_pcm(path, pcm, rate=SR):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def settings(station, env):
    """The voice to use: station.json "voice", then the environment over it."""
    s = dict(station.get("voice") or {})
    s.update({k: env[v] for k, v in ENV_KEYS.items() if env.get(v)})
    engine = s.get("engine", "voicevox")
    if engine not in ("voicevox", "coeiroink", "silent"):
        raise ValueError(f"声のエンジン「{engine}」は使えない（voicevox / coeiroink / silent）")
    try:
        speed = float(s.get("speed", 1.0))
    except ValueError as e:
        raise ValueError(f"speed は数（1.0 がふつう）：{s.get('speed')}") from e
    return {"engine": engine, "url": str(s.get("url") or DEFAULT_URLS.get(engine, "")).rstrip("/"),
            "speaker": s.get("speaker") or DEFAULT_SPEAKERS.get(engine), "style": s.get("style"), "speed": speed}


def make_voice(s):
    return {"voicevox": Voicevox, "coeiroink": Coeiroink, "silent": Silent}[s["engine"]](s)


class Engine:
    label = ""

    def __init__(self, s):
        self.url, self.speaker, self.style, self.speed = s["url"], s["speaker"], s["style"], s["speed"]
        self.picked = None

    def call(self, method, path, **kw):
        try:
            r = requests.request(method, self.url + path, timeout=REQUEST_TIMEOUT, **kw)
        except requests.ConnectionError as e:
            raise EngineUnavailable(f"{self.label} につながらない（{self.url}）。{self.label} を起動しておく") from e
        if r.status_code >= 400:
            raise RuntimeError(f"{self.label} {path}: {r.status_code} {r.text[:200]}")
        return r

    def pick(self, speakers, name_key, uuid_key, style_name_key, style_id_key):
        """(speaker id, style id) for the configured speaker and style (the first style when none is named)."""
        sp = next((x for x in speakers if self.speaker in (x.get(name_key), x.get(uuid_key))), None)
        if not sp:
            names = "、".join(x.get(name_key, "?") for x in speakers) or "なし"
            raise EngineUnavailable(f"{self.label} に「{self.speaker}」の声がない（入っている声：{names}）")
        styles = [x for x in sp.get("styles") or [] if x.get("type", "talk") in TALK_TYPES]
        st = next((x for x in styles if x.get(style_name_key) == self.style), None) if self.style else None
        if self.style and not st:
            names = "、".join(x.get(style_name_key, "?") for x in styles)
            raise EngineUnavailable(f"「{self.speaker}」にスタイル「{self.style}」がない（あるスタイル：{names}）")
        st = st or (styles[0] if styles else None)
        if not st:
            raise EngineUnavailable(f"「{self.speaker}」に話す声のスタイルがない")
        return sp.get(uuid_key), st[style_id_key]


class Voicevox(Engine):
    """VOICEVOX ENGINE: /audio_query makes the reading (accents, lengths), /synthesis reads it."""
    label = "VOICEVOX"

    def synth(self, text, out_path):
        self.picked = self.picked or self.pick(self.call("GET", "/speakers").json(), "name", "speaker_uuid",
                                               "name", "id")
        style = self.picked[1]
        query = self.call("POST", "/audio_query", params={"text": text, "speaker": style}).json()
        query.update({"speedScale": self.speed, "outputSamplingRate": SR, "outputStereo": False,
                      "prePhonemeLength": 0.05, "postPhonemeLength": 0.05})
        with open(out_path, "wb") as f:
            f.write(self.call("POST", "/synthesis", params={"speaker": style}, json=query).content)


class Coeiroink(Engine):
    """COEIROINK v2: /v1/estimate_prosody makes the reading, /v1/synthesis reads it."""
    label = "COEIROINK"

    def synth(self, text, out_path):
        self.picked = self.picked or self.pick(self.call("GET", "/v1/speakers").json(), "speakerName",
                                               "speakerUuid", "styleName", "styleId")
        uuid, style = self.picked
        prosody = self.call("POST", "/v1/estimate_prosody", json={"text": text}).json()["detail"]
        body = {"speakerUuid": uuid, "styleId": style, "text": text, "prosodyDetail": prosody,
                "speedScale": self.speed, "volumeScale": 1.0, "pitchScale": 0.0, "intonationScale": 1.0,
                "prePhonemeLength": 0.05, "postPhonemeLength": 0.05, "outputSamplingRate": SR}
        with open(out_path, "wb") as f:
            f.write(self.call("POST", "/v1/synthesis", json=body).content)


class Silent:
    """No voice: silence as long as the sentence would roughly take."""
    label = "silent"

    def __init__(self, s=None):
        pass

    def synth(self, text, out_path):
        write_pcm(out_path, b"\x00\x00" * int(SR * (0.3 + 0.13 * len(text))))


CHECK_TEXT = "おはようございます。声の確認です。"
MIN_WAV_BYTES = 1000


def check(root, env, out_path):
    """Read one sentence with the station's voice: say what is wrong (engine off, voice missing) before any draft."""
    import json
    with open(os.path.join(root, "station.json"), encoding="utf-8") as f:
        s = settings(json.load(f), env)
    make_voice(s).synth(CHECK_TEXT, out_path)
    size = os.path.getsize(out_path)
    if size < MIN_WAV_BYTES:
        raise RuntimeError(f"{s['engine']} の声が短すぎる（{size} バイト）")
    return f"声の確認 OK：{s['engine']} {s['speaker'] or ''}（{size} バイト）"


if __name__ == "__main__":
    import sys
    import tempfile
    if sys.argv[1:] != ["--check"]:
        print("usage: python tools/voices.py --check")
        sys.exit(2)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            print(check(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."), dict(os.environ),
                        os.path.join(tmp, "check.wav")))
        except (EngineUnavailable, RuntimeError, ValueError, OSError) as e:
            print(f"::error::声を作れません：{e}" if os.environ.get("GITHUB_ACTIONS") else f"声を作れません：{e}")
            sys.exit(1)
