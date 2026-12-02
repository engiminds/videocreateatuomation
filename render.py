#!/usr/bin/env python3
"""Render an animated explainer video from a scenes JSON.
Free stack: edge-tts (voice) + Chromium (frames) + ffmpeg (audio clean-up and mux)."""
import argparse, asyncio, json, os, pathlib, re, shutil, subprocess, sys

import edge_tts
from playwright.async_api import async_playwright

HERE = pathlib.Path(__file__).parent.resolve()
VOICE_HI = os.environ.get("TTS_VOICE_HI", "hi-IN-MadhurNeural")   # natural Hindi voice, reads English words well
VOICE_EN = os.environ.get("TTS_VOICE_EN", "en-IN-NeerjaNeural")   # fallback when a scene has no Devanagari script
RATE_OFFSET = int(os.environ.get("TTS_RATE_OFFSET", "0"))
PITCH_SCALE = float(os.environ.get("PITCH_SCALE", "1.0"))        # 0 = flat voice, 1 = default, 1.5 = more expressive        # extra % speed on top of the per-sentence delivery
FPS = int(os.environ.get("FPS", "24"))
FORMAT = os.environ.get("VIDEO_FORMAT", "portrait")              # portrait (1080x1920) or landscape (1920x1080)
SILENCE_DB = os.environ.get("SILENCE_DB", "-42dB")               # below this level counts as silence
# pause after each piece of punctuation (seconds). A comma is a clear breath, a full stop is a real stop.
# GAP_SCALE stretches or shrinks all of them at once (1.2 = 20% longer pauses, 0.8 = 20% shorter).
GAP_SCALE = float(os.environ.get("GAP_SCALE", "1.0"))
GAPS = {k: v * GAP_SCALE for k, v in {
    ",": float(os.environ.get("GAP_COMMA", "0.32")),
    ";": 0.40, ":": 0.40, "\u2014": 0.42, "\u2013": 0.42, "\u2026": 0.55,
    ".": float(os.environ.get("GAP_SENTENCE", "0.65")),
    "\u0964": float(os.environ.get("GAP_SENTENCE", "0.65")),     # Hindi danda
    "!": float(os.environ.get("GAP_EXCLAIM", "0.55")),
    "?": float(os.environ.get("GAP_QUESTION", "0.70")),
}.items()}
PAD_END = float(os.environ.get("PAD_END", "0.25"))               # breathing room at the end of a scene
MAX_INNER_PAUSE = float(os.environ.get("MAX_INNER_PAUSE", "0.35"))  # only dead air longer than this inside one clip is shortened
CHROMIUM_PATH = os.environ.get("CHROMIUM_PATH")                  # only for local testing
W, H = (1080, 1920) if FORMAT == "portrait" else (1920, 1080)

# delivery -> (rate %, pitch Hz). Gemini tags each scene; sentences then vary around it.
DELIVERY = {
    "hook": (10, 3), "normal": (4, 0), "question": (4, 1), "emphasis": (0, 2),
    "recap": (-3, -1), "outro": (2, 2),
}
SCENE_TYPES = {"diagram", "sequence", "compare", "analogy", "stack", "code"}


def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        print("COMMAND FAILED:", " ".join(cmd), flush=True)
        print(r.stderr[-3000:], flush=True)
        raise SystemExit(r.returncode)


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True).stdout.strip()
    return float(out)


# ------------------------------------------------------------------ scenes
def normalize_scenes(scenes):
    for sc in scenes:
        sc["duration_sec"] = float(sc.get("duration_sec") or 7)
        typ = str(sc.get("type") or "diagram").lower()
        sc["type"] = typ if typ in SCENE_TYPES else "diagram"
        vis = sc.get("visual") or sc.get("diagram") or {}
        if sc["type"] == "diagram":
            steps = vis.get("steps") or []
            dur = sc["duration_sec"]
            if any(st.get("at") is None for st in steps):   # Gemini sometimes omits timings
                gap = max(dur - 2.0, 2.0) / (len(steps) + 0.5)
                for i, st in enumerate(steps):
                    if st.get("at") is None:
                        st["at"] = round(1.0 + i * gap, 2)
            vis = {"nodes": vis.get("nodes") or [], "steps": steps}
        sc["visual"] = vis
        sc.pop("diagram", None)
    return scenes


# ------------------------------------------------------------------ voice
SENT_END = set("\u0964.!?")
CLAUSE_END = set(",;:\u2014\u2013\u2026")
TRAIL = "\"'\u201d\u2019)]}"


def end_mark(piece):
    """Punctuation character that ends a piece (ignoring closing quotes/brackets), or ''."""
    s = piece.rstrip().rstrip(TRAIL)
    return s[-1] if s and (s[-1] in SENT_END or s[-1] in CLAUSE_END) else ""


