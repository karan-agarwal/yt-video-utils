# YouTube Video Combiner + Karaoke Lyric Video

A single-file Python tool that **downloads, trims, normalizes, and combines
YouTube videos** into one MP4, and can optionally produce a **word-level karaoke
lyric video** (highlighting the line being sung, in real time, with upcoming and
finished lines shown as context).

It ships with two ways to drive it:

- A **Tkinter authoring GUI** — add URLs, set in/out points with sliders,
  reorder songs, toggle per-video karaoke, pick quality, choose fades and a gap
  between songs, then render.
- A **command-line / JSON manifest** workflow for headless or repeatable runs.

Everything lives in `youtube_video_combiner.py`.

---

## Requirements

| Dependency | Purpose | Install |
|---|---|---|
| Python 3.11+ | Runtime | https://python.org |
| **ffmpeg** + **ffprobe** (with libass) | Trim/encode/subtitles | https://ffmpeg.org (must be on `PATH`) |
| **yt-dlp** | Download videos & captions | `pip install yt-dlp` |
| **demucs** | Vocal removal (karaoke only) | `pip install demucs` |
| Tkinter | The GUI | Bundled with most Python installers |

> `demucs` is **only** needed if you enable karaoke / instrumental audio. It
> pulls in PyTorch and is CPU-heavy, so it is optional.

Verify the external tools are visible:

```powershell
ffmpeg -version
ffprobe -version
yt-dlp --version
```

---

## Launching the app

From the repository directory:

```powershell
cd C:\workplace\yt-video-utils

# Open the authoring GUI
python youtube_video_combiner.py --gui

# GUI also opens automatically when no manifest is given
python youtube_video_combiner.py

# Preload an existing manifest into the GUI
python youtube_video_combiner.py --gui sample.json

# Headless render straight from a manifest (no windows)
python youtube_video_combiner.py sample.json --no-dialog
```

---

## Using the GUI

1. **Add a video** — paste a YouTube URL into the top box and click **Add**
   (or press Enter). Repeat for every song.
2. **Fetch info** — select a row and click **Fetch info** to pull the title,
   duration, and available resolutions (runs in the background; the UI stays
   responsive).
3. **Set boundaries** — in the editor panel, drag the **Start** and **End**
   sliders (or type `SS`, `MM:SS`, or `HH:MM:SS`). Sliders are bounded by the
   fetched duration.
4. **Per-video options**:
   - **Quality** — `Best available` or a capped height (e.g. `720p`).
   - **Karaoke (remove vocals)** — strips vocals for that song via Demucs.
   - **Captions** — comma-separated language codes (default `hi`).
5. **Reorder / remove** — use **↑ Up**, **↓ Down**, **Remove**. The render order
   equals the list order.
