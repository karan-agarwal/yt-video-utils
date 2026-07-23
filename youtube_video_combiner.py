#!/usr/bin/env python3
"""
Download, trim, normalize, and combine YouTube videos from a JSON manifest, and
optionally produce a standalone word-level karaoke lyric video.

A Tkinter authoring GUI is also available (run with --gui, or with no manifest
argument): add YouTube URLs, fetch each video's title/duration/available
qualities, drag the start/end boundaries with sliders, reorder songs, toggle
per-video karaoke (vocal removal), pick a per-video quality, set whole-video
fade in/out and a silent break between songs (up to 10s), then render. The GUI
serializes to the same JSON manifest (Save/Open) and renders through load_config.

Example input:
{
  "videos": [
    {
      "name": "Intro",
      "link": "https://www.youtube.com/watch?v=...",
      "startTime": "00:15",
      "endTime": "01:30",
      "maxHeight": 720,
      "karaoke": true,
      "captionLanguages": ["hi", "en"]
    }
  ],
  "outputWidthPx": 1280,
  "outputHeightPx": 720,
  "outputPath": "C:\\Videos",
  "outputName": "combined_music_video.mp4",
  "transitionFadeSeconds": 1.0,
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

Per-video keys: maxHeight (cap download resolution; "Best available" if omitted)
and karaoke/removeVocals (strip vocals for that song via Demucs). Global keys:
introFadeSeconds/fadeInSeconds and outroFadeSeconds/fadeOutSeconds fold a fade
into the first/last segment; breakSeconds/breakBetweenSongsSeconds inserts a
black+silent gap (max 10s) between songs. A break and a crossfade transition are
mutually exclusive.

Captions are downloaded via yt-dlp in YouTube's json3 format (manual first, then
automatic) so per-word timing can drive the karaoke fill. When word timing is
missing, words are distributed evenly across each line. Default caption language
is Hindi ("hi"). Multiple languages are stacked vertically in one lyric video.

Set lyricVideo.audioMode (or --lyric-audio) to:
  - "original":     a lyric video that keeps the combined audio
  - "instrumental": a karaoke video whose audio has vocals removed via Demucs

Requires:
  pip install yt-dlp
  ffmpeg (with libass) and ffprobe available on PATH
  pip install demucs   # only for lyricVideo.audioMode == "instrumental"
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import copy
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover - platform dependent
    tk = None
    filedialog = None
    messagebox = None
    ttk = None

try:
    from yt_dlp import YoutubeDL
except ImportError:  # pragma: no cover - checked at runtime
    YoutubeDL = None


DEFAULT_FPS = 30
DEFAULT_AUDIO_RATE = 48000
DEFAULT_WORKERS = 2
PROGRESS_POLL_MS = 100
DEFAULT_CAPTION_LANGUAGE = "hi"
DEFAULT_LYRIC_FONT = "Nirmala UI"
DEFAULT_LYRIC_BACKGROUND_TYPE = "solid"
DEFAULT_SOLID_BACKGROUND_COLOR = "#101020"
DEFAULT_GRADIENT_COLORS = ("#101020", "#401060")
LYRIC_AUDIO_MODES = ("original", "instrumental")
MAX_BREAK_SECONDS = 10.0
LYRIC_LINE_HOLD_SECONDS = 2.0

# Demucs is very CPU/RAM heavy (PyTorch) and multi-threads internally, so we
# serialize vocal-removal across worker threads to avoid thrashing/OOM while
# still allowing downloads and encodes to run in parallel.
_DEMUCS_LOCK = threading.Lock()


class VideoCombinerError(Exception):
    """Raised for user-facing processing errors."""


@dataclass(frozen=True)
class VideoSpec:
    index: int
    name: str
    link: str
    start_seconds: float | None
    end_seconds: float | None
    caption_languages: tuple[str, ...]
    max_height: int | None = None
    remove_vocals: bool = False


@dataclass(frozen=True)
class WordTiming:
    text: str
    start_seconds: float
    end_seconds: float


@dataclass(frozen=True)
class CaptionLine:
    words: tuple[WordTiming, ...]
    start_seconds: float
    end_seconds: float


@dataclass(frozen=True)
class CaptionTrack:
    language: str
    source_kind: str  # "manual", "automatic", or "estimated"
    lines: tuple[CaptionLine, ...]


@dataclass(frozen=True)
class JobConfig:
    videos: list[VideoSpec]
    output_width: int
    output_height: int
    output_path: Path
    transition_fade_seconds: float
    workers: int
    fps: int
    keep_temp: bool
    make_lyric_video: bool
    lyric_output_path: Path
    lyric_background_type: str  # "solid" or "gradient"
    lyric_background_colors: tuple[str, ...]
    lyric_font_name: str
    lyric_audio_mode: str  # "original" or "instrumental"
    intro_fade_seconds: float = 0.0
    outro_fade_seconds: float = 0.0
    break_seconds: float = 0.0


@dataclass(frozen=True)
class SegmentResult:
    index: int
    path: Path
    duration_seconds: float
    trim_start_seconds: float
    caption_tracks: tuple[CaptionTrack, ...]


@dataclass(frozen=True)
class ProgressEvent:
    kind: str
    message: str = ""
    completed_units: float | None = None
    total_units: float | None = None
    error: str | None = None


def parse_time(value: Any, field_name: str) -> float:
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise VideoCombinerError(f"{field_name} cannot be empty")
        parts = text.split(":")
        if len(parts) > 3:
            raise VideoCombinerError(f"{field_name} must be SS, MM:SS, or HH:MM:SS")
        try:
            numbers = [float(part) for part in parts]
        except ValueError as exc:
            raise VideoCombinerError(f"{field_name} contains a non-numeric time component") from exc
        if len(numbers) == 1:
            seconds = numbers[0]
        elif len(numbers) == 2:
            seconds = numbers[0] * 60 + numbers[1]
        else:
            seconds = numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    else:
        raise VideoCombinerError(f"{field_name} must be a number or time string")

    if seconds < 0:
        raise VideoCombinerError(f"{field_name} cannot be negative")
    return seconds


def format_ffmpeg_time(seconds: float) -> str:
    return f"{seconds:.3f}"


def load_config(
    input_path: Path,
    output_path: Path | None,
    output_dir: Path | None,
    output_name: str | None,
    transition_fade_override: float | None,
    workers: int,
    fps: int,
    keep_temp: bool,
    caption_langs_override: tuple[str, ...] | None,
    make_lyric_video: bool,
    lyric_output: Path | None,
    lyric_background_override: str | None,
    lyric_colors_override: tuple[str, ...] | None,
    lyric_font_override: str | None,
    lyric_audio_override: str | None,
    intro_fade_override: float | None = None,
    outro_fade_override: float | None = None,
    break_override: float | None = None,
) -> JobConfig:
    try:
        raw = json.loads(input_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise VideoCombinerError(f"Invalid JSON in {input_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise VideoCombinerError("Input JSON must be an object")

    videos_raw = raw.get("videos")
    if not isinstance(videos_raw, list) or not videos_raw:
        raise VideoCombinerError('"videos" must be a non-empty array')

    output_width = parse_positive_even_int(raw.get("outputWidthPx"), "outputWidthPx")
    output_height = parse_positive_even_int(raw.get("outputHeightPx"), "outputHeightPx")

    default_languages = caption_langs_override or parse_caption_languages(
        raw.get("captionLanguages"), "captionLanguages"
    ) or (DEFAULT_CAPTION_LANGUAGE,)

    videos: list[VideoSpec] = []
    for index, video_raw in enumerate(videos_raw):
        if not isinstance(video_raw, dict):
            raise VideoCombinerError(f"videos[{index}] must be an object")
        name = str(video_raw.get("name") or f"video-{index + 1}")
        link = video_raw.get("link")
        if not isinstance(link, str) or not link.strip():
            raise VideoCombinerError(f"videos[{index}].link must be a non-empty YouTube URL")

        start_seconds = None
        end_seconds = None
        if "startTime" in video_raw and video_raw["startTime"] is not None:
            start_seconds = parse_time(video_raw["startTime"], f"videos[{index}].startTime")
        if "endTime" in video_raw and video_raw["endTime"] is not None:
            end_seconds = parse_time(video_raw["endTime"], f"videos[{index}].endTime")
        if start_seconds is not None and end_seconds is not None and end_seconds <= start_seconds:
            raise VideoCombinerError(f"videos[{index}].endTime must be greater than startTime")

        video_languages = (
            caption_langs_override
            or parse_caption_languages(
                video_raw.get("captionLanguages"), f"videos[{index}].captionLanguages"
            )
            or default_languages
        )

        max_height = parse_optional_positive_int(
            video_raw.get("maxHeight", video_raw.get("quality")), f"videos[{index}].maxHeight"
        )
        remove_vocals = parse_bool(
            video_raw.get("karaoke", video_raw.get("removeVocals")), f"videos[{index}].karaoke"
        )

        videos.append(
            VideoSpec(
                index, name, link.strip(), start_seconds, end_seconds, video_languages,
                max_height, remove_vocals,
            )
        )

    transition_fade_seconds = validate_non_negative(
        transition_fade_override
        if transition_fade_override is not None
        else (raw.get("transitionFadeSeconds", raw.get("fadeTransitionSeconds", 0)) or 0),
        "transition fade",
    )
    if transition_fade_seconds > 0 and len(videos) < 2:
        transition_fade_seconds = 0

    intro_fade_seconds = validate_non_negative(
        intro_fade_override
        if intro_fade_override is not None
        else (raw.get("introFadeSeconds", raw.get("fadeInSeconds", 0)) or 0),
        "intro fade",
    )
    outro_fade_seconds = validate_non_negative(
        outro_fade_override
        if outro_fade_override is not None
        else (raw.get("outroFadeSeconds", raw.get("fadeOutSeconds", 0)) or 0),
        "outro fade",
    )
    break_seconds = validate_non_negative(
        break_override
        if break_override is not None
        else (raw.get("breakSeconds", raw.get("breakBetweenSongsSeconds", 0)) or 0),
        "break between songs",
    )
    if break_seconds > MAX_BREAK_SECONDS:
        raise VideoCombinerError(f"break between songs cannot exceed {int(MAX_BREAK_SECONDS)} seconds")
    if break_seconds > 0 and transition_fade_seconds > 0:
        raise VideoCombinerError(
            "Use either a crossfade transition or a break between songs, not both"
        )

    if workers < 1:
        raise VideoCombinerError("workers must be at least 1")
    if fps < 1:
        raise VideoCombinerError("fps must be at least 1")

    destination = resolve_output_path(input_path, raw, output_path, output_dir, output_name)

    if make_lyric_video:
        lyric_raw = raw.get("lyricVideo") if isinstance(raw.get("lyricVideo"), dict) else {}
        background_type = (
            lyric_background_override
            or read_optional_string(lyric_raw, "background", "backgroundType")
            or DEFAULT_LYRIC_BACKGROUND_TYPE
        ).lower()
        if background_type not in ("solid", "gradient"):
            raise VideoCombinerError('lyric background must be "solid" or "gradient"')

        colors = lyric_colors_override or parse_color_list(lyric_raw.get("colors"), "lyricVideo.colors")
        if not colors:
            colors = (
                DEFAULT_GRADIENT_COLORS if background_type == "gradient" else (DEFAULT_SOLID_BACKGROUND_COLOR,)
            )
        if background_type == "gradient" and len(colors) < 2:
            raise VideoCombinerError("gradient background requires at least two colors")

        font_name = (
            lyric_font_override
            or read_optional_string(lyric_raw, "fontName", "font")
            or DEFAULT_LYRIC_FONT
        )

        audio_mode = (
            lyric_audio_override
            or read_optional_string(lyric_raw, "audioMode", "audio")
            or "original"
        ).lower()
        if audio_mode not in LYRIC_AUDIO_MODES:
            raise VideoCombinerError('lyric audio mode must be "original" or "instrumental"')

        lyric_output_path = resolve_lyric_output_path(destination, lyric_output, lyric_raw)
        if paths_equal(lyric_output_path, destination):
            raise VideoCombinerError("lyric video output path must differ from the combined video path")
    else:
        background_type = DEFAULT_LYRIC_BACKGROUND_TYPE
        colors = (DEFAULT_SOLID_BACKGROUND_COLOR,)
        font_name = DEFAULT_LYRIC_FONT
        audio_mode = "original"
        lyric_output_path = resolve_lyric_output_path(destination, lyric_output, {})

    return JobConfig(
        videos=videos,
        output_width=output_width,
        output_height=output_height,
        output_path=destination,
        transition_fade_seconds=transition_fade_seconds,
        workers=workers,
        fps=fps,
        keep_temp=keep_temp,
        make_lyric_video=make_lyric_video,
        lyric_output_path=lyric_output_path,
        lyric_background_type=background_type,
        lyric_background_colors=colors,
        lyric_font_name=font_name,
        lyric_audio_mode=audio_mode,
        intro_fade_seconds=intro_fade_seconds,
        outro_fade_seconds=outro_fade_seconds,
        break_seconds=break_seconds,
    )


def parse_caption_languages(value: Any, field_name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise VideoCombinerError(f'"{field_name}" must be a string or array of language codes')
    languages: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise VideoCombinerError(f'"{field_name}" entries must be non-empty language codes')
        code = item.strip()
        if code not in languages:
            languages.append(code)
    return tuple(languages) if languages else None


def parse_color_list(value: Any, field_name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise VideoCombinerError(f'"{field_name}" must be a color string or array of colors')
    colors: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise VideoCombinerError(f'"{field_name}" entries must be non-empty color strings')
        colors.append(validate_color(item.strip(), field_name))
    return tuple(colors) if colors else None


_COLOR_PATTERN = re.compile(
    r"^(?:#|0x)?[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?$|^[A-Za-z]+$"
)


def validate_color(value: str, field_name: str) -> str:
    """Validate a color so it cannot inject characters into an ffmpeg filter."""
    if not _COLOR_PATTERN.match(value):
        raise VideoCombinerError(
            f'"{field_name}" has an invalid color "{value}"; '
            "use a name (e.g. black) or hex like #101020"
        )
    return value


def paths_equal(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(left.resolve()))) == os.path.normcase(
        os.path.normpath(str(right.resolve()))
    )


def resolve_lyric_output_path(
    main_output: Path, cli_lyric_output: Path | None, lyric_raw: dict[str, Any]
) -> Path:
    if cli_lyric_output is not None:
        return ensure_mp4_suffix(cli_lyric_output)
    json_name = read_optional_string(lyric_raw, "outputName", "outputVideoName")
    json_path = read_optional_string(lyric_raw, "outputPath", "outputVideoPath")
    if json_path:
        candidate = Path(json_path)
        if candidate.suffix.lower() == ".mp4" and not json_name:
            return ensure_mp4_suffix(candidate)
        directory = candidate if not candidate.suffix else candidate.parent
        name = json_name or f"{main_output.stem}_lyrics.mp4"
        return ensure_mp4_suffix(directory / name)
    name = json_name or f"{main_output.stem}_lyrics.mp4"
    return ensure_mp4_suffix(main_output.parent / name)


def resolve_output_path(
    input_path: Path,
    raw: dict[str, Any],
    cli_output_path: Path | None,
    cli_output_dir: Path | None,
    cli_output_name: str | None,
) -> Path:
    if cli_output_path is not None and (cli_output_dir is not None or cli_output_name is not None):
        raise VideoCombinerError("Use either --output or --output-dir/--output-name, not both")

    if cli_output_path is not None:
        return ensure_mp4_suffix(cli_output_path)

    json_output_path = read_optional_string(raw, "outputPath", "outputVideoPath")
    json_output_name = read_optional_string(raw, "outputName", "outputVideoName")

    if json_output_path:
        json_path = Path(json_output_path)
        if json_path.suffix.lower() == ".mp4" and cli_output_dir is None and cli_output_name is None and not json_output_name:
            return ensure_mp4_suffix(json_path)
        if json_path.suffix:
            json_path = json_path.parent

    directory = cli_output_dir or (json_path if json_output_path else input_path.parent)
    name = cli_output_name or json_output_name or "combined_output.mp4"
    if Path(name).name != name:
        raise VideoCombinerError("outputName must be a file name, not a path")
    return ensure_mp4_suffix(directory / name)


def read_optional_string(raw: dict[str, Any], *names: str) -> str | None:
    for name in names:
        value = raw.get(name)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise VideoCombinerError(f'"{name}" must be a non-empty string when provided')
        return value.strip()
    return None


def ensure_mp4_suffix(path: Path) -> Path:
    return path if path.suffix.lower() == ".mp4" else path.with_suffix(".mp4")


def parse_positive_even_int(value: Any, field_name: str) -> int:
    if not isinstance(value, int):
        raise VideoCombinerError(f'"{field_name}" must be an integer')
    if value <= 0:
        raise VideoCombinerError(f'"{field_name}" must be positive')
    if value % 2 != 0:
        raise VideoCombinerError(f'"{field_name}" must be even for H.264/yuv420p output')
    return value


def parse_optional_positive_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VideoCombinerError(f'"{field_name}" must be a positive integer when provided')
    number = int(value)
    if number <= 0:
        raise VideoCombinerError(f'"{field_name}" must be a positive integer when provided')
    return number


def parse_bool(value: Any, field_name: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "on"):
            return True
        if lowered in ("false", "no", "0", "off", ""):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VideoCombinerError(f'"{field_name}" must be a boolean')


def validate_non_negative(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise VideoCombinerError(f"{field_name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise VideoCombinerError(f"{field_name} must be a number") from None
    if number < 0:
        raise VideoCombinerError(f"{field_name} duration cannot be negative")
    return number


def coerce_seconds(value: Any) -> float:
    """Best-effort parse of an optional duration for GUI loading. Absent, blank,
    boolean, or unparseable values become 0.0; negatives clamp to 0.0. Never
    raises — the engine's load_config performs strict validation at render time."""
    if value is None or isinstance(value, bool) or value == "":
        return 0.0
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 0.0


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise VideoCombinerError(dependency_setup_instructions([name]))