def split_clauses(text):
    """Split narration at every comma, colon, dash, full stop, ? and ! so each pause is a real, timed pause.
    The punctuation stays on the clause text, which also gives the voice the right intonation."""
    raw = [x.strip() for x in re.split(r"(?<=[,;:\u2014\u2013\u2026\u0964.!?])\s+", text.strip()) if x.strip()]
    pieces = []
    for x in raw:                      # a piece with no letters at all (e.g. a lone "...") joins the previous one
        if pieces and not re.search(r"\w", x):
            pieces[-1] += " " + x
        else:
            pieces.append(x)
    clauses, sent_i = [], 0
    for x in pieces:
        mark = end_mark(x)
        clauses.append({"text": x, "end": mark or ".", "sent_i": sent_i})
        if not mark or mark in SENT_END:
            sent_i += 1
    for c in clauses:                  # position of each clause inside its sentence
        same = [d for d in clauses if d["sent_i"] == c["sent_i"]]
        c["clause_i"], c["clause_n"] = same.index(c), len(same)
    return clauses or [{"text": text.strip() or ".", "end": ".", "sent_i": 0, "clause_i": 0, "clause_n": 1}]


def prosody(delivery, c, scene_i):
    """Rate/pitch for one clause. The scene's delivery sets the base; the clause then shapes the contour:
    open clauses lift (the speaker is going on), statements fall at the end, questions rise, exclamations punch,
    and one-word openers like 'Dekho,' get a little emphasis."""
    rate, pitch = DELIVERY.get(str(delivery or "normal").lower(), DELIVERY["normal"])
    first, last = c["clause_i"] == 0, c["clause_i"] == c["clause_n"] - 1
    if not last:
        pitch += 4; rate += 2                      # continuation: stays up, nothing is finished yet
        if len(c["text"].split()) <= 2:
            pitch += 4; rate -= 5                  # short opener / discourse marker: slower, brighter
    elif c["end"] == "?":
        pitch += 12                                # question: clearly rising
    elif c["end"] == "!":
        pitch += 6; rate += 6                      # exclamation: lively
    else:
        pitch -= 5; rate -= 4                      # statement: settles down
    if c["clause_n"] > 1 and first:
        pitch += 2
    seed = scene_i * 3 + c["sent_i"] * 5 + c["clause_i"] * 2   # deterministic wobble so no two sentences match
    pitch += seed % 7 - 3
    rate += (seed * 2 + 1) % 5 - 2 + RATE_OFFSET
    pitch = round(pitch * PITCH_SCALE)
    pitch = max(-30, min(30, pitch)); rate = max(-25, min(30, rate))
    return f"{rate:+d}%", f"{pitch:+d}Hz"


async def synth(text, voice, rate, pitch, out):
    last = None
    for attempt in range(4):
        try:
            await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(out)
            return
        except Exception as e:          # network hiccup, or a voice that rejects the pitch value
            last = e
            if attempt == 1:
                pitch = "+0Hz"
            await asyncio.sleep(1.5 * (attempt + 1))
    raise last


def clean_clip(src, dst, gap):
    """Trim the TTS dead air at both ends (and any very long gap inside), then add exactly `gap` seconds of silence."""
    af = (f"silenceremove=start_periods=1:start_threshold={SILENCE_DB}:start_silence=0.02,areverse,"
          f"silenceremove=start_periods=1:start_threshold={SILENCE_DB}:start_silence=0.04,areverse,"
          f"silenceremove=stop_periods=-1:stop_duration={MAX_INNER_PAUSE}:stop_threshold={SILENCE_DB}:stop_silence=0.05,"
          f"apad=pad_dur={max(gap - 0.05, 0.0):.3f}")   # ffmpeg keeps ~0.05s of tail, so subtract it
    run(["ffmpeg", "-y", "-i", str(src), "-af", af, "-ar", "44100", "-ac", "2", str(dst)])


async def make_voice(scenes, work):
    for i, sc in enumerate(scenes):
        tts_text = (sc.get("narration_tts") or "").strip()
        text = tts_text or (sc.get("narration_hinglish") or "").strip() or "."
        voice = VOICE_HI if tts_text else VOICE_EN
        if not tts_text:
            print(f"scene {i + 1}: no narration_tts, using {VOICE_EN} on the Roman text", flush=True)
        clauses = split_clauses(text)
        lst = work / f"scene_{i:02d}_list.txt"
        with open(lst, "w") as fh:
            for j, c in enumerate(clauses):
                raw = work / f"p_{i:02d}_{j:02d}.mp3"
                wav = work / f"p_{i:02d}_{j:02d}.wav"
                rate, pitch = prosody(sc.get("delivery"), c, i)
                await synth(c["text"], voice, rate, pitch, str(raw))
                gap = PAD_END if j == len(clauses) - 1 else GAPS.get(c["end"], GAPS["."])
                clean_clip(raw, wav, gap)
                fh.write(f"file '{wav.resolve()}'\n")
        seg = work / f"seg_{i:02d}.wav"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(seg)])
        total = probe(seg)
        sc["_seg"] = str(seg)
        sc["_total"] = max(total, 2.4)
        sc["caption_sec"] = max(total - PAD_END, 1.0)
        print(f"scene {i + 1} [{sc['type']}/{sc.get('delivery', 'normal')}]: {len(clauses)} clauses, {total:.1f}s", flush=True)


