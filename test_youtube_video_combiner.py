"""Network-free unit tests for youtube_video_combiner.

Run with: python -m unittest test_youtube_video_combiner
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import youtube_video_combiner as yc


def make_segment(index, duration, trim_start=0.0, tracks=()):
    return yc.SegmentResult(index, Path(f"seg{index}.mp4"), duration, trim_start, tuple(tracks))


def make_config(**overrides):
    defaults = dict(
        videos=[],
        output_width=1280,
        output_height=720,
        output_path=Path("out.mp4"),
        transition_fade_seconds=0.0,
        workers=1,
        fps=30,
        keep_temp=False,
        make_lyric_video=True,
        lyric_output_path=Path("out_lyrics.mp4"),
        lyric_background_type="solid",
        lyric_background_colors=("#101020",),
        lyric_font_name="Nirmala UI",
        lyric_audio_mode="original",
    )
    defaults.update(overrides)
    return yc.JobConfig(**defaults)


def load_manifest_config(manifest, **kwargs):
    path = Path(tempfile.mkdtemp()) / "in.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    params = dict(
        input_path=path,
        output_path=None,
        output_dir=None,
        output_name=None,
        transition_fade_override=None,
        workers=1,
        fps=30,
        keep_temp=False,
        caption_langs_override=None,
        make_lyric_video=True,
        lyric_output=None,
        lyric_background_override=None,
        lyric_colors_override=None,
        lyric_font_override=None,
        lyric_audio_override=None,
    )
    params.update(kwargs)
    return yc.load_config(**params)


class CaptionLanguageTests(unittest.TestCase):
    def test_none_returns_none(self):
        self.assertIsNone(yc.parse_caption_languages(None, "x"))

    def test_string_becomes_single(self):
        self.assertEqual(yc.parse_caption_languages("hi", "x"), ("hi",))

    def test_dedupe_preserves_order(self):
        self.assertEqual(yc.parse_caption_languages(["en", "hi", "en"], "x"), ("en", "hi"))

    def test_empty_items_rejected(self):
        with self.assertRaises(yc.VideoCombinerError):
            yc.parse_caption_languages([" "], "x")


class ColorValidationTests(unittest.TestCase):
    def test_hex_and_name_ok(self):
        self.assertEqual(yc.validate_color("#101020", "c"), "#101020")
        self.assertEqual(yc.validate_color("black", "c"), "black")

    def test_injection_rejected(self):
        for bad in ["red:x", "#101020'", "c=evil", "../x"]:
            with self.assertRaises(yc.VideoCombinerError):
                yc.validate_color(bad, "c")

    def test_gradient_requires_two_colors(self):
        manifest = {
            "videos": [{"link": "http://x"}],
            "outputWidthPx": 1280,
            "outputHeightPx": 720,
            "lyricVideo": {"background": "gradient", "colors": ["#101020"]},
        }
        with self.assertRaises(yc.VideoCombinerError):
            load_manifest_config(manifest)


class ConfigDefaultsTests(unittest.TestCase):
    def test_caption_language_defaults_to_hi(self):
        manifest = {
            "videos": [{"link": "http://x"}],
            "outputWidthPx": 1280,
            "outputHeightPx": 720,
        }
        cfg = load_manifest_config(manifest)
        self.assertEqual(cfg.videos[0].caption_languages, ("hi",))
        self.assertEqual(cfg.lyric_audio_mode, "original")

    def test_per_video_languages_override_default(self):
        manifest = {
            "videos": [
                {"link": "http://x", "captionLanguages": ["en", "es"]},
                {"link": "http://y"},
            ],
            "outputWidthPx": 1280,
            "outputHeightPx": 720,
            "captionLanguages": ["hi"],
        }
        cfg = load_manifest_config(manifest)
        self.assertEqual(cfg.videos[0].caption_languages, ("en", "es"))
        self.assertEqual(cfg.videos[1].caption_languages, ("hi",))

    def test_instrumental_mode_parsed(self):
        manifest = {
            "videos": [{"link": "http://x"}],
            "outputWidthPx": 1280,
            "outputHeightPx": 720,
            "lyricVideo": {"audioMode": "instrumental"},
        }
        cfg = load_manifest_config(manifest)
        self.assertEqual(cfg.lyric_audio_mode, "instrumental")


class Json3ParsingTests(unittest.TestCase):
    def _write(self, data):
        path = Path(tempfile.mkdtemp()) / "cap.json3"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_native_word_offsets(self):
        data = {
            "events": [
                {
                    "tStartMs": 1000,
                    "dDurationMs": 2000,
                    "segs": [
                        {"utf8": "hello", "tOffsetMs": 0},
                        {"utf8": "world", "tOffsetMs": 1000},
                    ],
                }
            ]
        }
        track = yc.parse_json3_captions(self._write(data), "en", "manual")
        self.assertEqual(len(track.lines), 1)
        words = track.lines[0].words
        self.assertEqual([w.text for w in words], ["hello", "world"])
        self.assertAlmostEqual(words[0].start_seconds, 1.0)
        self.assertAlmostEqual(words[1].start_seconds, 2.0)
        self.assertAlmostEqual(words[1].end_seconds, 3.0)

    def test_multiword_timed_seg_is_split(self):
        # A single timed seg carrying two words must split into two karaoke words
        # whose interval spans up to the next timed anchor (3.0s).
        data = {
            "events": [
                {
                    "tStartMs": 0,
                    "dDurationMs": 4000,
                    "segs": [
                        {"utf8": "hello world", "tOffsetMs": 1000},
                        {"utf8": "end", "tOffsetMs": 3000},
                    ],
                }
            ]
        }
        track = yc.parse_json3_captions(self._write(data), "en", "manual")
        words = track.lines[0].words
        self.assertEqual([w.text for w in words], ["hello", "world", "end"])
        self.assertAlmostEqual(words[0].start_seconds, 1.0)
        self.assertAlmostEqual(words[1].start_seconds, 2.0)  # midpoint of 1.0..3.0
        self.assertAlmostEqual(words[2].start_seconds, 3.0)

    def test_missing_offsets_even_distribution(self):
        data = {
            "events": [
                {
                    "tStartMs": 0,
                    "dDurationMs": 2000,
                    "segs": [{"utf8": "one two"}],
                }
            ]
        }
        track = yc.parse_json3_captions(self._write(data), "en", "automatic")
        words = track.lines[0].words
        self.assertEqual([w.text for w in words], ["one", "two"])
        self.assertAlmostEqual(words[0].start_seconds, 0.0)
        self.assertAlmostEqual(words[0].end_seconds, 1.0)
        self.assertAlmostEqual(words[1].end_seconds, 2.0)

    def test_blank_segments_skipped(self):
        data = {"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "\n"}]}]}
        track = yc.parse_json3_captions(self._write(data), "en", "manual")
        self.assertEqual(track.lines, ())

    def test_mixed_timed_untimed_interpolated(self):
        # "a" at 0.0, "b" untimed (interpolated), "c" at 3.0; event ends 4.0
        data = {
            "events": [
                {
                    "tStartMs": 0,
                    "dDurationMs": 4000,
                    "segs": [
                        {"utf8": "a", "tOffsetMs": 0},
                        {"utf8": "b"},
                        {"utf8": "c", "tOffsetMs": 3000},
                    ],
                }
            ]
        }
        track = yc.parse_json3_captions(self._write(data), "en", "manual")
        words = track.lines[0].words
        self.assertEqual([w.text for w in words], ["a", "b", "c"])
        # b interpolated halfway between anchors 0.0 and 3.0
        self.assertAlmostEqual(words[1].start_seconds, 1.5)
        self.assertTrue(words[0].start_seconds <= words[1].start_seconds <= words[2].start_seconds)


class TimelineTests(unittest.TestCase):
    def test_offsets_without_fades(self):
        segments = [make_segment(0, 10), make_segment(1, 5), make_segment(2, 8)]
        offsets, fades, total = yc.compute_timeline(segments, 0.0)
        self.assertEqual(offsets, [0.0, 10.0, 15.0])
        self.assertEqual(fades, [0.0, 0.0])
        self.assertEqual(total, 23.0)

    def test_offsets_with_fades(self):
        segments = [make_segment(0, 10), make_segment(1, 10)]
        offsets, fades, total = yc.compute_timeline(segments, 2.0)
        self.assertEqual(fades, [2.0])
        self.assertEqual(offsets, [0.0, 8.0])
        self.assertEqual(total, 18.0)

    def test_fade_clamped_to_half_segment(self):
        segments = [make_segment(0, 2), make_segment(1, 10)]
        _, fades, _ = yc.compute_timeline(segments, 5.0)
        self.assertEqual(fades, [1.0])  # min(5, 2/2, 10/2)

    def test_offsets_with_breaks(self):
        segments = [make_segment(0, 10), make_segment(1, 5), make_segment(2, 8)]
        offsets, fades, total = yc.compute_timeline(segments, 0.0, 3.0)
        # each later song is pushed back by the 3s gap that precedes it
        self.assertEqual(offsets, [0.0, 13.0, 21.0])
        self.assertEqual(fades, [0.0, 0.0])
        self.assertEqual(total, 29.0)  # 10 + 3 + 5 + 3 + 8


class SegmentFilterTests(unittest.TestCase):
    def test_video_filter_adds_intro_and_outro_fade(self):
        cfg = make_config(output_width=640, output_height=360, fps=30)
        vf = yc.build_segment_video_filter(cfg, 10.0, 1.5, 2.0)
        self.assertIn("fade=t=in:st=0", vf)
        self.assertIn("fade=t=out:st=8.000:d=2.000", vf)

    def test_audio_filter_defaults_to_resample_only(self):
        self.assertEqual(yc.build_segment_audio_filter(10.0, 0.0, 0.0), "aresample=48000")

    def test_audio_filter_adds_fades(self):
        af = yc.build_segment_audio_filter(10.0, 1.0, 2.0)
        self.assertIn("afade=t=in:st=0", af)
        self.assertIn("afade=t=out:st=8.000:d=2.000", af)


class ManifestValidationTests(unittest.TestCase):
    def _manifest(self, **extra):
        base = {
            "videos": [{"link": "https://y/1"}, {"link": "https://y/2"}],
            "outputWidthPx": 640,
            "outputHeightPx": 360,
        }
        base.update(extra)
        return base

    def test_break_and_fade_mutually_exclusive(self):
        with self.assertRaises(yc.VideoCombinerError):
            load_manifest_config(self._manifest(breakSeconds=3, transitionFadeSeconds=1))

    def test_break_capped_at_ten(self):
        with self.assertRaises(yc.VideoCombinerError):
            load_manifest_config(self._manifest(breakSeconds=11))

    def test_break_and_fades_parsed(self):
        cfg = load_manifest_config(
            self._manifest(breakSeconds=4, fadeInSeconds=1.5, fadeOutSeconds=2.5)
        )
        self.assertEqual(cfg.break_seconds, 4.0)
        self.assertEqual(cfg.intro_fade_seconds, 1.5)
        self.assertEqual(cfg.outro_fade_seconds, 2.5)

    def test_per_video_quality_and_karaoke_parsed(self):
        manifest = self._manifest()
        manifest["videos"][0]["maxHeight"] = 1080
        manifest["videos"][0]["karaoke"] = True
        cfg = load_manifest_config(manifest)
        self.assertEqual(cfg.videos[0].max_height, 1080)
        self.assertTrue(cfg.videos[0].remove_vocals)
        self.assertIsNone(cfg.videos[1].max_height)
        self.assertFalse(cfg.videos[1].remove_vocals)


class CaptionMappingTests(unittest.TestCase):
    def _track(self, lang, words):
        wt = tuple(yc.WordTiming(t, s, e) for t, s, e in words)
        line = yc.CaptionLine(wt, wt[0].start_seconds, wt[-1].end_seconds)
        return yc.CaptionTrack(lang, "manual", (line,))

    def test_shift_and_clamp(self):
        seg0 = make_segment(
            0, 20, trim_start=10.0,
            tracks=[self._track("hi", [("a", 12, 13), ("b", 13, 14)])],
        )
        seg1 = make_segment(
            1, 10, trim_start=5.0,
            tracks=[self._track("hi", [("c", 6, 7)])],
        )
        offsets, safe_fades, _ = yc.compute_timeline([seg0, seg1], 0.0)
        lanes = yc.map_captions_to_timeline([seg0, seg1], offsets, safe_fades)
        self.assertIn("hi", lanes)
        starts = [round(line.start_seconds, 3) for line in lanes["hi"]]
        # seg0 line (words at 12,13) -> starts at out 2.0 ; seg1 line (word at 6) -> 20 + (6-5)=21
        self.assertEqual(starts, [2.0, 21.0])
        seg0_line = lanes["hi"][0]
        self.assertEqual([w.text for w in seg0_line.words], ["a", "b"])
        self.assertAlmostEqual(seg0_line.words[1].start_seconds, 3.0)

    def test_words_outside_window_dropped(self):
        seg = make_segment(
            0, 5, trim_start=10.0,
            tracks=[self._track("hi", [("early", 2, 3), ("inside", 12, 13)])],
        )
        offsets, safe_fades, _ = yc.compute_timeline([seg], 0.0)
        lanes = yc.map_captions_to_timeline([seg], offsets, safe_fades)
        texts = [w.text for line in lanes["hi"] for w in line.words]
        self.assertEqual(texts, ["inside"])

    def test_crossfade_clips_outgoing_captions(self):
        # Two 10s segments with a 2s crossfade. seg0's tail word sits inside the
        # fade window and must be dropped to avoid colliding with seg1's head.
        seg0 = make_segment(0, 10, 0.0, [self._track("hi", [("tail", 9.0, 9.5)])])
        seg1 = make_segment(1, 10, 0.0, [self._track("hi", [("head", 0.5, 1.0)])])
        offsets, safe_fades, _ = yc.compute_timeline([seg0, seg1], 2.0)
        lanes = yc.map_captions_to_timeline([seg0, seg1], offsets, safe_fades)
        texts = [w.text for line in lanes["hi"] for w in line.words]
        self.assertEqual(texts, ["head"])

    def test_crossfade_keeps_outgoing_when_next_lacks_language(self):
        # seg1 has no "hi" captions, so seg0's tail "hi" word cannot collide and
        # must be preserved rather than over-clipped by the fade window.
        seg0 = make_segment(0, 10, 0.0, [self._track("hi", [("tail", 9.0, 9.5)])])
        seg1 = make_segment(1, 10, 0.0, [self._track("en", [("head", 0.5, 1.0)])])
        offsets, safe_fades, _ = yc.compute_timeline([seg0, seg1], 2.0)
        lanes = yc.map_captions_to_timeline([seg0, seg1], offsets, safe_fades)
        hi_texts = [w.text for line in lanes["hi"] for w in line.words]
        self.assertEqual(hi_texts, ["tail"])

    def test_crossfade_keeps_outgoing_when_incoming_after_fade(self):
        # Same language both sides, but seg1's first "hi" word starts at 5.0s,
        # well past the 2s fade window, so there is no collision to clip for.
        seg0 = make_segment(0, 10, 0.0, [self._track("hi", [("tail", 9.0, 9.5)])])
        seg1 = make_segment(1, 10, 0.0, [self._track("hi", [("late", 5.0, 5.5)])])
        offsets, safe_fades, _ = yc.compute_timeline([seg0, seg1], 2.0)
        lanes = yc.map_captions_to_timeline([seg0, seg1], offsets, safe_fades)
        hi_texts = [w.text for line in lanes["hi"] for w in line.words]
        self.assertEqual(hi_texts, ["tail", "late"])

    def test_crossfade_ignores_incoming_word_before_trim(self):
        # seg1 is trimmed to start at 5.0s; its only "hi" word (2.0-3.0) is cut
        # out entirely, so it must not falsely trigger clipping of seg0's tail.
        seg0 = make_segment(0, 10, 0.0, [self._track("hi", [("tail", 9.0, 9.5)])])
        seg1 = make_segment(1, 10, 5.0, [self._track("hi", [("early", 2.0, 3.0)])])
        offsets, safe_fades, _ = yc.compute_timeline([seg0, seg1], 2.0)
        lanes = yc.map_captions_to_timeline([seg0, seg1], offsets, safe_fades)
        self.assertIn("tail", [w.text for line in lanes["hi"] for w in line.words])


class AssGenerationTests(unittest.TestCase):
    def test_karaoke_uses_kf_and_gap_waits(self):
        # words: 0-0.5, then a 0.5s gap, then 1.0-1.5
        words = (yc.WordTiming("a", 0.0, 0.5), yc.WordTiming("b", 1.0, 1.5))
        seg = yc.build_karaoke_segment(words, 0.0)
        self.assertIn("{\\kf50}a", seg)
        self.assertIn("{\\k50}", seg)  # 0.5s silence gap before "b"
        self.assertIn("{\\kf50}b", seg)
        self.assertTrue(seg.startswith("{\\r}"))

    def test_zero_length_word_gets_min_fill(self):
        words = (yc.WordTiming("x", 1.0, 1.0),)
        self.assertIn("{\\kf1}x", yc.build_karaoke_segment(words, 1.0))

    def test_escape_blocks_override_injection(self):
        self.assertEqual(yc.escape_ass_text("{\\an7}hi"), "\\{\\an7\\}hi")

    def test_generate_ass_has_styles_and_dialogue(self):
        wt = (yc.WordTiming("na", 0.0, 0.5), yc.WordTiming("mo", 0.5, 1.0))
        line = yc.CaptionLine(wt, 0.0, 1.0)
        lanes = yc.collections.OrderedDict({"hi": [line], "en": [line]})
        cfg = make_config()
        path = Path(tempfile.mkdtemp()) / "l.ass"
        yc.generate_karaoke_ass(lanes, path, cfg, 5.0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("[V4+ Styles]", text)
        self.assertIn("Style: Karaoke", text)
        self.assertEqual(text.count("Dialogue:"), 2)
        self.assertIn("\\kf", text)


class LyricPathTests(unittest.TestCase):
    def test_default_lyric_name(self):
        main_out = Path("C:/videos/song.mp4")
        result = yc.resolve_lyric_output_path(main_out, None, {})
        self.assertEqual(result.name, "song_lyrics.mp4")

    def test_cli_override_wins(self):
        result = yc.resolve_lyric_output_path(Path("a.mp4"), Path("x/custom"), {})
        self.assertEqual(result.name, "custom.mp4")


class GuiManifestTests(unittest.TestCase):
    def test_draft_manifest_round_trip(self):
        draft = yc.VideoDraft(
            name="Song A", url="https://youtu.be/x", start="0:10", end="1:30",
            max_height=720, remove_vocals=True, caption_langs="hi, en",
        )
        entry = yc.draft_to_manifest_video(draft)
        self.assertEqual(entry["link"], "https://youtu.be/x")
        self.assertEqual(entry["maxHeight"], 720)
        self.assertTrue(entry["karaoke"])
        self.assertEqual(entry["captionLanguages"], ["hi", "en"])
        back = yc.manifest_video_to_draft(entry)
        self.assertEqual(back.name, "Song A")
        self.assertEqual(back.start, "0:10")
        self.assertEqual(back.end, "1:30")
        self.assertEqual(back.max_height, 720)
        self.assertTrue(back.remove_vocals)
        self.assertEqual(back.caption_langs, "hi, en")

    def test_draft_best_quality_omits_height(self):
        entry = yc.draft_to_manifest_video(yc.VideoDraft(url="u"))
        self.assertNotIn("maxHeight", entry)
        self.assertNotIn("karaoke", entry)

    def test_manifest_video_string_languages(self):
        draft = yc.manifest_video_to_draft({"link": "u", "captionLanguages": "hi"})
        self.assertEqual(draft.caption_langs, "hi")


class GuiStatePreservationTests(unittest.TestCase):
    """Guard the Open -> edit -> Save round-trip so fields the GUI does not model
    directly (outputName, global captionLanguages, lyric colors/font) survive."""

    def _load(self, manifest):
        if yc.tk is None:
            self.skipTest("Tkinter not available")
        try:
            app = yc.VideoAuthoringApp()
        except Exception as exc:  # pragma: no cover - headless environment
            self.skipTest(f"Tk unavailable: {exc}")
        self.addCleanup(app.root.destroy)
        path = Path(tempfile.mkdtemp()) / "in.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        app._load_manifest_path(path)
        return app

    def test_unmodeled_fields_preserved(self):
        src = {
            "videos": [{"name": "A", "link": "https://youtu.be/a"}],
            "outputWidthPx": 1920, "outputHeightPx": 1080, "outputPath": "C:/out",
            "outputName": "myshow.mp4", "captionLanguages": ["hi", "en"],
            "introFadeSeconds": 1.0, "outroFadeSeconds": 2.0, "breakSeconds": 3.0,
            "lyricVideo": {"background": "gradient", "colors": ["#101020", "#401060"],
                           "fontName": "Nirmala UI", "audioMode": "original"},
        }
        app = self._load(src)
        out = app._gui_manifest()
        self.assertEqual(out["outputName"], "myshow.mp4")
        self.assertEqual(out["captionLanguages"], ["hi", "en"])
        self.assertEqual(out["lyricVideo"]["colors"], ["#101020", "#401060"])
        self.assertEqual(out["lyricVideo"]["fontName"], "Nirmala UI")
        self.assertEqual(out["lyricVideo"]["background"], "gradient")
        self.assertEqual(out["introFadeSeconds"], 1.0)
        self.assertEqual(out["breakSeconds"], 3.0)

    def test_lyric_video_on_by_default_when_absent(self):
        app = self._load({"videos": [{"link": "u"}]})
        self.assertTrue(app.lyric_var.get())

    def test_probe_result_follows_draft_across_reorder(self):
        app = self._load({"videos": [{"link": "a"}, {"link": "b"}]})
        target = app.drafts[0]
        app._probe_seq += 1
        generation = app._probe_seq
        app._probe_gen[id(target)] = generation
        app.drafts.reverse()  # target is now at index 1
        app.probe_queue.put((generation, target, yc.VideoProbe("T", 42.0, (720,))))
        app._poll_probe_queue()
        self.assertEqual(target.duration, 42.0)
        self.assertEqual(app.drafts[1].duration, 42.0)

    def test_bad_spinbox_text_raises_friendly_error(self):
        app = self._load({"videos": [{"link": "u"}]})
        app.width_var.set("abc")
        with self.assertRaises(yc.VideoCombinerError):
            app._gui_manifest()

    def test_break_clears_inherited_crossfade(self):
        app = self._load({"videos": [{"link": "a"}, {"link": "b"}], "transitionFadeSeconds": 1.0})
        app.break_var.set(3.0)
        out = app._gui_manifest()
        self.assertNotIn("transitionFadeSeconds", out)

    def test_crossfade_preserved_without_break(self):
        app = self._load({"videos": [{"link": "a"}, {"link": "b"}], "transitionFadeSeconds": 1.0})
        app.break_var.set(0.0)
        out = app._gui_manifest()
        self.assertEqual(out["transitionFadeSeconds"], 1.0)

    def test_malformed_fade_manifest_loads_leniently(self):
        app = self._load({"videos": [{"link": "u"}]})
        bad = Path(tempfile.mkdtemp()) / "bad.json"
        bad.write_text(json.dumps({"videos": [{"link": "x"}], "introFadeSeconds": "abc"}), encoding="utf-8")
        # A bad optional fade must not block loading; it defaults to 0.
        app._load_manifest_path(bad)
        self.assertEqual(len(app.drafts), 1)
        self.assertEqual(app.fade_in_var.get(), 0.0)


class StrictParserTests(unittest.TestCase):
    def test_validate_non_negative_rejects_text(self):
        with self.assertRaises(yc.VideoCombinerError):
            yc.validate_non_negative("abc", "intro fade")

    def test_validate_non_negative_rejects_bool(self):
        with self.assertRaises(yc.VideoCombinerError):
            yc.validate_non_negative(True, "intro fade")

    def test_validate_non_negative_rejects_negative(self):
        with self.assertRaises(yc.VideoCombinerError):
            yc.validate_non_negative(-1.0, "intro fade")

    def test_validate_non_negative_accepts_number(self):
        self.assertEqual(yc.validate_non_negative(2, "intro fade"), 2.0)

    def test_load_config_rejects_non_numeric_transition_fade(self):
        raw = {"videos": [{"link": "a"}, {"link": "b"}],
               "outputWidthPx": 1280, "outputHeightPx": 720, "transitionFadeSeconds": "xyz"}
        path = Path(tempfile.mkdtemp()) / "m.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(yc.VideoCombinerError):
            load_manifest_config(raw)


class CaptionBoundaryTests(unittest.TestCase):
    def test_last_line_hold_capped_at_segment_boundary(self):
        wt = (yc.WordTiming("a", 0.0, 1.0),)
        line = yc.CaptionLine(wt, 0.0, 1.0)
        lanes = yc.collections.OrderedDict({"hi": [line]})
        cfg = make_config()
        path = Path(tempfile.mkdtemp()) / "l.ass"
        # Segment ends at 1.5s; without the cap the 2s hold would reach 3.0s.
        yc.generate_karaoke_ass(lanes, path, cfg, 20.0, [1.5])
        text = path.read_text(encoding="utf-8")
        dialogue = [ln for ln in text.splitlines() if ln.startswith("Dialogue:")][0]
        end_field = dialogue.split(",")[2]
        self.assertEqual(end_field, yc.format_ass_time(1.5))


if __name__ == "__main__":
    unittest.main()