def require_dependencies() -> None:
    missing: list[str] = []
    if YoutubeDL is None:
        missing.append("yt-dlp")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            missing.append(tool)
    if missing:
        raise VideoCombinerError(dependency_setup_instructions(missing))


def dependency_setup_instructions(missing: list[str]) -> str:
    unique_missing = sorted(set(missing))
    lines = ["Missing required dependencies: " + ", ".join(unique_missing), ""]
    if "yt-dlp" in unique_missing:
        lines.extend(
            [
                "Install yt-dlp:",
                "  python -m pip install yt-dlp",
                "",
            ]
        )
    if "ffmpeg" in unique_missing or "ffprobe" in unique_missing:
        lines.extend(
            [
                "Install ffmpeg/ffprobe and make sure they are on PATH. Options:",
                "  conda install -c conda-forge ffmpeg",
                "  winget install Gyan.FFmpeg",
                "",
                "After installing, restart your terminal and verify:",
                "  ffmpeg -version",
                "  ffprobe -version",
            ]
        )
    return "\n".join(lines).rstrip()


def run_subprocess(command: list[str], progress_callback: Callable[[str], None] | None = None) -> None:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert process.stdout is not None
    for line in process.stdout:
        if progress_callback:
            progress_callback(line.rstrip())
    return_code = process.wait()
    if return_code != 0:
        raise VideoCombinerError(f"Command failed with exit code {return_code}: {' '.join(command)}")


def ffprobe_duration(path: Path) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise VideoCombinerError(f"ffprobe failed for {path}: {result.stderr.strip()}")
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise VideoCombinerError(f"Could not read duration for {path}") from exc
    if duration <= 0:
        raise VideoCombinerError(f"{path} has no measurable duration")
    return duration


def ffprobe_has_audio(path: Path) -> bool:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise VideoCombinerError(f"ffprobe audio check failed for {path}: {result.stderr.strip()}")
    return bool(result.stdout.strip())


def download_video(
    video: VideoSpec, temp_dir: Path, progress_queue: queue.Queue[ProgressEvent]
) -> Path:
    output_template = str(temp_dir / f"source_{video.index:04d}.%(ext)s")

    def hook(status: dict[str, Any]) -> None:
        if status.get("status") == "downloading":
            downloaded = status.get("downloaded_bytes") or 0
            total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
            if total:
                percent = downloaded / total * 100
                progress_queue.put(ProgressEvent("log", f"Downloading {video.name}: {percent:.1f}%"))
        elif status.get("status") == "finished":
            progress_queue.put(ProgressEvent("log", f"Downloaded {video.name}"))

    if video.max_height is not None:
        format_selector = (
            f"bv*[height<={video.max_height}]+ba/b[height<={video.max_height}]/b"
        )
    else:
        format_selector = "bv*[height<=720]+ba/b[height<=720]/b"

    options = {
        "format": format_selector,
        "merge_output_format": "mkv",
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
    }

    progress_queue.put(ProgressEvent("log", f"Starting download: {video.name}"))
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(video.link, download=True)
        downloaded_path = Path(ydl.prepare_filename(info))
        if downloaded_path.suffix.lower() != ".mkv":
            merged_path = downloaded_path.with_suffix(".mkv")
            if merged_path.exists():
                downloaded_path = merged_path

    if not downloaded_path.exists():
        candidates = sorted(
            temp_dir.glob(f"source_{video.index:04d}.*"),
            key=lambda candidate: (
                candidate.suffix.lower() not in {".mkv", ".mp4", ".webm"},
                -candidate.stat().st_size,
            ),
        )
        if not candidates:
            raise VideoCombinerError(f"Download finished but no file was found for {video.name}")
        downloaded_path = candidates[0]
    return downloaded_path


@dataclass(frozen=True)
class VideoProbe:
    title: str
    duration_seconds: float | None
    heights: tuple[int, ...]  # sorted ascending, distinct available video heights


def probe_video_info(url: str) -> VideoProbe:
    """Resolve a YouTube URL's title, duration, and available video heights.

    Runs a metadata-only extraction (no download). Intended to be called off the
    Tk main thread because the network round-trip can take a few seconds.
    """
    if YoutubeDL is None:
        raise VideoCombinerError("yt-dlp is not installed; run: python -m pip install yt-dlp")
    options = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001 - surface a clean message to the GUI
        raise VideoCombinerError(f"Could not read video info: {exc}") from exc
    if isinstance(info, dict) and info.get("entries"):
        entries = [entry for entry in info["entries"] if entry]
        if not entries:
            raise VideoCombinerError("No playable video was found at that URL")
        info = entries[0]

    title = str(info.get("title") or url)
    raw_duration = info.get("duration")
    duration = float(raw_duration) if isinstance(raw_duration, (int, float)) else None

    heights: set[int] = set()
    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("vcodec") in (None, "none"):
            continue
        height = fmt.get("height")
        if isinstance(height, int) and height > 0:
            heights.add(height)
    return VideoProbe(title, duration, tuple(sorted(heights)))


