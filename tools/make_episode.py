"""Make an episode from a draft script: the voice, the timings, the link cards, and its place in the station.

An agent (or a person) writes a draft into inbox/ (see docs/script-brief.md): the script without timings. This
  1. checks the draft (and fails with a clear message instead of making a broken episode)
  2. fills in each news item's link card from the article's own share tags (OGP), where the draft has none
  3. reads each sentence's "say" with the voice engine, one sentence at a time, so each sentence's start and end
     are known exactly (no speech recognition needed)
  4. joins them into one mp3 with the station's spacing and loudness, and writes lines_timed / segments
  5. writes episodes/<date>-<lang>.json and audio/<date>-<lang>.mp3, adds the episode to episodes.json, and moves
     the draft to inbox/done/ (a draft that cannot be used goes to inbox/failed/ with the reason next to it)

usage: python tools/make_episode.py [DRAFT ...] [--watch] [--tts voicevox|coeiroink|silent] [--force]
  no DRAFT     every draft in inbox/
  --watch      keep looking at inbox/ (every 30 s) and make each draft that arrives
  --tts        the voice engine (default: station.json "voice"; see tools/voices.py). silent: no voice, for trying
  --force      replace an episode that is already in the station
Needs ffmpeg, and the voice engine running.
"""
import datetime
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import wave

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tools/ (python -I leaves it out on newer Pythons)
from voices import SR, EngineUnavailable, make_voice, settings, write_pcm  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
FORMAT = "monoradio/news-1"
LANGS = ("ja",)                      # the voice engines here (VOICEVOX, COEIROINK) speak Japanese
# the station's audio: SR (24 kHz) mono, 96 kbps, -16 LUFS (as ものラジオ)
BITRATE, LOUDNESS = "96k", -16
LEAD, GAP_LINE, GAP_PART, TAIL = 0.6, 0.25, 1.05, 2.05   # seconds of silence: before, between lines, parts, after
WATCH_EVERY = 30
HTTP_TIMEOUT = 15
UA = "Mozilla/5.0 (compatible; myradio-link-card)"


class DraftError(ValueError):
    """The draft cannot become an episode; the message says why."""


# ---------- the draft ----------
def as_line(line, where):
    if isinstance(line, str) and line.strip():
        return {"say": line.strip(), "show": line.strip()}
    if isinstance(line, dict) and str(line.get("say", "")).strip() and str(line.get("show", "")).strip():
        return {"say": line["say"].strip(), "show": line["show"].strip()}
    raise DraftError(f"{where}: 話す文は {{\"say\": 読み上げ用, \"show\": 字幕用}} で、どちらも空にしない")


def lines_of(value, where):
    if not isinstance(value, list) or not value:
        raise DraftError(f"{where}: 話す文の並び（1 つ以上）が要る")
    return [as_line(x, f"{where}[{i}]") for i, x in enumerate(value)]


def check_news(n, j):
    where = f"news[{j}]"
    if not isinstance(n, dict):
        raise DraftError(f"{where}: オブジェクトにする")
    for key in ("label", "url"):
        if not str(n.get(key, "")).strip():
            raise DraftError(f"{where}.{key} が空")
    if not re.match(r"https?://", n["url"]):
        raise DraftError(f"{where}.url は http(s) の URL にする（出典は必ず付ける）")
    points = n.get("points")
    if not isinstance(points, list) or not points or not all(isinstance(p, str) and p.strip() for p in points):
        raise DraftError(f"{where}.points: 要点（文字）の並びが要る")
    details = n.get("details")
    if details is not None and (not isinstance(details, list) or len(details) != len(points)):
        raise DraftError(f"{where}.details は points と同じ数にする（ない要点は null）")
    return {**n, "lines": lines_of(n.get("lines"), f"{where}.lines")}


def load_draft(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise DraftError(f"JSON として読めない：{e}") from e
    if not isinstance(d, dict):
        raise DraftError("いちばん外側はオブジェクト（{ … }）にする")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(d.get("date", ""))):
        raise DraftError("date は YYYY-MM-DD にする")
    lang = d.get("lang", "ja")
    if lang not in LANGS:
        raise DraftError(f"lang は {', '.join(LANGS)} のどれか（声が話せる言語）")
    if not str(d.get("title", "")).strip():
        raise DraftError("title が空")
    news = d.get("news")
    if not isinstance(news, list) or not news:
        raise DraftError("news（ニュースの並び）が要る")
    out = {**d, "lang": lang, "opening": lines_of(d.get("opening"), "opening"),
           "news": [check_news(n, j) for j, n in enumerate(news)], "closing": lines_of(d.get("closing"), "closing")}
    hl = d.get("highlight")
    if hl is not None and not (isinstance(hl, int) and 0 <= hl < len(news)):
        raise DraftError("highlight は news の番号（0 から）にする")
    return out


def warnings_of(ep):
    """Things that still make an episode, but may sound or read wrong."""
    out = []
    for i, line in enumerate(all_lines(ep)):
        if re.search(r"[A-Za-z]{2,}", line["say"]):
            out.append(f"{i + 1} 文目の say に英字があります（読み間違えやすい。カタカナに）：{line['say'][:30]}")
    return out


