# Video Renderer (free: edge-tts + Chromium + ffmpeg, runs on GitHub Actions)

Takes the scene plan produced by the "Daily Tech Video Agent" flow and renders an animated, narrated MP4.

## What changed in v2
- **6 scene types**: `diagram`, `sequence` (sequence diagram), `compare` (A vs B, scale up vs scale out), `analogy` (real life = tech), `stack` (layers), `code` (typed code).
- **Real vector icons**: all 2,465 Lucide icons are bundled offline in `icons.json` (ISC licence). Any Lucide name works, e.g. `chef-hat`, `cooking-pot`, `database`.
- **Voice**: the narration is split at every comma, colon, full stop, `?` and `!`. Each clause is synthesised separately with its own speed and pitch (open clauses lift, statements fall, questions rise, exclamations punch), TTS dead air is trimmed, and an exact pause that matches the punctuation is added (comma short, full stop longer). Loudness is evened out at the end. Good punctuation in the script now directly means good pacing.
- Scene length follows the real speech length, so there is no dead air.

## Setup
Upload everything in this folder to your **public** GitHub repo (keep `.github/workflows/render.yml`). Token and secrets are unchanged.

## Test it
Each render now produces `video.mp4` (full quality, for YouTube and Instagram), `preview.mp4` (about 540 px wide, small, for the Telegram approval) and `thumb.jpg`.

Actions tab > "Render video" > Run workflow. Paste the contents of `sample_scenes.json` into `scenes_json`, any number for `row_id`. About 6 to 12 minutes later the MP4 appears under Releases.
Note: GitHub limits workflow inputs to 65,535 characters in total, so keep `scenes_json` compact.

## Local run
    pip install -r requirements.txt && python -m playwright install chromium
    python render.py --scenes sample_scenes.json --out out/video.mp4
Needs ffmpeg installed.

## Options (env vars)
- `VIDEO_FORMAT` default `portrait` (1080x1920). `landscape` gives 1920x1080.
- `TTS_VOICE_HI` default `hi-IN-MadhurNeural`. Try `hi-IN-SwaraNeural` for a female voice.
- `TTS_VOICE_EN` default `en-IN-NeerjaNeural` (only used when a scene has no `narration_tts`).
- `TTS_RATE_OFFSET` extra speed in percent, default 0.
- Pauses follow the punctuation (seconds): `GAP_COMMA` 0.32, `GAP_SENTENCE` 0.65 (full stop and danda), `GAP_QUESTION` 0.70, `GAP_EXCLAIM` 0.55, `PAD_END` 0.25 at the end of a scene. `GAP_SCALE` (default 1.0) multiplies all of them: 1.2 = 20% longer pauses. `MAX_INNER_PAUSE` 0.35 and `SILENCE_DB` -42dB control the dead-air trimming.
- `PITCH_SCALE` default 1.0: how expressive the voice is. 0 = flat, 1.5 = more expressive. Try 1.3 if it still sounds flat.
- `FPS` default 24.

## Scene format
Common fields: `type`, `delivery` (hook, normal, question, emphasis, recap, outro), `duration_sec`, `narration_hinglish` (Roman, shown as captions), `narration_tts` (Hindi in Devanagari + English terms, used for the voice), `on_screen_text`, `layer`, `visual`.
Every `at` is seconds from the scene start; if omitted, items are spaced evenly. Timing is stretched to the real voice length.

- `diagram`: `visual.nodes` `{id,label,icon,x,y,at}` (x,y percent) and `visual.steps`: `link`, `packet`, `highlight`, `message`, `grow` (node,to), `badge` (node,label).
- `sequence`: `visual.actors` `{id,label,icon}` (max 5), `messages` `{from,to,label,kind:"call"|"return",at}`, `notes` `{actor,label,at}`.
- `compare`: `visual.left` / `visual.right` `{title,icon,count,grow,hub:{icon,label},badge,bullets[3],color}`.
- `analogy`: `visual.pairs` (max 4) `{real:{icon,label}, tech:{icon,label}, at}`, optional `real_title`, `tech_title`.
- `stack`: `visual.layers` (max 6) `{label,detail,icon,at}`, `direction` "down" or "up".
- `code`: `visual.lines` (max 9, under 34 chars each), `highlight` (1-based line numbers), `title`.