6. **Output settings** (bottom panel):
   - Output file path (**Browse**), output **Width**/**Height** (even numbers).
   - **Fade in** / **Fade out** — whole-video fades (seconds).
   - **Break between songs** — silent gap inserted between songs, **0–10 s**.
   - **Also make karaoke lyric video** — plus its background style and audio
     mode (`original` keeps the mix, `instrumental` removes vocals).
7. **Save / Open manifest** — persist your setup to a JSON file and reload it
   later. (Fields the GUI doesn't expose directly are preserved on round-trip.)
8. **Render final video** — writes the combined MP4 (and the lyric video, if
   enabled). A progress window shows logs; it stays open until the render
   finishes.

> **Note:** A crossfade *transition* and a *break between songs* are mutually
> exclusive. The GUI uses breaks; opening a manifest that has a crossfade will
> automatically clear it once you set a break.

---

## Command-line reference

```
python youtube_video_combiner.py [input_json] [options]
```

| Option | Description |
|---|---|
| `input_json` | Path to a JSON manifest (positional, optional). |
| `--gui` | Launch the Tkinter authoring window. |
| `-o`, `--output PATH` | Full output MP4 path. |
| `--output-dir DIR` | Output folder (or set JSON `outputPath`). |
| `--output-name NAME` | Output file name (or set JSON `outputName`). |
| `--transition-fade-seconds N` | Crossfade duration at transitions. |
| `--intro-fade N` | Whole-video fade-in seconds. |
| `--outro-fade N` | Whole-video fade-out seconds. |
| `--break-seconds N` | Silent gap between songs (max 10). |
| `--caption-langs hi,en` | Caption languages for every video. |
| `--workers N` | Parallel download/trim workers (default 2). |
| `--fps N` | Output frame rate (default 30). |
| `--keep-temp` | Keep intermediate downloaded/segment files. |
| `--no-dialog` | Console mode, no progress window (requires a manifest). |
| `--lyric-video` / `--no-lyric-video` | Force the lyric video on/off (default on). |
| `--lyric-output PATH` | Output path for the lyric video. |
| `--lyric-background {solid,gradient}` | Lyric background style. |
| `--lyric-color "#101020"` | Background color (repeat for gradient stops). |
| `--lyric-font-name "Nirmala UI"` | Lyric font. |
| `--lyric-audio {original,instrumental}` | Lyric video audio track. |

---

## Manifest format

A manifest is a JSON object. Only `videos`, `outputWidthPx`, and
`outputHeightPx` are required.

```json
{
  "videos": [
    {
      "name": "Song 1",
      "link": "https://www.youtube.com/watch?v=...",
      "startTime": "00:15",
      "endTime": "01:30",
      "maxHeight": 720,
      "karaoke": false,
      "captionLanguages": ["hi", "en"]
    }
  ],
  "outputWidthPx": 1280,
  "outputHeightPx": 720,
  "outputPath": "C:\\Videos",
  "outputName": "combined_music_video.mp4",
  "introFadeSeconds": 1.5,
  "outroFadeSeconds": 2.0,
  "breakSeconds": 3.0,
  "captionLanguages": ["hi"],
  "lyricVideo": {
    "background": "gradient",
    "colors": ["#101020", "#401060"],
    "fontName": "Nirmala UI",
    "audioMode": "original",
    "outputName": "combined_music_video_lyrics.mp4"
  }
}
```

### Per-video keys (`videos[]`)

| Key | Meaning |
|---|---|
| `link` | **Required.** YouTube URL. |
| `name` | Display name (defaults to `video-N`). |
| `startTime` / `endTime` | Trim boundaries: `SS`, `MM:SS`, or `HH:MM:SS`. |
| `maxHeight` (alias `quality`) | Cap download resolution; omit for best available. |
| `karaoke` (alias `removeVocals`) | `true` removes vocals for this song (Demucs). |
| `captionLanguages` | Per-video caption languages (overrides the global list). |

### Global keys

| Key | Meaning |
|---|---|
| `outputWidthPx` / `outputHeightPx` | **Required.** Output resolution (even numbers). |
| `outputPath` | Output folder or full path. |
| `outputName` | Output file name. |
| `captionLanguages` | Default caption languages (default `["hi"]` — Hindi). |
| `transitionFadeSeconds` | Crossfade between clips (mutually exclusive with `breakSeconds`). |
| `introFadeSeconds` (alias `fadeInSeconds`) | Fade-in on the first clip. |
| `outroFadeSeconds` (alias `fadeOutSeconds`) | Fade-out on the last clip. |
| `breakSeconds` (alias `breakBetweenSongsSeconds`) | Silent gap between songs, **max 10 s**. |
| `lyricVideo` | Lyric-video settings (see below). Omit to keep defaults. |

### `lyricVideo` keys

| Key | Meaning |
|---|---|
| `background` | `solid` or `gradient`. |
| `colors` | Hex color(s); `gradient` needs at least two. |
| `fontName` | Font (default `Nirmala UI`). |
| `audioMode` | `original` (keep mix) or `instrumental` (remove vocals). |
| `outputName` | Lyric-video file name. |

---

## How captions become karaoke

Captions are downloaded via yt-dlp in YouTube's `json3` format (manual captions
first, then auto-generated) so **per-word timing** can drive the highlight
sweep. When a line lacks word timing, its words are distributed evenly across
the line. Multiple caption languages are stacked vertically in the lyric video.
Default caption language is **Hindi (`hi`)**.

---

## Outputs

- **Combined video** — at `outputPath` / `-o` (default `combined_output.mp4`).
- **Lyric video** (if enabled) — alongside the combined video, named
  `<output>_lyrics.mp4` unless overridden.

---

## Troubleshooting

- **"ffmpeg/ffprobe not found"** — install ffmpeg and ensure both binaries are on
  your `PATH`.
- **"yt-dlp is not installed"** — `pip install yt-dlp`.
- **Karaoke does nothing / errors about Demucs** — `pip install demucs`
  (first run downloads model weights and is slow).
- **`--no-dialog` requires an input JSON manifest** — pass a manifest path, or
  drop `--no-dialog` to use the GUI.
- **A break and a crossfade can't be combined** — set only one of
  `breakSeconds` / `transitionFadeSeconds`.

---

## Running the tests

Network-free unit tests:

```powershell
cd C:\workplace\yt-video-utils
python -m pytest test_youtube_video_combiner.py -q
```