def download_captions(
    video: VideoSpec, temp_dir: Path, progress_queue: queue.Queue[ProgressEvent]
) -> dict[str, tuple[Path, str]]:
    """Download captions in two isolated passes so manual tracks are never
    overwritten by same-named automatic ones. Manual is preferred per language."""
    result: dict[str, tuple[Path, str]] = {}
    for kind in ("manual", "automatic"):
        caption_dir = temp_dir / f"captions_{video.index:04d}" / kind
        caption_dir.mkdir(parents=True, exist_ok=True)
        options = {
            "skip_download": True,
            "writesubtitles": kind == "manual",
            "writeautomaticsub": kind == "automatic",
            "subtitleslangs": list(video.caption_languages),
            "subtitlesformat": "json3",
            "outtmpl": str(caption_dir / "cap.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        try:
            with YoutubeDL(options) as ydl:
                ydl.extract_info(video.link, download=True)
        except Exception as exc:  # noqa: BLE001 - captions are best-effort
            progress_queue.put(
                ProgressEvent("log", f"Could not fetch {kind} captions for {video.name}: {exc}")
            )
            continue
        available = list(caption_dir.glob("cap.*.json3"))
        for language in video.caption_languages:
            if language in result:  # manual already found; keep it
                continue
            path = match_caption_file(available, "cap.", ".json3", language)
            if path is not None:
                result[language] = (path, kind)
                progress_queue.put(
                    ProgressEvent("log", f"Using {kind} {language} captions for {video.name}")
                )

    for language in video.caption_languages:
        if language not in result:
            progress_queue.put(
                ProgressEvent("log", f"No captions found for {video.name} [{language}]")
            )
    return result


def match_caption_file(
    available: list[Path], prefix: str, suffix: str, language: str
) -> Path | None:
    exact: Path | None = None
    prefixed: Path | None = None
    for path in available:
        name = path.name
        if not name.startswith(prefix) or not name.endswith(suffix):
            continue
        token = name[len(prefix) : -len(suffix)]
        if token == language and exact is None:
            exact = path
        elif token.split("-")[0] == language and prefixed is None:
            prefixed = path
    return exact or prefixed


def normalize_caption_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def distribute_words_evenly(
    text: str, start_seconds: float, end_seconds: float
) -> tuple[WordTiming, ...]:
    tokens = [token for token in normalize_caption_text(text).split(" ") if token]
    if not tokens:
        return ()
    span = max(end_seconds - start_seconds, 0.0)
    step = span / len(tokens) if len(tokens) else 0.0
    words: list[WordTiming] = []
    for position, token in enumerate(tokens):
        word_start = start_seconds + step * position
        word_end = start_seconds + step * (position + 1) if step > 0 else end_seconds
        words.append(WordTiming(token, word_start, word_end))
    return tuple(words)


def parse_json3_captions(path: Path, language: str, source_kind: str) -> CaptionTrack:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoCombinerError(f"Could not read captions {path}: {exc}") from exc

    events = data.get("events") or []
    lines: list[CaptionLine] = []
    for event in events:
        segs = event.get("segs")
        if not segs:
            continue
        t_start = event.get("tStartMs")
        if t_start is None:
            continue
        event_start = t_start / 1000.0
        duration = event.get("dDurationMs")
        event_end = (t_start + duration) / 1000.0 if duration else None

        raw_segments: list[tuple[str, float | None]] = []
        for seg in segs:
            text = seg.get("utf8", "")
            if not text or not text.strip():
                continue
            offset = seg.get("tOffsetMs")
            seg_start = (t_start + offset) / 1000.0 if offset is not None else None
            raw_segments.append((normalize_caption_text(text), seg_start))
        if not raw_segments:
            continue

        has_word_timing = any(seg_start is not None for _, seg_start in raw_segments)
        if not has_word_timing:
            line_end = event_end if event_end is not None else event_start
            if line_end <= event_start:
                line_end = event_start + max(1.0, 0.3 * len(raw_segments))
            joined = " ".join(text for text, _ in raw_segments)
            words = distribute_words_evenly(joined, event_start, line_end)
        else:
            words = build_words_from_segments(raw_segments, event_start, event_end)
        if not words:
            continue
        lines.append(CaptionLine(words, words[0].start_seconds, words[-1].end_seconds))

    lines.sort(key=lambda line: line.start_seconds)
    return CaptionTrack(language, source_kind, tuple(lines))


def build_words_from_segments(
    raw_segments: list[tuple[str, float | None]],
    event_start: float,
    event_end: float | None,
) -> tuple[WordTiming, ...]:
    count = len(raw_segments)
    starts: list[float | None] = [seg_start for _, seg_start in raw_segments]
    if starts[0] is None:
        starts[0] = event_start

    known = [index for index, value in enumerate(starts) if value is not None]
    # Interpolate untimed words that sit between two timed anchors.
    for position in range(len(known) - 1):
        left, right = known[position], known[position + 1]
        if right - left > 1:
            left_value = starts[left]
            right_value = max(starts[right], left_value)
            for index in range(left + 1, right):
                starts[index] = left_value + (right_value - left_value) * (index - left) / (right - left)
    # Interpolate any trailing untimed words after the last anchor.
    last = known[-1]
    if last < count - 1:
        left_value = starts[last]
        right_value = (
            max(event_end, left_value)
            if event_end is not None
            else left_value + max(1.0, 0.3 * (count - last))
        )
        for index in range(last + 1, count):
            starts[index] = left_value + (right_value - left_value) * (index - last) / (count - last)

    resolved = [float(value) for value in starts]
    for index in range(1, count):
        if resolved[index] < resolved[index - 1]:
            resolved[index] = resolved[index - 1]

    words: list[WordTiming] = []
    for index, (text, _) in enumerate(raw_segments):
        start = resolved[index]
        if index + 1 < count:
            seg_end = max(resolved[index + 1], start)
        elif event_end is not None:
            seg_end = max(event_end, start)
        else:
            seg_end = start
        if seg_end <= start:
            seg_end = start + 0.01
        # A single timed seg may still contain several words (common in manual
        # captions); split it so the karaoke sweep highlights word-by-word.
        tokens = text.split()
        if len(tokens) <= 1:
            words.append(WordTiming(text, start, seg_end))
            continue
        step = (seg_end - start) / len(tokens)
        for token_index, token in enumerate(tokens):
            word_start = start + step * token_index
            word_end = start + step * (token_index + 1) if token_index < len(tokens) - 1 else seg_end
            if word_end <= word_start:
                word_end = word_start + 0.01
            words.append(WordTiming(token, word_start, word_end))
    return tuple(words)


def parse_caption_tracks(
    caption_files: dict[str, tuple[Path, str]]
) -> tuple[CaptionTrack, ...]:
    tracks: list[CaptionTrack] = []
    for language, (path, source_kind) in caption_files.items():
        track = parse_json3_captions(path, language, source_kind)
        if track.lines:
            tracks.append(track)
    return tuple(tracks)


def build_segment_video_filter(
    config: JobConfig, segment_duration: float, intro_fade: float, outro_fade: float
) -> str:
    video_filter = (
        f"scale={config.output_width}:{config.output_height}:force_original_aspect_ratio=decrease,"
        f"pad={config.output_width}:{config.output_height}:(ow-iw)/2:(oh-ih)/2,"
        f"setsar=1,fps={config.fps},format=yuv420p"
    )
    if intro_fade > 0:
        video_filter += f",fade=t=in:st=0:d={intro_fade:.3f}"
    if outro_fade > 0:
        out_start = max(0.0, segment_duration - outro_fade)
        video_filter += f",fade=t=out:st={out_start:.3f}:d={outro_fade:.3f}"
    return video_filter


def build_segment_audio_filter(segment_duration: float, intro_fade: float, outro_fade: float) -> str:
    parts = ["aresample=48000"]
    if intro_fade > 0:
        parts.append(f"afade=t=in:st=0:d={intro_fade:.3f}")
    if outro_fade > 0:
        out_start = max(0.0, segment_duration - outro_fade)
        parts.append(f"afade=t=out:st={out_start:.3f}:d={outro_fade:.3f}")
    return ",".join(parts)


def remove_segment_vocals(
    segment_path: Path,
    temp_dir: Path,
    video: VideoSpec,
    segment_duration: float,
    progress_queue: queue.Queue[ProgressEvent],
) -> None:
    """Replace a normalized segment's audio with a Demucs instrumental track.

    The video stream is copied unchanged (its fades are already baked in). The
    instrumental audio is only resampled to 48 kHz — fades are NOT re-applied
    here because the audio extracted for Demucs already carries the baked-in
    fades, so re-applying would double them. Demucs runs under a global lock so
    parallel workers never launch it concurrently.
    """
    require_demucs()
    audio_wav = temp_dir / f"seg_audio_{video.index:04d}.wav"
    run_subprocess(
        ["ffmpeg", "-hide_banner", "-y", "-i", str(segment_path),
         "-vn", "-ac", "2", "-ar", "44100", str(audio_wav)]
    )
    demucs_out = temp_dir / f"demucs_{video.index:04d}"
    progress_queue.put(
        ProgressEvent("log", f"Removing vocals from {video.name} (Demucs, this can take a while)")
    )
    with _DEMUCS_LOCK:
        run_subprocess(
            [sys.executable, "-m", "demucs", "--two-stems=vocals", "-o", str(demucs_out), str(audio_wav)]
        )
    matches = sorted(demucs_out.glob("**/no_vocals.*"))
    if not matches:
        raise VideoCombinerError(f"Demucs finished but produced no instrumental for {video.name}")
    instrumental = matches[0]

    karaoke_path = temp_dir / f"segment_{video.index:04d}_karaoke.mp4"
    run_subprocess(
        ["ffmpeg", "-hide_banner", "-y", "-i", str(segment_path), "-i", str(instrumental),
         "-map", "0:v:0", "-c:v", "copy", "-map", "1:a:0",
         "-af", "aresample=48000", "-c:a", "aac", "-b:a", "192k",
         "-ar", str(DEFAULT_AUDIO_RATE), "-ac", "2",
         "-t", format_ffmpeg_time(segment_duration), "-movflags", "+faststart", str(karaoke_path)]
    )
    os.replace(karaoke_path, segment_path)


def normalize_segment(
    video: VideoSpec,
    source_path: Path,
    output_path: Path,
    config: JobConfig,
    progress_queue: queue.Queue[ProgressEvent],
    caption_tracks: tuple[CaptionTrack, ...],
    intro_fade: float = 0.0,
    outro_fade: float = 0.0,
) -> SegmentResult:
    source_duration = ffprobe_duration(source_path)
    start_seconds = video.start_seconds or 0.0
    end_seconds = video.end_seconds if video.end_seconds is not None else source_duration

    if start_seconds >= source_duration:
        raise VideoCombinerError(f"{video.name}: startTime is beyond the downloaded video duration")
    if end_seconds > source_duration:
        progress_queue.put(
            ProgressEvent("log", f"{video.name}: endTime exceeds duration; trimming to video end")
        )
        end_seconds = source_duration
    if end_seconds <= start_seconds:
        raise VideoCombinerError(f"{video.name}: requested trim range is empty")

    segment_duration = end_seconds - start_seconds
    intro_fade = max(0.0, min(intro_fade, segment_duration))
    outro_fade = max(0.0, min(outro_fade, segment_duration))
    # When one segment carries both fades (single-video job), keep them from
    # overlapping/compounding in the middle.
    if intro_fade + outro_fade > segment_duration:
        outro_fade = max(0.0, segment_duration - intro_fade)
    has_audio = ffprobe_has_audio(source_path)
    video_filter = build_segment_video_filter(config, segment_duration, intro_fade, outro_fade)
    audio_filter = build_segment_audio_filter(segment_duration, intro_fade, outro_fade)

    progress_queue.put(ProgressEvent("log", f"Trimming and normalizing: {video.name}"))
    command = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-ss",
        format_ffmpeg_time(start_seconds),
        "-t",
        format_ffmpeg_time(segment_duration),
        "-i",
        str(source_path),
    ]

    if has_audio:
        command.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-vf",
                video_filter,
                "-af",
                audio_filter,
            ]
        )
    else:
        command.extend(
            [
                "-f",
                "lavfi",
                "-t",
                format_ffmpeg_time(segment_duration),
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                video_filter,
                "-af",
                audio_filter,
                "-shortest",
            ]
        )

    command.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            str(DEFAULT_AUDIO_RATE),
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    run_subprocess(command)

    if video.remove_vocals and has_audio:
        remove_segment_vocals(
            output_path, temp_dir_for(output_path), video, segment_duration, progress_queue
        )
    elif video.remove_vocals and not has_audio:
        progress_queue.put(
            ProgressEvent("log", f"{video.name} has no audio; skipping vocal removal")
        )

    normalized_duration = ffprobe_duration(output_path)
    progress_queue.put(ProgressEvent("log", f"Finished segment: {video.name}"))
    return SegmentResult(
        video.index, output_path, normalized_duration, start_seconds, caption_tracks
    )