def parts_of(ep):
    """The show's parts in order (opening, each news item, closing), each a list of lines."""
    return [ep["opening"], *[n["lines"] for n in ep["news"]], ep["closing"]]


def all_lines(ep):
    return [line for part in parts_of(ep) for line in part]


# ---------- link cards ----------
class MetaParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta, self.icon, self.title, self._in_title = {}, None, "", False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): v or "" for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a:
                self.meta.setdefault(key, a["content"].strip())
        elif tag == "link" and self.icon is None and "icon" in a.get("rel", "").lower().split():
            self.icon = a.get("href")
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def fetch_link(url):
    """The card for a page: what the site itself offers for sharing. The image is a URL only (never saved)."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=HTTP_TIMEOUT)
        if r.status_code >= 400:
            return {"url": url, "error": "HTTPError", "status": r.status_code}
        p = MetaParser()
        p.feed(r.text[:500_000])
    except requests.RequestException as e:
        return {"url": url, "error": type(e).__name__}
    m, base = p.meta, r.url
    absolute = lambda u: urllib.parse.urljoin(base, u) if u else None
    card = {"url": url, "title": m.get("og:title") or m.get("twitter:title") or p.title.strip(),
            "site": m.get("og:site_name") or urllib.parse.urlparse(base).hostname,
            "description": m.get("og:description") or m.get("description"),
            "image": absolute(m.get("og:image") or m.get("twitter:image")), "icon": absolute(p.icon)}
    return {k: v for k, v in card.items() if v}


def fill_links(ep):
    return {**ep, "news": [n if n.get("link") else {**n, "link": fetch_link(n["url"])} for n in ep["news"]]}


# ---------- the voice ----------
def ffmpeg(*args):
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"ffmpeg: {r.stderr.strip()[:300]}")


def read_clip(path, work):
    """The clip as 24 kHz mono 16-bit PCM, whatever the engine gave."""
    norm = os.path.join(work, "n_" + os.path.basename(path))
    ffmpeg("-i", path, "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le", norm)
    with wave.open(norm, "rb") as w:
        return w.readframes(w.getnframes())


def timeline(parts_frames):
    """Where each line starts and ends, in frames, with the station's spacing; and the whole length."""
    t, out = round(LEAD * SR), []
    for p, frames in enumerate(parts_frames):
        for i, n in enumerate(frames):
            if out:
                t += round((GAP_LINE if i else GAP_PART) * SR)
            out.append((p, t, t + n))
            t += n
    return out, t + round(TAIL * SR)