def build_audio(scenes, work):
    lst = work / "audio_list.txt"
    with open(lst, "w") as fh:
        for i, sc in enumerate(scenes):
            seg = pathlib.Path(sc["_seg"])
            if sc["_total"] > probe(seg) + 0.01:      # scene shorter than the minimum: pad with silence
                padded = work / f"seg_{i:02d}_pad.wav"
                run(["ffmpeg", "-y", "-i", str(seg), "-af", f"apad=whole_dur={sc['_total']:.3f}", str(padded)])
                seg = padded
            fh.write(f"file '{seg.resolve()}'\n")
    joined = work / "joined.wav"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    full = work / "full.wav"
    # even out phrase-to-phrase loudness, gentle compression, then broadcast-style loudness for Shorts/Reels
    run(["ffmpeg", "-y", "-i", str(joined), "-af",
         "highpass=f=70,dynaudnorm=f=200:g=7:p=0.9,acompressor=threshold=-20dB:ratio=2.2:attack=8:release=90:makeup=2,"
         "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "44100", "-ac", "2", str(full)])
    return full


# ------------------------------------------------------------------ frames
async def make_frames(scenes, frames):
    async with async_playwright() as p:
        launch = {"executable_path": CHROMIUM_PATH, "args": ["--no-sandbox", "--disable-gpu"]} if CHROMIUM_PATH else {}
        browser = await p.chromium.launch(**launch)
        page = await browser.new_page(viewport={"width": W, "height": H})
        page.on("pageerror", lambda e: print("PAGE ERROR:", e, flush=True))
        await page.goto(f"file://{HERE / 'player.html'}?w={W}&h={H}")
        await page.wait_for_function("window.__ready === true")
        icons = json.load(open(HERE / "icons.json", encoding="utf-8"))
        await page.evaluate("ic => window.setIcons(ic)", icons)
        clean = [{k: v for k, v in sc.items() if not k.startswith("_")} for sc in scenes]
        await page.evaluate("s => window.setScenes(s)", clean)
        missing = await page.evaluate("window.__missing")
        if missing:
            print("icons not found (fell back to 'box'):", missing, flush=True)
        n = 0
        for i, sc in enumerate(scenes):
            count = int(round(sc["_total"] * FPS))
            for f in range(count):
                await page.evaluate("([i, t, total]) => window.renderAt(i, t, total)", [i, f / FPS, sc["_total"]])
                await page.screenshot(path=str(frames / f"{n:06d}.jpg"), type="jpeg", quality=88)
                n += 1
            err = await page.evaluate("window.__err || null")
            if err:
                print(f"scene {i + 1} drawing error: {err}", flush=True)
                await page.evaluate("window.__err = null")
            print(f"scene {i + 1}/{len(scenes)} frames done ({n} total)", flush=True)
        await browser.close()
    return n


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenes", required=True)
    ap.add_argument("--out", default="out/video.mp4")
    args = ap.parse_args()
    scenes = json.load(open(args.scenes, encoding="utf-8"))
    if isinstance(scenes, dict):
        scenes = scenes.get("scenes", [])
    if not scenes:
        sys.exit("No scenes found")
    scenes = normalize_scenes(scenes)
    out = pathlib.Path(args.out); out.parent.mkdir(parents=True, exist_ok=True)
    work = pathlib.Path("work"); frames = work / "frames"
    shutil.rmtree(work, ignore_errors=True); frames.mkdir(parents=True)

    await make_voice(scenes, work)
    total_frames = await make_frames(scenes, frames)
    audio = build_audio(scenes, work)
    run(["ffmpeg", "-y", "-framerate", str(FPS), "-i", str(frames / "%06d.jpg"), "-i", str(audio),
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "medium", "-crf", "20",
         "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-shortest", str(out)])
    # small preview (a few MB) for the Telegram approval message: bots and the automation tool handle small files best
    pw = 540 if FORMAT == "portrait" else 960
    run(["ffmpeg", "-y", "-i", str(out), "-vf", f"scale={pw}:-2", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", os.environ.get("PREVIEW_CRF", "28"), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
         "-movflags", "+faststart", str(out.parent / "preview.mp4")])
    thumb_idx = min(total_frames - 1, int(FPS * 4))
    shutil.copy(frames / f"{thumb_idx:06d}.jpg", out.parent / "thumb.jpg")
    secs = sum(s["_total"] for s in scenes)
    json.dump({"duration_sec": round(secs, 1), "scenes": len(scenes),
               "types": sorted({s["type"] for s in scenes})}, open(out.parent / "meta.json", "w"))
    print(f"Done: {out} ({secs:.0f}s)")


if __name__ == "__main__":
    asyncio.run(main())