def temp_dir_for(path: Path) -> Path:
    return path.parent


def process_single_video(
    video: VideoSpec,
    temp_dir: Path,
    config: JobConfig,
    progress_queue: queue.Queue[ProgressEvent],
) -> SegmentResult:
    source_path = download_video(video, temp_dir, progress_queue)
    caption_tracks: tuple[CaptionTrack, ...] = ()
    if config.make_lyric_video:
        caption_files = download_captions(video, temp_dir, progress_queue)
        caption_tracks = parse_caption_tracks(caption_files)
    segment_path = temp_dir / f"segment_{video.index:04d}.mp4"
    is_first = video.index == 0
    is_last = video.index == len(config.videos) - 1
    intro_fade = config.intro_fade_seconds if is_first else 0.0
    outro_fade = config.outro_fade_seconds if is_last else 0.0
    result = normalize_segment(
        video, source_path, segment_path, config, progress_queue, caption_tracks,
        intro_fade=intro_fade, outro_fade=outro_fade,
    )
    progress_queue.put(ProgressEvent("step_complete", completed_units=1, total_units=len(config.videos)))
    return result


def write_concat_list(paths: list[Path], list_path: Path) -> None:
    lines = []
    for path in paths:
        safe_path = path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{safe_path}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def concatenate_without_fades(segments: list[SegmentResult], output_path: Path, temp_dir: Path) -> None:
    list_path = temp_dir / "concat_list.txt"
    write_concat_list([segment.path for segment in segments], list_path)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    run_subprocess(command)


def compute_timeline(
    segments: list[SegmentResult], fade_seconds: float, break_seconds: float = 0.0
) -> tuple[list[float], list[float], float]:
    """Return per-segment output start offsets, per-join safe fades, and total duration.

    This is the single source of truth for where each segment lands on the final
    timeline, shared by the xfade filter and the caption mapping so they never drift.
    A ``break_seconds`` gap (mutually exclusive with crossfades) shifts every later
    segment so caption timing stays aligned with the gap-inclusive combined video.
    """
    offsets = [0.0]
    safe_fades: list[float] = []
    cumulative = segments[0].duration_seconds
    for index in range(1, len(segments)):
        safe_fade = min(
            fade_seconds,
            segments[index - 1].duration_seconds / 2,
            segments[index].duration_seconds / 2,
        )
        safe_fades.append(safe_fade)
        offsets.append(max(0.0, cumulative - safe_fade + break_seconds))
        cumulative += segments[index].duration_seconds - safe_fade + break_seconds
    return offsets, safe_fades, cumulative


def map_captions_to_timeline(
    segments: list[SegmentResult], offsets: list[float], safe_fades: list[float]
) -> "collections.OrderedDict[str, list[CaptionLine]]":
    merged: "collections.OrderedDict[str, list[CaptionLine]]" = collections.OrderedDict()
    for position, segment in enumerate(segments):
        trim_start = segment.trim_start_seconds
        base_window_end = trim_start + segment.duration_seconds
        # A collision only happens when the NEXT segment shows a caption in the
        # same language *inside* the crossfade window. Record, per language, the
        # earliest incoming word start (relative to that segment's trim) so we
        # clip the outgoing tail only when it would truly overlap.
        safe_fade = safe_fades[position] if position < len(safe_fades) else 0.0
        incoming_head: dict[str, float] = {}
        if safe_fade > 0 and position + 1 < len(segments):
            next_segment = segments[position + 1]
            next_trim = next_segment.trim_start_seconds
            for track in next_segment.caption_tracks:
                for line in track.lines:
                    for word in line.words:
                        # A word that ends before the trim point is cut out of the
                        # next segment entirely, so it can never collide.
                        if word.end_seconds <= next_trim:
                            continue
                        rel = max(word.start_seconds, next_trim) - next_trim
                        prev = incoming_head.get(track.language)
                        if prev is None or rel < prev:
                            incoming_head[track.language] = rel
                        break
        offset = offsets[position]
        for track in segment.caption_tracks:
            window_end = base_window_end
            head = incoming_head.get(track.language)
            if head is not None and head < safe_fade:
                window_end -= safe_fade
            lane = merged.setdefault(track.language, [])
            for line in track.lines:
                words = clip_words_to_window(line.words, trim_start, window_end, offset)
                if words:
                    lane.append(CaptionLine(words, words[0].start_seconds, words[-1].end_seconds))
    for language in merged:
        merged[language].sort(key=lambda line: line.start_seconds)
    return merged


def clip_words_to_window(
    words: tuple[WordTiming, ...],
    window_start: float,
    window_end: float,
    output_offset: float,
) -> tuple[WordTiming, ...]:
    clipped: list[WordTiming] = []
    for word in words:
        start = max(word.start_seconds, window_start)
        end = min(word.end_seconds, window_end)
        if end <= start:
            continue
        out_start = output_offset + (start - window_start)
        out_end = output_offset + (end - window_start)
        clipped.append(WordTiming(word.text, out_start, out_end))
    return tuple(clipped)


def build_fade_filter(segments: list[SegmentResult], fade_seconds: float) -> tuple[list[str], str]:
    inputs: list[str] = []
    filter_parts: list[str] = []

    for index, segment in enumerate(segments):
        inputs.extend(["-i", str(segment.path)])
        filter_parts.append(
            f"[{index}:v]setpts=PTS-STARTPTS[v{index}];"
            f"[{index}:a]asetpts=PTS-STARTPTS[a{index}]"
        )

    offsets, safe_fades, _ = compute_timeline(segments, fade_seconds)
    current_v = "v0"
    current_a = "a0"

    for index in range(1, len(segments)):
        safe_fade = safe_fades[index - 1]
        if safe_fade <= 0:
            raise VideoCombinerError("Fade duration is too long for one of the segments")
        offset = offsets[index]
        next_v = f"vx{index}"
        next_a = f"ax{index}"
        filter_parts.append(
            f"[{current_v}][v{index}]xfade=transition=fade:duration={safe_fade:.3f}:"
            f"offset={offset:.3f}[{next_v}];"
            f"[{current_a}][a{index}]acrossfade=d={safe_fade:.3f}:c1=tri:c2=tri[{next_a}]"
        )
        current_v = next_v
        current_a = next_a

    return inputs, ";".join(filter_parts) + f";[{current_v}]format=yuv420p[vout];[{current_a}]aformat=sample_rates=48000:channel_layouts=stereo[aout]"


def concatenate_with_fades(
    segments: list[SegmentResult],
    output_path: Path,
    fade_seconds: float,
    config: JobConfig,
) -> None:
    inputs, filter_complex = build_fade_filter(segments, fade_seconds)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        *inputs,
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-r",
        str(config.fps),
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        str(DEFAULT_AUDIO_RATE),
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    run_subprocess(command)


KARAOKE_PRIMARY_COLOR = "&H0000D7FF"  # gold, used for already-sung fill
KARAOKE_SECONDARY_COLOR = "&H00FFFFFF"  # white, not-yet-sung text
KARAOKE_OUTLINE_COLOR = "&H00101010"
KARAOKE_DIM_COLOR = "&H00888888"  # grey context (previous/next lines)