def build_audio(ep, tts, mp3_path, log):
    parts = parts_of(ep)
    with tempfile.TemporaryDirectory() as work:
        pcm = []
        for p, part in enumerate(parts):
            for i, line in enumerate(part):
                raw = os.path.join(work, f"{p:02d}_{i:02d}.wav")
                tts.synth(line["say"], raw)
                pcm.append(read_clip(raw, work))
            log(f"  声：{p + 1}/{len(parts)} パート")
        sizes, k = [], 0
        for part in parts:
            sizes.append([len(pcm[k + i]) // 2 for i in range(len(part))])
            k += len(part)
        spans, total = timeline(sizes)
        out = bytearray(total * 2)
        for (_, start, _), clip in zip(spans, pcm):
            out[start * 2:start * 2 + len(clip)] = clip
        joined = os.path.join(work, "all.wav")
        write_pcm(joined, bytes(out))
        tmp_mp3 = os.path.join(work, "out.mp3")
        ffmpeg("-i", joined, "-af", f"loudnorm=I={LOUDNESS}:TP=-1.5:LRA=11", "-ar", str(SR), "-ac", "1",
               "-c:a", "libmp3lame", "-b:a", BITRATE, tmp_mp3)
        shutil.move(tmp_mp3, mp3_path)
    return spans, total


def timings(ep, spans, total):
    sec = lambda f: round(f / SR, 3)
    lines = all_lines(ep)
    lines_timed = [{"start": sec(s), "end": sec(e), "show": line["show"], "part": p}
                   for (p, s, e), line in zip(spans, lines)]
    starts = [next(s for p, s, _ in spans if p == k) for k in range(len(parts_of(ep)))]
    kinds = ["opening", *["news"] * len(ep["news"]), "closing"]
    segments = [{"kind": kind, "index": (k - 1 if kind == "news" else None), "start": sec(starts[k]),
                 "end": sec(starts[k + 1] if k + 1 < len(starts) else total)} for k, kind in enumerate(kinds)]
    return lines_timed, segments


# ---------- the station ----------
def episode_doc(ep, lines_timed, segments, total):
    doc = {"title": ep["title"].strip(), "opening": ep["opening"], "news": ep["news"], "closing": ep["closing"]}
    if ep.get("highlight") is not None:
        doc["highlight"] = ep["highlight"]
    return {**doc, "format": FORMAT, "date": ep["date"], "lang": ep["lang"], "seconds": round(total / SR, 2),
            "lines_timed": lines_timed, "segments": segments,
            "made_at": datetime.datetime.now().isoformat(timespec="seconds")}


def add_to_list(eps, date, lang, title, seconds, force):
    """episodes.json with this episode in it, newest first (a new list; the old one is not changed)."""
    entry = next((e for e in eps if e.get("date") == date), None)
    if entry and lang in entry and not force:
        raise DraftError(f"{date} の {lang} はもう局にある（作り直すなら --force）")
    item = {"title": title, "seconds": seconds}
    rest = [e for e in eps if e.get("date") != date]
    new = {**(entry or {"date": date}), lang: item}
    return sorted([*rest, new], key=lambda e: e["date"], reverse=True)


def write_text(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def read_list(root):
    with open(os.path.join(root, "episodes.json"), encoding="utf-8") as f:
        return json.load(f)


def make(draft_path, tts, force=False, log=print, root=ROOT):
    ep = load_draft(draft_path)
    name = f"{ep['date']}-{ep['lang']}"
    add_to_list(read_list(root), ep["date"], ep["lang"], ep["title"], 0, force)   # an episode already there: stop now
    for w in warnings_of(ep):
        log("  注意：" + w)
    ep = fill_links(ep)
    os.makedirs(os.path.join(root, "audio"), exist_ok=True)
    spans, total = build_audio(ep, tts, os.path.join(root, "audio", f"{name}.mp3"), log)
    doc = episode_doc(ep, *timings(ep, spans, total), total)
    write_text(os.path.join(root, "episodes", f"{name}.json"), json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
    eps = add_to_list(read_list(root), ep["date"], ep["lang"], doc["title"], doc["seconds"], force)
    write_text(os.path.join(root, "episodes.json"), json.dumps(eps, ensure_ascii=False))
    return name, doc["seconds"]


# ---------- inbox ----------
def move(path, folder, note=None):
    dest_dir = os.path.join(os.path.dirname(path), folder)
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(dest_dir, f"{stamp}_{os.path.basename(path)}")
    shutil.move(path, dest)
    if note:
        write_text(dest + ".txt", note + "\n")
    return dest


def process(paths, tts, force, log, root=ROOT):
    """Make each draft. Returns the reason when the voice engine was not there (the drafts stay for the next try)."""
    for path in paths:
        log(f"{datetime.datetime.now():%H:%M:%S} 原稿：{os.path.basename(path)}")
        try:
            name, seconds = make(path, tts, force, log, root)
        except EngineUnavailable as e:
            log(f"  まだ作れません：{e}（{WATCH_EVERY} 秒ごとに、またためします）")
            return str(e)
        except (DraftError, RuntimeError) as e:
            log(f"  作れませんでした：{e}\n  → inbox/failed/ に移しました（理由も同じ場所に）")
            if os.environ.get("GITHUB_ACTIONS"):   # shown at the top of the run's page on GitHub
                log(f"::error::{os.path.basename(path)}：{e}")
            move(path, "failed", str(e))
            continue
        move(path, "done")
        log(f"  できました：{name}（{seconds} 秒）。スマホで開き直すと出ます")
    return None


def only_watcher(inbox):
    """A lock that only one watcher can hold (two would make the same draft twice). The OS lets go of it when the
    process ends, even after a crash. Returns the open lock file, or None when another watcher has it."""
    f = open(os.path.join(inbox, ".watch.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def main(argv):
    args = [a for i, a in enumerate(argv) if not a.startswith("--") and (i == 0 or argv[i - 1] != "--tts")]
    env = dict(os.environ)
    if "--tts" in argv:
        env["VOICE_ENGINE"] = argv[argv.index("--tts") + 1]
    try:
        with open(os.path.join(ROOT, "station.json"), encoding="utf-8") as f:
            voice = settings(json.load(f), env)
    except (OSError, ValueError) as e:
        print(f"声の設定を読めません：{e}")
        return 2
    print(f"声：{voice['engine']} {voice['speaker'] or ''} {voice['style'] or ''}".rstrip(), flush=True)
    tts, force, inbox = make_voice(voice), "--force" in argv, os.path.join(ROOT, "inbox")
    os.makedirs(inbox, exist_ok=True)
    pending = lambda: sorted(os.path.join(inbox, f) for f in os.listdir(inbox) if f.endswith(".json"))
    if "--watch" not in argv:
        paths = [os.path.abspath(a) for a in args] or pending()
        if not paths:
            print("inbox/ に原稿（.json）がありません")
        return 1 if process(paths, tts, force, print) else 0
    lock = only_watcher(inbox)
    if lock is None:
        print("原稿の待ち受けは、すでに別の画面で動いています", flush=True)
        return 0
    print(f"inbox/ に届く原稿を待っています（{WATCH_EVERY} 秒ごとに確認）：{inbox}", flush=True)
    said = None
    while True:
        lines = []
        waiting = process(pending(), tts, force, lines.append)
        if not (waiting and waiting == said):   # while the engine stays off, say so once, not every 30 seconds
            print("\n".join(lines), flush=True) if lines else None
        said = waiting
        time.sleep(WATCH_EVERY)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)
