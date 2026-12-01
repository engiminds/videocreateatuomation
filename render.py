#!/usr/bin/env python3
"""Render an animated explainer video from a scenes JSON.
Free stack: edge-tts (voice) + Chromium (frames) + ffmpeg (audio clean-up and mux)."""
import argparse, asyncio, json, os, pathlib, re, shutil, subprocess, sys

import edge_tts
from playwright.async_api import async_playwright

HERE = pathlib.Path(__file__).parent.resolve()
VOICE_HI = os.environ.get("TTS_VOICE_HI", "hi-IN-MadhurNeural")   # natural Hindi voice, reads English words well
VOICE_EN = os.environ.get("TTS_VOICE_EN", "en-IN-NeerjaNeural")   # fallback when a scene has no Devanagari script
RATE_OFFSET = int(os.environ.get("TTS_RATE_OFFSET", "0"))        # extra % speed on top of the per-sentence delivery
FPS = int(os.environ.get("FPS", "24"))
FORMAT = os.environ.get("VIDEO_FORMAT", "portrait")              # portrait (1080x1920) or landscape (1920x1080)
SILENCE_DB = os.environ.get("SILENCE_DB", "-42dB")               # below this level counts as silence
GAP_SENTENCE = float(os.environ.get("GAP_SENTENCE", "0.20"))     # natural pause after a sentence
GAP_QUESTION = float(os.environ.get("GAP_QUESTION", "0.28"))     # slightly longer after a question
PAD_END = float(os.environ.get("PAD_END", "0.16"))               # breathing room at the end of a scene
MAX_INNER_PAUSE = float(os.environ.get("MAX_INNER_PAUSE", "0.18"))  # pauses inside a sentence longer than this get cut down to about 0.23s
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
def split_phrases(text):
    parts = [p.strip() for p in re.split(r"(?<=[।.!?…])\s+", text.strip()) if p.strip()]
    merged = []
    for p in parts:
        if merged and len(re.sub(r"\W", "", p)) < 8:
            merged[-1] += " " + p
        else:
            merged.append(p)
    return merged or [text.strip() or "."]


def prosody(delivery, text, idx, n, scene_i=0):
    """Rate/pitch for one sentence: scene delivery + rising questions, lively '!' and a falling close."""
    rate, pitch = DELIVERY.get(str(delivery or "normal").lower(), DELIVERY["normal"])
    t = text.strip()
    if t.endswith("?"):
        pitch += 5; rate += 1
    elif t.endswith("!"):
        pitch += 3; rate += 6
    if n > 1 and idx == 0:
        pitch += 2
    if n > 1 and idx == n - 1:
        rate -= 4; pitch -= 2
    seed = scene_i * 3 + idx * 7     # small deterministic wobble per scene/sentence so it never sounds metronomic
    pitch += seed % 5 - 2
    rate += (seed * 2 + 1) % 5 - 2 + RATE_OFFSET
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
    """Trim leading/trailing silence, shorten long inner pauses, then add one exact natural gap."""
    sil = f"start_periods=1:start_threshold={SILENCE_DB}:start_silence=0.02"
    af = (f"silenceremove={sil},areverse,"
          f"silenceremove=start_periods=1:start_threshold={SILENCE_DB}:start_silence=0.04,areverse,"
          f"silenceremove=stop_periods=-1:stop_duration={MAX_INNER_PAUSE}:stop_threshold={SILENCE_DB}:stop_silence=0.05,"
          f"apad=pad_dur={gap:.3f}")
    run(["ffmpeg", "-y", "-i", str(src), "-af", af, "-ar", "44100", "-ac", "2", str(dst)])


async def make_voice(scenes, work):
    for i, sc in enumerate(scenes):
        tts_text = (sc.get("narration_tts") or "").strip()
        text = tts_text or (sc.get("narration_hinglish") or "").strip() or "."
        voice = VOICE_HI if tts_text else VOICE_EN
        if not tts_text:
            print(f"scene {i + 1}: no narration_tts, using {VOICE_EN} on the Roman text", flush=True)
        phrases = split_phrases(text)
        lst = work / f"scene_{i:02d}_list.txt"
        with open(lst, "w") as fh:
            for j, ph in enumerate(phrases):
                raw = work / f"p_{i:02d}_{j:02d}.mp3"
                wav = work / f"p_{i:02d}_{j:02d}.wav"
                rate, pitch = prosody(sc.get("delivery"), ph, j, len(phrases), i)
                await synth(ph, voice, rate, pitch, str(raw))
                last = j == len(phrases) - 1
                gap = PAD_END if last else (GAP_QUESTION if ph.endswith("?") else GAP_SENTENCE)
                clean_clip(raw, wav, gap)
                fh.write(f"file '{wav.resolve()}'\n")
        seg = work / f"seg_{i:02d}.wav"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(seg)])
        total = probe(seg)
        sc["_seg"] = str(seg)
        sc["_total"] = max(total, 2.4)
        sc["caption_sec"] = max(total - PAD_END, 1.0)
        print(f"scene {i + 1} [{sc['type']}/{sc.get('delivery', 'normal')}]: {len(phrases)} sentences, {total:.1f}s", flush=True)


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
    thumb_idx = min(total_frames - 1, int(FPS * 4))
    shutil.copy(frames / f"{thumb_idx:06d}.jpg", out.parent / "thumb.jpg")
    secs = sum(s["_total"] for s in scenes)
    json.dump({"duration_sec": round(secs, 1), "scenes": len(scenes),
               "types": sorted({s["type"] for s in scenes})}, open(out.parent / "meta.json", "w"))
    print(f"Done: {out} ({secs:.0f}s)")


if __name__ == "__main__":
    asyncio.run(main())