def format_ass_time(seconds: float) -> str:
    total_cs = int(round(max(seconds, 0.0) * 100))
    hours, total_cs = divmod(total_cs, 360000)
    minutes, total_cs = divmod(total_cs, 6000)
    secs, centis = divmod(total_cs, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def escape_ass_text(text: str) -> str:
    return text.replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def build_karaoke_segment(words: tuple[WordTiming, ...], line_start: float) -> str:
    """Build the karaoke run for one line using absolute word timing.

    Silences between words become plain ``\\k`` waits so the fill pauses during
    instrumental gaps instead of sweeping continuously, and the sung word fills
    with ``\\kf``. Durations are in centiseconds relative to the event start.
    """
    parts: list[str] = []
    # Work in absolute centiseconds so per-word rounding cannot accumulate drift
    # and desync the karaoke sweep from the audio over long lines.
    cursor_cs = int(round(line_start * 100))
    for position, word in enumerate(words):
        word_start_cs = int(round(word.start_seconds * 100))
        word_end_cs = max(word_start_cs + 1, int(round(word.end_seconds * 100)))
        gap_cs = word_start_cs - cursor_cs
        if gap_cs > 0:
            parts.append(f"{{\\k{gap_cs}}}")
        fill_cs = word_end_cs - word_start_cs
        separator = " " if position < len(words) - 1 else ""
        parts.append(f"{{\\kf{fill_cs}}}{escape_ass_text(word.text)}{separator}")
        cursor_cs = word_end_cs
    return "{\\r}" + "".join(parts)


def plain_line_text(line: CaptionLine) -> str:
    return escape_ass_text(" ".join(word.text for word in line.words))


def generate_karaoke_ass(
    lanes: "collections.OrderedDict[str, list[CaptionLine]]",
    ass_path: Path,
    config: JobConfig,
    total_duration: float,
    segment_boundaries: list[float] | None = None,
) -> None:
    width = config.output_width
    height = config.output_height
    lane_count = max(len(lanes), 1)
    lane_height = height / lane_count
    font_size = max(16, int(lane_height / 4.5))
    outline = max(1, font_size // 12)
    center_x = width // 2

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Karaoke,{config.lyric_font_name},{font_size},{KARAOKE_PRIMARY_COLOR},"
        f"{KARAOKE_SECONDARY_COLOR},{KARAOKE_OUTLINE_COLOR},&H64000000,1,0,0,0,100,100,0,0,1,"
        f"{outline},0,5,40,40,40,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events: list[str] = []
    for lane_index, (language, lines) in enumerate(lanes.items()):
        center_y = int(lane_height * (lane_index + 0.5))
        for line_index, line in enumerate(lines):
            start = line.start_seconds
            # Hold the line a short beat past its last word, but never let it span
            # a gap (e.g. an inter-song break) into the next line's start.
            hold_end = line.end_seconds + LYRIC_LINE_HOLD_SECONDS
            if segment_boundaries:
                # Cap the hold at the end of the segment this line belongs to so it
                # cannot bleed across an inter-song break into the next song. Select
                # by line START (which always sits strictly inside its own segment
                # window) rather than line END, which can drift onto the boundary.
                boundary = min(
                    (b for b in segment_boundaries if b > line.start_seconds),
                    default=total_duration,
                )
                hold_end = min(hold_end, boundary)
            if line_index + 1 < len(lines):
                end = min(hold_end, lines[line_index + 1].start_seconds)
            else:
                end = min(hold_end, total_duration)
            if end <= start:
                end = start + 0.1

            rows: list[str] = []
            if line_index > 0:
                rows.append(f"{{\\1c{KARAOKE_DIM_COLOR}}}{plain_line_text(lines[line_index - 1])}")
            rows.append(build_karaoke_segment(line.words, line.start_seconds))
            if line_index + 1 < len(lines):
                rows.append(f"{{\\1c{KARAOKE_DIM_COLOR}}}{plain_line_text(lines[line_index + 1])}")

            override = f"{{\\an5\\pos({center_x},{center_y})\\fs{font_size}}}"
            text = override + "\\N".join(rows)
            events.append(
                f"Dialogue: 0,{format_ass_time(start)},{format_ass_time(end)},Karaoke,"
                f"{language},0,0,0,,{text}"
            )

    ass_path.write_text("\n".join(header + events) + "\n", encoding="utf-8")


def ffmpeg_filter_path(path: Path) -> str:
    return (
        str(path.resolve())
        .replace("\\", "/")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )


def build_background_input(config: JobConfig, duration: float) -> list[str]:
    size = f"{config.output_width}x{config.output_height}"
    if config.lyric_background_type == "gradient":
        colors = config.lyric_background_colors
        source = (
            f"gradients=s={size}:r={config.fps}:d={duration:.3f}:"
            f"c0={colors[0]}:c1={colors[1]}:x0=0:y0=0:x1={config.output_width}:y1={config.output_height}"
        )
    else:
        color = config.lyric_background_colors[0]
        source = f"color=c={color}:s={size}:r={config.fps}:d={duration:.3f}"
    return ["-f", "lavfi", "-i", source]


def render_lyric_video(
    config: JobConfig,
    ass_path: Path,
    audio_source: Path,
    duration: float,
    progress_queue: queue.Queue[ProgressEvent],
) -> None:
    config.lyric_output_path.parent.mkdir(parents=True, exist_ok=True)
    progress_queue.put(ProgressEvent("log", "Rendering lyric video"))
    command = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        *build_background_input(config, duration),
        "-i",
        str(audio_source),
        "-filter_complex",
        f"[0:v]ass='{ffmpeg_filter_path(ass_path)}'[v]",
        "-map",
        "[v]",
        "-map",
        "1:a:0",
        "-t",
        format_ffmpeg_time(duration),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-r",
        str(config.fps),
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        str(DEFAULT_AUDIO_RATE),
        "-ac",
        "2",
        "-shortest",
        "-movflags",
        "+faststart",
        str(config.lyric_output_path),
    ]
    run_subprocess(command)
    progress_queue.put(ProgressEvent("log", f"Lyric video written: {config.lyric_output_path}"))


def extract_instrumental(
    combined_path: Path, temp_dir: Path, progress_queue: queue.Queue[ProgressEvent]
) -> Path:
    require_demucs()
    audio_wav = temp_dir / "combined_audio.wav"
    progress_queue.put(ProgressEvent("log", "Extracting audio for vocal removal"))
    run_subprocess(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-i",
            str(combined_path),
            "-vn",
            "-ac",
            "2",
            "-ar",
            "44100",
            str(audio_wav),
        ]
    )
    demucs_out = temp_dir / "demucs"
    progress_queue.put(ProgressEvent("log", "Removing vocals with Demucs (this can take a while)"))
    run_subprocess(
        [
            sys.executable,
            "-m",
            "demucs",
            "--two-stems=vocals",
            "-o",
            str(demucs_out),
            str(audio_wav),
        ]
    )
    matches = sorted(demucs_out.glob("**/no_vocals.*"))
    if not matches:
        raise VideoCombinerError("Demucs finished but no instrumental track was produced")
    return matches[0]


def require_demucs() -> None:
    if importlib.util.find_spec("demucs") is None:
        raise VideoCombinerError(
            "Instrumental (karaoke) audio requires Demucs.\n"
            "Install it with:\n  python -m pip install demucs"
        )


def ffmpeg_has_filter(name: str) -> bool:
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return False
    pattern = re.compile(rf"^\s*\S+\s+{re.escape(name)}\s", re.MULTILINE)
    return bool(pattern.search(result.stdout))


def require_lyric_dependencies(config: JobConfig) -> None:
    if not ffmpeg_has_filter("ass"):
        raise VideoCombinerError(
            "The lyric video needs ffmpeg built with libass (the 'ass' filter). "
            "Install an ffmpeg build that includes libass."
        )
    if config.lyric_background_type == "gradient" and not ffmpeg_has_filter("gradients"):
        raise VideoCombinerError(
            "Gradient backgrounds need ffmpeg's 'gradients' filter; "
            "use a solid background or upgrade ffmpeg."
        )
    if config.lyric_audio_mode == "instrumental":
        require_demucs()


def build_lyric_video(
    segments: list[SegmentResult],
    config: JobConfig,
    temp_dir: Path,
    total_duration: float,
    progress_queue: queue.Queue[ProgressEvent],
) -> None:
    break_gap = config.break_seconds
    gap_clip = temp_dir / "break_gap.mp4"
    if config.break_seconds > 0 and gap_clip.exists():
        # Use the real encoded gap length (AAC priming makes it drift slightly
        # from the requested value) so caption timing stays aligned.
        break_gap = ffprobe_duration(gap_clip)
    offsets, safe_fades, _ = compute_timeline(
        segments, config.transition_fade_seconds, break_gap
    )
    lanes = map_captions_to_timeline(segments, offsets, safe_fades)
    if not lanes:
        progress_queue.put(
            ProgressEvent("log", "No captions were available; skipping the lyric video")
        )
        return
    ass_path = temp_dir / "lyrics.ass"
    progress_queue.put(ProgressEvent("log", "Writing karaoke subtitles"))
    # Only cap caption holds at segment boundaries when there is an inter-song
    # break to bleed across; crossfades overlap segments and have no gap.
    segment_boundaries = None
    if config.break_seconds > 0:
        segment_boundaries = [
            offsets[position] + segment.duration_seconds
            for position, segment in enumerate(segments)
        ]
    generate_karaoke_ass(lanes, ass_path, config, total_duration, segment_boundaries)
    if config.lyric_audio_mode == "instrumental":
        audio_source = extract_instrumental(config.output_path, temp_dir, progress_queue)
    else:
        audio_source = config.output_path
    render_lyric_video(config, ass_path, audio_source, total_duration, progress_queue)


def build_break_clip(config: JobConfig, temp_dir: Path) -> Path:
    """Render a black + silent clip that exactly matches segment encode settings so
    it can be stream-copy concatenated between songs without re-encoding."""
    break_path = temp_dir / "break_gap.mp4"
    run_subprocess(
        ["ffmpeg", "-hide_banner", "-y",
         "-f", "lavfi", "-i",
         f"color=c=black:s={config.output_width}x{config.output_height}:r={config.fps}:d={config.break_seconds:.3f}",
         "-f", "lavfi", "-i",
         f"anullsrc=channel_layout=stereo:sample_rate={DEFAULT_AUDIO_RATE}",
         "-t", format_ffmpeg_time(config.break_seconds),
         "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         "-profile:v", "high", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ar", str(DEFAULT_AUDIO_RATE), "-ac", "2",
         "-movflags", "+faststart", str(break_path)]
    )
    return break_path


def concatenate_with_breaks(
    segments: list[SegmentResult], output_path: Path, temp_dir: Path, config: JobConfig
) -> None:
    break_path = build_break_clip(config, temp_dir)
    paths: list[Path] = []
    for position, segment in enumerate(segments):
        if position > 0:
            paths.append(break_path)
        paths.append(segment.path)
    list_path = temp_dir / "concat_list.txt"
    write_concat_list(paths, list_path)
    run_subprocess(
        ["ffmpeg", "-hide_banner", "-y", "-f", "concat", "-safe", "0",
         "-i", str(list_path), "-c", "copy", "-movflags", "+faststart", str(output_path)]
    )


def combine_segments(
    segments: list[SegmentResult],
    config: JobConfig,
    temp_dir: Path,
    progress_queue: queue.Queue[ProgressEvent],
) -> None:
    ordered_segments = sorted(segments, key=lambda segment: segment.index)
    config.output_path.parent.mkdir(parents=True, exist_ok=True)
    progress_queue.put(ProgressEvent("log", "Combining segments"))
    if config.break_seconds > 0 and len(ordered_segments) > 1:
        concatenate_with_breaks(ordered_segments, config.output_path, temp_dir, config)
    elif config.transition_fade_seconds > 0:
        concatenate_with_fades(ordered_segments, config.output_path, config.transition_fade_seconds, config)
    else:
        concatenate_without_fades(ordered_segments, config.output_path, temp_dir)
    progress_queue.put(ProgressEvent("log", f"Final video written: {config.output_path}"))

    if config.make_lyric_video:
        total_duration = ffprobe_duration(config.output_path)
        build_lyric_video(ordered_segments, config, temp_dir, total_duration, progress_queue)


def run_job(config: JobConfig, progress_queue: queue.Queue[ProgressEvent]) -> None:
    temp_root: Path | None = None
    try:
        require_dependencies()
        if any(video.remove_vocals for video in config.videos):
            require_demucs()
        if config.make_lyric_video:
            require_lyric_dependencies(config)
        temp_root = Path(tempfile.mkdtemp(prefix="youtube_video_combiner_"))
        progress_queue.put(ProgressEvent("log", f"Using temporary folder: {temp_root}"))
        max_workers = min(config.workers, len(config.videos))
        results: list[SegmentResult] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(process_single_video, video, temp_root, config, progress_queue)
                for video in config.videos
            ]
            for future in concurrent.futures.as_completed(futures):
                results.append(future.result())
        combine_segments(results, config, temp_root, progress_queue)
        progress_queue.put(ProgressEvent("done", "Completed", completed_units=len(config.videos), total_units=len(config.videos)))
    except Exception as exc:
        progress_queue.put(ProgressEvent("failed", error=str(exc)))
    finally:
        if temp_root is None:
            return
        if config.keep_temp:
            progress_queue.put(ProgressEvent("log", f"Kept temporary folder: {temp_root}"))
        else:
            shutil.rmtree(temp_root, ignore_errors=True)


class ProgressDialog:
    def __init__(self, config: JobConfig, parent: "tk.Misc | None" = None,
                 on_finish: "Callable[[bool], None] | None" = None):
        if tk is None or ttk is None:
            raise VideoCombinerError("Tkinter is not available; cannot show progress dialog")
        self.config = config
        self.queue: queue.Queue[ProgressEvent] = queue.Queue()
        self.completed = 0.0
        self.total = float(len(config.videos))
        self.finished = False
        self.failed_error: str | None = None
        self.on_finish = on_finish
        self.embedded = parent is not None
        self._alive = True

        if self.embedded:
            self.root = tk.Toplevel(parent)
        else:
            self.root = tk.Tk()
        self.root.title("Rendering — YouTube Video Combiner")
        self.root.geometry("720x420")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.status_var = tk.StringVar(value="Starting...")
        ttk.Label(self.root, textvariable=self.status_var).pack(fill="x", padx=12, pady=(12, 4))

        self.progress = ttk.Progressbar(self.root, maximum=self.total + 1, mode="determinate")
        self.progress.pack(fill="x", padx=12, pady=4)

        self.log = tk.Text(self.root, height=18, wrap="word")
        self.log.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self.log.configure(state="disabled")

    def append_log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{timestamp}] {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        self.status_var.set(message)

    def start(self) -> int:
        worker = threading.Thread(target=run_job, args=(self.config, self.queue), daemon=True)
        worker.start()
        self.root.after(PROGRESS_POLL_MS, self.poll_queue)
        if not self.embedded:
            self.root.mainloop()
        return 1 if self.failed_error else 0

    def poll_queue(self) -> None:
        if not self._alive:
            return
        while True:
            try:
                event = self.queue.get_nowait()
            except queue.Empty:
                break

            if event.kind == "log":
                self.append_log(event.message)
            elif event.kind == "step_complete":
                self.completed += event.completed_units or 0
                self.progress["value"] = self.completed
                self.append_log(f"Completed {int(self.completed)} of {int(self.total)} video segments")
            elif event.kind == "done":
                self.progress["value"] = self.total + 1
                self.append_log(event.message)
                self.finished = True
                messagebox.showinfo("YouTube Video Combiner", f"Completed:\n{self.config.output_path}", parent=self.root)
                self._teardown(False)
                return
            elif event.kind == "failed":
                self.failed_error = event.error or "Unknown error"
                self.append_log(f"Failed: {self.failed_error}")
                self.finished = True
                messagebox.showerror("YouTube Video Combiner", self.failed_error, parent=self.root)
                self._teardown(True)
                return

        self.root.after(PROGRESS_POLL_MS, self.poll_queue)

    def _teardown(self, failed: bool) -> None:
        self._alive = False
        self.root.destroy()
        if self.on_finish is not None:
            self.on_finish(failed)

    def on_close(self) -> None:
        if self.finished:
            return
        # Closing mid-render would orphan the poll loop, strand the parent's Render
        # button, and (with a daemon worker) risk killing FFmpeg/Demucs. Keep the
        # dialog open until the job finishes; there is no cancellation yet.
        messagebox.showinfo(
            "YouTube Video Combiner",
            "Rendering is still in progress. Please wait until it finishes.",
            parent=self.root,
        )


@dataclass
class VideoDraft:
    """Mutable per-video state edited in the GUI (kept separate from the frozen
    engine VideoSpec, which is built at render time)."""
    name: str = ""
    url: str = ""
    start: str = ""
    end: str = ""
    max_height: int | None = None
    remove_vocals: bool = False
    caption_langs: str = DEFAULT_CAPTION_LANGUAGE
    duration: float | None = None
    heights: tuple[int, ...] = ()

    def quality_label(self) -> str:
        return f"{self.max_height}p" if self.max_height else "Best"


BEST_QUALITY_LABEL = "Best available"


def draft_to_manifest_video(draft: VideoDraft) -> dict[str, Any]:
    entry: dict[str, Any] = {"link": draft.url.strip()}
    if draft.name.strip():
        entry["name"] = draft.name.strip()
    if draft.start.strip():
        entry["startTime"] = draft.start.strip()
    if draft.end.strip():
        entry["endTime"] = draft.end.strip()
    if draft.max_height:
        entry["maxHeight"] = draft.max_height
    if draft.remove_vocals:
        entry["karaoke"] = True
    langs = [item.strip() for item in draft.caption_langs.split(",") if item.strip()]
    if langs:
        entry["captionLanguages"] = langs
    return entry


def manifest_video_to_draft(raw: dict[str, Any]) -> VideoDraft:
    langs = raw.get("captionLanguages")
    if isinstance(langs, str):
        langs_text = langs
    elif isinstance(langs, (list, tuple)):
        langs_text = ", ".join(str(item) for item in langs)
    else:
        langs_text = DEFAULT_CAPTION_LANGUAGE
    height = raw.get("maxHeight", raw.get("quality"))
    return VideoDraft(
        name=str(raw.get("name") or ""),
        url=str(raw.get("link") or ""),
        start=str(raw.get("startTime") or ""),
        end=str(raw.get("endTime") or ""),
        max_height=int(height) if isinstance(height, (int, float)) and height else None,
        remove_vocals=bool(raw.get("karaoke") or raw.get("removeVocals")),
        caption_langs=langs_text,
    )


class VideoAuthoringApp:
    """Tkinter authoring UI: add URLs, set boundaries/quality/karaoke per video,
    reorder, choose global fades/break/output, then render."""

    def __init__(self, preload: Path | None = None):
        if tk is None or ttk is None:
            raise VideoCombinerError("Tkinter is not available; cannot open the authoring window")
        self.drafts: list[VideoDraft] = []
        self.selected_index: int | None = None
        self._loading = False
        self._probe_seq = 0
        self._probe_gen: dict[int, int] = {}
        self.base_manifest: dict[str, Any] = {}
        self._rendering = False
        self.probe_queue: "queue.Queue[tuple[int, VideoDraft, object]]" = queue.Queue()

        self.root = tk.Tk()
        self.root.title("YouTube Video Combiner")
        self.root.geometry("980x720")
        self.root.protocol("WM_DELETE_WINDOW", self._on_root_close)
        self._build_widgets()
        self.root.after(PROGRESS_POLL_MS, self._poll_probe_queue)
        if preload is not None and preload.exists():
            self._load_manifest_path(preload)

    # ---- layout ---------------------------------------------------------
    def _build_widgets(self) -> None:
        add_frame = ttk.LabelFrame(self.root, text="Add video")
        add_frame.pack(fill="x", padx=10, pady=(10, 4))
        self.url_var = tk.StringVar()
        ttk.Label(add_frame, text="YouTube URL:").grid(row=0, column=0, padx=6, pady=6, sticky="w")
        url_entry = ttk.Entry(add_frame, textvariable=self.url_var, width=70)
        url_entry.grid(row=0, column=1, padx=6, pady=6, sticky="we")
        url_entry.bind("<Return>", lambda _e: self._add_video())
        ttk.Button(add_frame, text="Add", command=self._add_video).grid(row=0, column=2, padx=6)
        add_frame.columnconfigure(1, weight=1)

        middle = ttk.Frame(self.root)
        middle.pack(fill="both", expand=True, padx=10, pady=4)

        list_frame = ttk.LabelFrame(middle, text="Videos (render order)")
        list_frame.pack(side="left", fill="both", expand=True)
        columns = ("order", "name", "start", "end", "quality", "karaoke", "langs")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", height=12)
        headings = {
            "order": ("#", 40), "name": ("Name", 190), "start": ("Start", 70),
            "end": ("End", 70), "quality": ("Quality", 80), "karaoke": ("Karaoke", 70),
            "langs": ("Captions", 90),
        }
        for key, (label, width) in headings.items():
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, anchor="center")
        self.tree.column("name", anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        tree_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        tree_scroll.pack(side="left", fill="y")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        order_frame = ttk.Frame(list_frame)
        order_frame.pack(side="left", fill="y", padx=4)
        ttk.Button(order_frame, text="↑ Up", command=lambda: self._move(-1)).pack(fill="x", pady=2)
        ttk.Button(order_frame, text="↓ Down", command=lambda: self._move(1)).pack(fill="x", pady=2)
        ttk.Button(order_frame, text="Remove", command=self._remove).pack(fill="x", pady=2)

        self._build_editor(middle)
        self._build_global_controls()

    def _build_editor(self, parent: "ttk.Frame") -> None:
        editor = ttk.LabelFrame(parent, text="Selected video")
        editor.pack(side="left", fill="y", padx=(8, 0))
        self.editor = editor

        self.name_var = tk.StringVar()
        self.start_var = tk.StringVar()
        self.end_var = tk.StringVar()
        self.quality_var = tk.StringVar(value=BEST_QUALITY_LABEL)
        self.karaoke_var = tk.BooleanVar(value=False)
        self.langs_var = tk.StringVar(value=DEFAULT_CAPTION_LANGUAGE)
        self.duration_label_var = tk.StringVar(value="Duration: unknown — click Fetch info")

        row = 0
        ttk.Label(editor, text="Name:").grid(row=row, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(editor, textvariable=self.name_var, width=28).grid(row=row, column=1, padx=6, pady=4)
        self.name_var.trace_add("write", lambda *_: self._writeback())

        row += 1
        ttk.Button(editor, text="Fetch info (title/duration/quality)",
                   command=self._fetch_info).grid(row=row, column=0, columnspan=2, padx=6, pady=4, sticky="we")
        row += 1
        ttk.Label(editor, textvariable=self.duration_label_var).grid(
            row=row, column=0, columnspan=2, sticky="w", padx=6)

        row += 1
        ttk.Label(editor, text="Start (SS/MM:SS):").grid(row=row, column=0, sticky="w", padx=6, pady=(8, 0))
        ttk.Entry(editor, textvariable=self.start_var, width=12).grid(row=row, column=1, sticky="w", padx=6, pady=(8, 0))
        self.start_var.trace_add("write", lambda *_: self._on_start_entry())
        row += 1
        self.start_scale = ttk.Scale(editor, from_=0, to=1, orient="horizontal",
                                     command=self._on_start_slider, length=240)
        self.start_scale.grid(row=row, column=0, columnspan=2, padx=6, sticky="we")

        row += 1
        ttk.Label(editor, text="End (SS/MM:SS):").grid(row=row, column=0, sticky="w", padx=6, pady=(8, 0))
        ttk.Entry(editor, textvariable=self.end_var, width=12).grid(row=row, column=1, sticky="w", padx=6, pady=(8, 0))
        self.end_var.trace_add("write", lambda *_: self._on_end_entry())
        row += 1
        self.end_scale = ttk.Scale(editor, from_=0, to=1, orient="horizontal",
                                   command=self._on_end_slider, length=240)
        self.end_scale.grid(row=row, column=0, columnspan=2, padx=6, sticky="we")

        row += 1
        ttk.Label(editor, text="Quality:").grid(row=row, column=0, sticky="w", padx=6, pady=(8, 0))
        self.quality_combo = ttk.Combobox(editor, textvariable=self.quality_var, state="readonly",
                                          values=[BEST_QUALITY_LABEL], width=16)
        self.quality_combo.grid(row=row, column=1, sticky="w", padx=6, pady=(8, 0))
        self.quality_combo.bind("<<ComboboxSelected>>", lambda _e: self._writeback())

        row += 1
        ttk.Checkbutton(editor, text="Karaoke (remove vocals)", variable=self.karaoke_var,
                        command=self._writeback).grid(row=row, column=0, columnspan=2, sticky="w", padx=6, pady=(8, 0))
        row += 1
        ttk.Label(editor, text="Captions (comma langs):").grid(row=row, column=0, sticky="w", padx=6, pady=(8, 0))
        ttk.Entry(editor, textvariable=self.langs_var, width=14).grid(row=row, column=1, sticky="w", padx=6, pady=(8, 0))
        self.langs_var.trace_add("write", lambda *_: self._writeback())
        self._set_editor_state("disabled")

    def _build_global_controls(self) -> None:
        globals_frame = ttk.LabelFrame(self.root, text="Output settings")
        globals_frame.pack(fill="x", padx=10, pady=4)

        self.output_var = tk.StringVar(value=str(Path.cwd() / "combined_output.mp4"))
        ttk.Label(globals_frame, text="Output file:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(globals_frame, textvariable=self.output_var, width=52).grid(row=0, column=1, columnspan=3, sticky="we", padx=6)
        ttk.Button(globals_frame, text="Browse", command=self._browse_output).grid(row=0, column=4, padx=6)

        self.width_var = tk.IntVar(value=1280)
        self.height_var = tk.IntVar(value=720)
        ttk.Label(globals_frame, text="Width:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        ttk.Spinbox(globals_frame, from_=2, to=3840, increment=2, textvariable=self.width_var, width=8).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(globals_frame, text="Height:").grid(row=1, column=2, sticky="w", padx=6)
        ttk.Spinbox(globals_frame, from_=2, to=2160, increment=2, textvariable=self.height_var, width=8).grid(row=1, column=3, sticky="w", padx=6)

        self.fade_in_var = tk.DoubleVar(value=0.0)
        self.fade_out_var = tk.DoubleVar(value=0.0)
        self.break_var = tk.DoubleVar(value=0.0)
        ttk.Label(globals_frame, text="Fade in (s):").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        ttk.Spinbox(globals_frame, from_=0, to=30, increment=0.5, textvariable=self.fade_in_var, width=8).grid(row=2, column=1, sticky="w", padx=6)
        ttk.Label(globals_frame, text="Fade out (s):").grid(row=2, column=2, sticky="w", padx=6)
        ttk.Spinbox(globals_frame, from_=0, to=30, increment=0.5, textvariable=self.fade_out_var, width=8).grid(row=2, column=3, sticky="w", padx=6)
        ttk.Label(globals_frame, text="Break between songs (s, max 10):").grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        ttk.Spinbox(globals_frame, from_=0, to=MAX_BREAK_SECONDS, increment=0.5, textvariable=self.break_var, width=8).grid(row=3, column=2, sticky="w", padx=6)

        self.lyric_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(globals_frame, text="Also make karaoke lyric video", variable=self.lyric_var).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        self.lyric_bg_var = tk.StringVar(value=DEFAULT_LYRIC_BACKGROUND_TYPE)
        ttk.Label(globals_frame, text="Lyric background:").grid(row=4, column=2, sticky="w", padx=6)
        ttk.Combobox(globals_frame, textvariable=self.lyric_bg_var, state="readonly",
                     values=["solid", "gradient"], width=10).grid(row=4, column=3, sticky="w", padx=6)
        self.lyric_audio_var = tk.StringVar(value="original")
        ttk.Label(globals_frame, text="Lyric audio:").grid(row=5, column=0, sticky="w", padx=6, pady=4)
        ttk.Combobox(globals_frame, textvariable=self.lyric_audio_var, state="readonly",
                     values=list(LYRIC_AUDIO_MODES), width=12).grid(row=5, column=1, sticky="w", padx=6)
        globals_frame.columnconfigure(1, weight=1)

        actions = ttk.Frame(self.root)
        actions.pack(fill="x", padx=10, pady=(4, 10))
        ttk.Button(actions, text="Open manifest…", command=self._open_manifest).pack(side="left")
        ttk.Button(actions, text="Save manifest…", command=self._save_manifest).pack(side="left", padx=6)
        self.render_button = ttk.Button(actions, text="Render final video", command=self._render)
        self.render_button.pack(side="right")

    # ---- draft/list management -----------------------------------------
    def _add_video(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Add video", "Enter a YouTube URL first.", parent=self.root)
            return
        self.drafts.append(VideoDraft(name=f"Song {len(self.drafts) + 1}", url=url))
        self.url_var.set("")
        self._refresh_tree(select=len(self.drafts) - 1)

    def _remove(self) -> None:
        if self.selected_index is None:
            return
        del self.drafts[self.selected_index]
        self.selected_index = None
        self._refresh_tree()
        self._set_editor_state("disabled")

    def _move(self, delta: int) -> None:
        index = self.selected_index
        if index is None:
            return
        target = index + delta
        if not 0 <= target < len(self.drafts):
            return
        self.drafts[index], self.drafts[target] = self.drafts[target], self.drafts[index]
        self._refresh_tree(select=target)

    def _refresh_tree(self, select: int | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for position, draft in enumerate(self.drafts):
            self.tree.insert("", "end", iid=str(position), values=(
                position + 1, draft.name or draft.url, draft.start or "0:00",
                draft.end or "end", draft.quality_label(),
                "Yes" if draft.remove_vocals else "No", draft.caption_langs,
            ))
        if select is not None and 0 <= select < len(self.drafts):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))

    def _on_select(self, _event: object) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        self.selected_index = int(selection[0])
        self._load_editor(self.drafts[self.selected_index])

    def _load_editor(self, draft: VideoDraft) -> None:
        self._loading = True
        self._set_editor_state("normal")
        self.name_var.set(draft.name)
        self.start_var.set(draft.start)
        self.end_var.set(draft.end)
        self.karaoke_var.set(draft.remove_vocals)
        self.langs_var.set(draft.caption_langs)
        self._refresh_quality_choices(draft)
        self.quality_var.set(draft.quality_label() if draft.max_height else BEST_QUALITY_LABEL)
        self._configure_sliders(draft)
        if draft.duration is not None:
            self.duration_label_var.set(f"Duration: {format_ffmpeg_time(draft.duration)}")
        else:
            self.duration_label_var.set("Duration: unknown — click Fetch info")
        self._loading = False

    def _refresh_quality_choices(self, draft: VideoDraft) -> None:
        values = [BEST_QUALITY_LABEL] + [f"{h}p" for h in draft.heights]
        self.quality_combo.configure(values=values)

    def _configure_sliders(self, draft: VideoDraft) -> None:
        upper = draft.duration if draft.duration and draft.duration > 0 else 0.0
        state = "normal" if upper > 0 else "disabled"
        for scale in (self.start_scale, self.end_scale):
            scale.configure(state=state)
            scale.configure(to=upper if upper > 0 else 1)
        if upper > 0:
            self.start_scale.set(parse_time_safe(draft.start, 0.0))
            self.end_scale.set(parse_time_safe(draft.end, upper))

    def _set_editor_state(self, state: str) -> None:
        for child in self.editor.winfo_children():
            try:
                child.configure(state=state)
            except tk.TclError:
                pass

    # ---- editor field callbacks ----------------------------------------
    def _writeback(self) -> None:
        if self._loading or self.selected_index is None:
            return
        draft = self.drafts[self.selected_index]
        draft.name = self.name_var.get()
        draft.start = self.start_var.get().strip()
        draft.end = self.end_var.get().strip()
        draft.remove_vocals = self.karaoke_var.get()
        draft.caption_langs = self.langs_var.get()
        label = self.quality_var.get()
        draft.max_height = None if label == BEST_QUALITY_LABEL else int(label.rstrip("p"))
        self._refresh_tree(select=self.selected_index)

    def _on_start_entry(self) -> None:
        if self._loading:
            return
        draft = self._current()
        if draft and draft.duration:
            self._loading = True
            self.start_scale.set(parse_time_safe(self.start_var.get(), 0.0))
            self._loading = False
        self._writeback()

    def _on_end_entry(self) -> None:
        if self._loading:
            return
        draft = self._current()
        if draft and draft.duration:
            self._loading = True
            self.end_scale.set(parse_time_safe(self.end_var.get(), draft.duration))
            self._loading = False
        self._writeback()

    def _on_start_slider(self, value: str) -> None:
        if self._loading:
            return
        self._loading = True
        self.start_var.set(format_ffmpeg_time(float(value)))
        self._loading = False
        self._writeback()

    def _on_end_slider(self, value: str) -> None:
        if self._loading:
            return
        self._loading = True
        self.end_var.set(format_ffmpeg_time(float(value)))
        self._loading = False
        self._writeback()

    def _current(self) -> VideoDraft | None:
        if self.selected_index is None:
            return None
        return self.drafts[self.selected_index]

    # ---- async metadata probe ------------------------------------------
    def _fetch_info(self) -> None:
        draft = self._current()
        if draft is None:
            return
        if not draft.url.strip():
            messagebox.showwarning("Fetch info", "This video has no URL.", parent=self.root)
            return
        self._probe_seq += 1
        generation = self._probe_seq
        self._probe_gen[id(draft)] = generation
        self.duration_label_var.set("Fetching video info…")
        url = draft.url.strip()

        def worker() -> None:
            try:
                probe = probe_video_info(url)
                self.probe_queue.put((generation, draft, probe))
            except Exception as exc:  # noqa: BLE001 - reported to the UI
                self.probe_queue.put((generation, draft, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_probe_queue(self) -> None:
        while True:
            try:
                generation, draft, payload = self.probe_queue.get_nowait()
            except queue.Empty:
                break
            # Identity-based lookup: reorder/remove/open must never apply a probe
            # result to the wrong video. A superseded generation is discarded.
            if self._probe_gen.get(id(draft)) != generation:
                continue
            index = next((i for i, d in enumerate(self.drafts) if d is draft), None)
            if index is None:
                continue  # the video was removed while its probe was in flight
            is_selected = index == self.selected_index
            if isinstance(payload, Exception):
                if is_selected:
                    self.duration_label_var.set("Fetch failed")
                messagebox.showerror("Fetch info", str(payload), parent=self.root)
                continue
            draft.duration = payload.duration_seconds
            draft.heights = payload.heights
            if payload.title and (not draft.name or draft.name.startswith("Song ")):
                draft.name = payload.title
            self._refresh_tree(select=self.selected_index)
            if is_selected:
                self._load_editor(draft)
        self.root.after(PROGRESS_POLL_MS, self._poll_probe_queue)

    # ---- manifest / render ---------------------------------------------
    def _read_int(self, var: "tk.IntVar", name: str) -> int:
        try:
            return int(var.get())
        except (tk.TclError, ValueError):
            raise VideoCombinerError(f"{name} must be a whole number") from None

    def _read_float(self, var: "tk.DoubleVar", name: str) -> float:
        try:
            raw = var.get()
        except tk.TclError:
            # An empty or non-numeric fade/break spinbox is treated as 0 rather
            # than blocking the whole render on an optional field.
            return 0.0
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise VideoCombinerError(f"{name} must be a number") from None

    def _gui_manifest(self) -> dict[str, Any]:
        # Start from the last-loaded manifest so fields the GUI does not model
        # (outputName, transitionFadeSeconds, global captionLanguages, lyric
        # colors/font/output, etc.) survive an Open -> edit -> Save/Render cycle.
        manifest: dict[str, Any] = copy.deepcopy(self.base_manifest) if self.base_manifest else {}
        manifest["videos"] = [draft_to_manifest_video(d) for d in self.drafts]
        manifest["outputWidthPx"] = self._read_int(self.width_var, "Width")
        manifest["outputHeightPx"] = self._read_int(self.height_var, "Height")
        manifest["outputPath"] = self.output_var.get().strip()
        manifest["introFadeSeconds"] = self._read_float(self.fade_in_var, "Fade in")
        manifest["outroFadeSeconds"] = self._read_float(self.fade_out_var, "Fade out")
        manifest["breakSeconds"] = self._read_float(self.break_var, "Break between songs")
        # Drop legacy aliases so they cannot contradict the canonical keys above.
        for alias in ("fadeInSeconds", "fadeOutSeconds", "breakBetweenSongsSeconds"):
            manifest.pop(alias, None)
        # A break and a crossfade transition are mutually exclusive, and the GUI
        # only exposes breaks. Clear any inherited crossfade so a break the user
        # sets here doesn't fail validation on a field they can't edit.
        if manifest["breakSeconds"] > 0:
            manifest.pop("transitionFadeSeconds", None)
        if self.lyric_var.get():
            lyric = manifest.get("lyricVideo")
            lyric = dict(lyric) if isinstance(lyric, dict) else {}
            lyric["background"] = self.lyric_bg_var.get()
            lyric["audioMode"] = self.lyric_audio_var.get()
            manifest["lyricVideo"] = lyric
        return manifest

    def _load_manifest_path(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            messagebox.showerror("Open manifest", f"Could not read manifest: {exc}", parent=self.root)
            return
        if not isinstance(raw, dict):
            messagebox.showerror("Open manifest", "Manifest must be a JSON object.", parent=self.root)
            return
        # Coerce optional scalar fades/break leniently: absent/blank/unparseable
        # values default to 0 so opening a manifest never hard-fails on an
        # optional field. The engine's load_config still strictly re-validates
        # everything at render time.
        intro = coerce_seconds(raw.get("introFadeSeconds", raw.get("fadeInSeconds")))
        outro = coerce_seconds(raw.get("outroFadeSeconds", raw.get("fadeOutSeconds")))
        brk = coerce_seconds(raw.get("breakSeconds", raw.get("breakBetweenSongsSeconds")))
        self.base_manifest = raw
        self.drafts = [manifest_video_to_draft(v) for v in raw.get("videos", []) if isinstance(v, dict)]
        self._probe_gen.clear()
        if isinstance(raw.get("outputWidthPx"), int):
            self.width_var.set(raw["outputWidthPx"])
        if isinstance(raw.get("outputHeightPx"), int):
            self.height_var.set(raw["outputHeightPx"])
        if raw.get("outputPath"):
            self.output_var.set(str(raw["outputPath"]))
        self.fade_in_var.set(intro)
        self.fade_out_var.set(outro)
        self.break_var.set(brk)
        lyric = raw.get("lyricVideo")
        # The lyric video is on by default (matching the engine); a manifest has
        # no way to express "off", so absence does not disable it.
        self.lyric_var.set(True)
        if isinstance(lyric, dict):
            self.lyric_bg_var.set(str(lyric.get("background", DEFAULT_LYRIC_BACKGROUND_TYPE)))
            self.lyric_audio_var.set(str(lyric.get("audioMode", "original")))
        self.selected_index = None
        self._refresh_tree()
        self._set_editor_state("disabled")

    def _open_manifest(self) -> None:
        selected = filedialog.askopenfilename(
            title="Open manifest", filetypes=[("JSON files", "*.json"), ("All files", "*.*")], parent=self.root)
        if selected:
            self._load_manifest_path(Path(selected))

    def _save_manifest(self) -> None:
        selected = filedialog.asksaveasfilename(
            title="Save manifest", defaultextension=".json",
            filetypes=[("JSON files", "*.json")], parent=self.root)
        if not selected:
            return
        try:
            manifest = self._gui_manifest()
            Path(selected).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        except (OSError, VideoCombinerError) as exc:
            messagebox.showerror("Save manifest", str(exc), parent=self.root)
            return
        messagebox.showinfo("Save manifest", f"Saved to {selected}", parent=self.root)

    def _browse_output(self) -> None:
        selected = filedialog.asksaveasfilename(
            title="Output video", defaultextension=".mp4",
            filetypes=[("MP4 video", "*.mp4")], parent=self.root)
        if selected:
            self.output_var.set(selected)

    def _render(self) -> None:
        if not self.drafts:
            messagebox.showwarning("Render", "Add at least one video first.", parent=self.root)
            return
        if any(not d.url.strip() for d in self.drafts):
            messagebox.showwarning("Render", "Every video needs a URL.", parent=self.root)
            return
        tmp_dir = Path(tempfile.mkdtemp(prefix="yvc_gui_"))
        manifest_path = tmp_dir / "manifest.json"
        try:
            manifest = self._gui_manifest()
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            config = load_config(
                input_path=manifest_path, output_path=None, output_dir=None, output_name=None,
                transition_fade_override=None, workers=DEFAULT_WORKERS, fps=DEFAULT_FPS, keep_temp=False,
                caption_langs_override=None, make_lyric_video=self.lyric_var.get(),
                lyric_output=None, lyric_background_override=None, lyric_colors_override=None,
                lyric_font_override=None, lyric_audio_override=None,
            )
        except (OSError, VideoCombinerError) as exc:
            messagebox.showerror("Render", str(exc), parent=self.root)
            return
        finally:
            # load_config has fully parsed the manifest; the temp file is no
            # longer needed, so remove it instead of leaking a temp directory.
            shutil.rmtree(tmp_dir, ignore_errors=True)
        self.render_button.configure(state="disabled")
        self._rendering = True
        dialog = ProgressDialog(config, parent=self.root, on_finish=self._on_render_finish)
        dialog.start()

    def _on_render_finish(self, _failed: bool) -> None:
        self._rendering = False
        try:
            self.render_button.configure(state="normal")
        except tk.TclError:
            pass  # the app may already be closing

    def _on_root_close(self) -> None:
        # Refuse to tear down the main window (and its daemon render thread) while
        # a render is in progress, which would abandon/kill FFmpeg or Demucs.
        if self._rendering:
            messagebox.showinfo(
                "YouTube Video Combiner",
                "A render is in progress. Please wait until it finishes before closing.",
                parent=self.root,
            )
            return
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def parse_time_safe(text: str, default: float) -> float:
    try:
        return parse_time(text, "time")
    except VideoCombinerError:
        return default


def choose_input_file() -> Path | None:
    if tk is None or filedialog is None:
        raise VideoCombinerError("No input JSON path was provided and Tkinter is not available")
    root = tk.Tk()
    root.withdraw()
    selected = filedialog.askopenfilename(
        title="Select input JSON",
        filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
    )
    root.destroy()
    return Path(selected) if selected else None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download, trim, and combine YouTube videos from JSON.")
    parser.add_argument("input_json", nargs="?", type=Path, help="Path to input JSON manifest")
    parser.add_argument("-o", "--output", type=Path, help="Full output MP4 path")
    parser.add_argument("--output-dir", type=Path, help="Output folder. Can also be set with JSON outputPath.")
    parser.add_argument("--output-name", help="Output file name. Can also be set with JSON outputName.")
    parser.add_argument(
        "--transition-fade-seconds",
        type=float,
        help="Audio/video fade duration at transitions. Overrides JSON transitionFadeSeconds.",
    )
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel download/trim workers")
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS, help="Output frame rate")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary downloaded and segment files")
    parser.add_argument("--no-dialog", action="store_true", help="Run in console mode without the progress dialog")
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Launch the Tkinter authoring window to build the manifest interactively.",
    )
    parser.add_argument("--intro-fade", type=float, help="Whole-video fade-in seconds. Overrides JSON introFadeSeconds.")
    parser.add_argument("--outro-fade", type=float, help="Whole-video fade-out seconds. Overrides JSON outroFadeSeconds.")
    parser.add_argument(
        "--break-seconds",
        type=float,
        help=f"Silent break inserted between songs (max {int(MAX_BREAK_SECONDS)}s). Overrides JSON breakSeconds.",
    )
    parser.add_argument(
        "--caption-langs",
        help="Comma-separated caption languages for every video (overrides JSON captionLanguages).",
    )
    lyric_group = parser.add_mutually_exclusive_group()
    lyric_group.add_argument(
        "--lyric-video",
        dest="lyric_video",
        action="store_true",
        default=None,
        help="Also produce the standalone karaoke lyric video (default).",
    )
    lyric_group.add_argument(
        "--no-lyric-video",
        dest="lyric_video",
        action="store_false",
        help="Skip the lyric video and only produce the combined video.",
    )
    parser.add_argument("--lyric-output", type=Path, help="Full output MP4 path for the lyric video.")
    parser.add_argument(
        "--lyric-background",
        choices=("solid", "gradient"),
        help="Lyric video background style. Overrides JSON lyricVideo.background.",
    )
    parser.add_argument(
        "--lyric-color",
        action="append",
        help="Background color (repeat for gradient stops). Overrides JSON lyricVideo.colors.",
    )
    parser.add_argument("--lyric-font-name", help="Font for the lyric video (e.g. 'Nirmala UI').")
    parser.add_argument(
        "--lyric-audio",
        choices=LYRIC_AUDIO_MODES,
        help="'original' for a lyric video or 'instrumental' for a karaoke video (Demucs vocal removal).",
    )
    return parser


def run_console(config: JobConfig) -> int:
    progress_queue: queue.Queue[ProgressEvent] = queue.Queue()
    worker = threading.Thread(target=run_job, args=(config, progress_queue), daemon=True)
    worker.start()

    failed = False
    while worker.is_alive() or not progress_queue.empty():
        try:
            event = progress_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        if event.kind == "log":
            print(event.message, flush=True)
        elif event.kind == "step_complete":
            print("Completed a segment", flush=True)
        elif event.kind == "done":
            print(event.message, flush=True)
        elif event.kind == "failed":
            print(f"Failed: {event.error}", file=sys.stderr, flush=True)
            failed = True
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.no_dialog and args.input_json is None and not args.gui:
        parser.error("--no-dialog requires an input JSON manifest")

    try:
        if args.gui or (args.input_json is None and not args.no_dialog):
            if tk is None:
                raise VideoCombinerError("Tkinter is not available; pass an input JSON manifest instead")
            return VideoAuthoringApp(preload=args.input_json).run()
        input_json = args.input_json or choose_input_file()
        if input_json is None:
            return 1
        caption_override = None
        if args.caption_langs:
            caption_override = parse_caption_languages(
                [item.strip() for item in args.caption_langs.split(",") if item.strip()],
                "--caption-langs",
            )
        color_override = None
        if args.lyric_color:
            color_override = parse_color_list(args.lyric_color, "--lyric-color")
        config = load_config(
            input_path=input_json,
            output_path=args.output,
            output_dir=args.output_dir,
            output_name=args.output_name,
            transition_fade_override=args.transition_fade_seconds,
            workers=args.workers,
            fps=args.fps,
            keep_temp=args.keep_temp,
            caption_langs_override=caption_override,
            make_lyric_video=True if args.lyric_video is None else args.lyric_video,
            lyric_output=args.lyric_output,
            lyric_background_override=args.lyric_background,
            lyric_colors_override=color_override,
            lyric_font_override=args.lyric_font_name,
            lyric_audio_override=args.lyric_audio,
            intro_fade_override=args.intro_fade,
            outro_fade_override=args.outro_fade,
            break_override=args.break_seconds,
        )
        if args.no_dialog:
            return run_console(config)
        dialog = ProgressDialog(config)
        return dialog.start()
    except VideoCombinerError as exc:
        if messagebox is not None and not args.no_dialog:
            messagebox.showerror("YouTube Video Combiner", str(exc))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
