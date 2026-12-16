import json
import struct
import wave
from math import log10

import numpy as np
import pytest

from cortai.classify import choose_bounds
from cortai.templates import resolve
from pipeline import audio, moments, render
from pipeline.config import Config


def test_config_merges_bom_json_and_typed_environment(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    raw = json.dumps({"live": {"cycle_s": 9}, "moments": {"weights": {"chat": 2}}})
    path.write_text(raw, encoding="utf-8-sig")
    monkeypatch.setenv("CORTAI_LIVE__CYCLE_S", "12")
    monkeypatch.setenv("CORTAI_LIVE__CHAT_ENABLED", "off")
    monkeypatch.setenv("CORTAI_MOMENTS__WEIGHTS__FLUX", "2.5")
    monkeypatch.setenv("CORTAI_ASR__KEYTERMS", "um, dois, , três")

    config = Config.load(path)

    # Environment wins at each leaf, preserving siblings from the file and defaults.
    assert config["live"]["cycle_s"] == 12
    assert config["live"]["chat_enabled"] is False
    assert config["moments"]["weights"] == {"loudness": 1.0, "chat": 2, "flux": 2.5}
    assert config["asr"]["keyterms"] == ["um", "dois", "três"]
    assert path.read_text(encoding="utf-8-sig") == raw


def test_invalid_json_in_config_fails_without_rewriting(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"live":', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        Config.load(path)
    assert path.read_text(encoding="utf-8") == '{"live":'


def test_template_inherits_branding_fields_and_returns_independent_data(cfg):
    cfg["branding"]["layout"] = {"hook": {"x": 10, "y": 20}}
    cfg["templates"]["demo"] = {
        "render": {"mode": "crop"},
        "branding": {"layout": {"hook": {"x": 30}}},
    }
    video, brand = resolve(cfg, "demo")
    assert (video["mode"], video["width"]) == ("crop", 1080)
    assert brand["layout"]["hook"] == {"x": 30, "y": 20}
    brand["layout"]["hook"]["y"] = 90
    assert resolve(cfg, "missing")[1]["layout"]["hook"] == {"x": 10, "y": 20}


def test_wave_slice_writes_pcm16_at_exact_sample_offsets(tmp_path):
    path = tmp_path / "slice.wav"
    samples = np.array([0, -32768, 32767, 123], dtype=np.int16)
    audio.write_wav_slice(samples, path, 1 / 16_000, 3 / 16_000)
    with wave.open(str(path)) as reader:
        # PCM16 stores signed samples little-endian, and slice end is exclusive.
        assert (
            reader.getnchannels(),
            reader.getsampwidth(),
            reader.getframerate(),
        ) == (1, 2, 16_000)
        assert reader.readframes(4) == struct.pack("<hh", -32768, 32767)


@pytest.mark.parametrize(
    ("channels", "width", "message"), [(2, 2, "mono"), (1, 1, "16-bit")]
)
def test_wave_reader_rejects_unsupported_pcm(tmp_path, channels, width, message):
    path = tmp_path / "invalid.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setparams((channels, width, 16_000, 1, "NONE", "not compressed"))
        writer.writeframes(b"\0" * channels * width)
    with pytest.raises(ValueError, match=message):
        audio.read_wav(path)


def test_audio_analyzes_constant_signal_and_rejects_empty_audio():
    samples = np.full(32_000, 8192, dtype=np.int16)
    profile = audio.analyze(samples)
    # All samples have amplitude 8192/32768 = 1/4 full scale, and no sign changes.
    assert profile["seconds"] == 2
    np.testing.assert_allclose(profile["loud_db"], [20 * log10(0.25)] * 2)
    np.testing.assert_array_equal(profile["flux"], [0, 0])
    np.testing.assert_array_equal(profile["zcr"], [0, 0])
    with pytest.raises(ValueError, match="audio vazio"):
        audio.analyze(np.array([], dtype=np.int16))


def test_score_series_fuses_chat_burst_with_quiet_audio():
    quiet = {"seconds": 5, "loud_db": np.zeros(5), "flux": np.zeros(5)}
    chat = {"rate": [0, 0, 10, 0, 0], "hype": [0, 0, 0, 0, 0]}
    result = moments.score_series(quiet, chat, {"chat": 3})
    # Rate median is zero, population stddev is 4, and the 2.5 z spike is split
    # into thirds, halved, weighted by 3, then averaged over three bins again.
    expected = np.array([1, 2, 3, 2, 1]) * (5 / 12)
    np.testing.assert_allclose(result["score"], expected)
    np.testing.assert_array_equal(
        moments.score_series(quiet, None, {})["score"], np.zeros(5)
    )


def test_pick_peaks_suppresses_close_spikes_and_clamps_to_window():
    score = np.array([5, 0, 4, 0, 1, 0, 6])
    signal = {
        "score": score,
        "loudness": score,
        "flux": np.zeros(7),
        "chat": np.ones(7),
    }
    options = {
        "min_sep_s": 3,
        "peak_z": 2,
        "pre_roll_s": 2,
        "post_roll_s": 3,
        "top_n": 2,
    }
    peaks = moments.pick_peaks(signal, options)
    # The peak at 2 is within 3 seconds of the higher peak at 0. The two edges
    # keep only the portion of their pre/post-roll within the seven-second window.
    assert [
        (p["peak_s"], p["start_s"], p["end_s"], p["energy_score"]) for p in peaks
    ] == [
        (0, 0, 3, 5),
        (6, 4, 7, 6),
    ]
    assert peaks[1]["signals"] == {"loudness": 6, "flux": 0, "chat": 1}
    assert moments.pick_peaks(signal, {**options, "peak_z": 7}) == []


@pytest.mark.parametrize(
    ("verdict", "transcript", "expected"),
    [
        ({"start_s": 4, "end_s": 8}, {"segments": [{"start": 3, "end": 9}]}, (3, 9)),
        ({"start_s": 11, "end_s": 12}, None, (8, 12)),
        ({"start_s": -20, "end_s": 30}, None, (0, 8)),
        ({}, None, (3, 9)),
    ],
)
def test_choose_bounds_snaps_extends_caps_or_falls_back(verdict, transcript, expected):
    # Snap 4..8 outward to speech, extend 11..12 backwards to the four-second
    # minimum, cap the full window at eight seconds, or use ±3 around the peak.
    bounds = choose_bounds(verdict, transcript, 6, 12, 4, 8, 3, 3)
    assert (bounds["start"], bounds["end"]) == expected


def dialogue(ass):
    return [
        line.split(",", 9) for line in ass.splitlines() if line.startswith("Dialogue: ")
    ]


def test_ass_phrase_subtitles_only_cover_the_clip():
    segments = {
        "segments": [
            {"start": -2, "end": -1, "text": "antes"},
            {"start": 0.5, "end": 1, "text": "dentro"},
            {"start": 1.9, "end": 3, "text": "final"},
            {"start": 2.5, "end": 3, "text": "depois"},
        ]
    }
    ass = render.build_ass(segments, "", 2, {"width": 1080, "height": 1920})
    # Only intervals intersecting [0, 2) belong in the ASS, including the short tail.
    assert [(row[1], row[2], row[3], row[-1]) for row in dialogue(ass)] == [
        ("0:00:00.50", "0:00:01.00", "Sub", "dentro"),
        ("0:00:01.90", "0:00:02.00", "Sub", "final"),
    ]


def test_ass_karaoke_changes_the_highlight_at_each_word_boundary():
    transcript = {
        "segments": [
            {
                "start": 0.2,
                "end": 1,
                "text": "um dois",
                "words": [
                    {"start": 0.2, "end": 0.5, "word": "um"},
                    {"start": 0.5, "end": 1, "word": "dois"},
                ],
            }
        ]
    }
    rows = dialogue(
        render.build_ass(transcript, "", 0.8, {"width": 1080, "height": 1920})
    )
    # Both words remain on screen. The highlight changes at 0.50 and the clip ends at 0.80.
    assert [(row[1], row[2], row[3]) for row in rows] == [
        ("0:00:00.20", "0:00:00.50", "Karaoke"),
        ("0:00:00.50", "0:00:00.80", "Karaoke"),
    ]
    assert r"&}um{\c" in rows[0][-1]
    assert r"&}dois{\c" in rows[1][-1]


def test_ass_uses_valid_second_at_rounding_boundary():
    # 59.999 seconds rounds to 6000 centiseconds, i.e. minute 01, second 00.
    assert render._ass_time(59.999) == "0:01:00.00"
    assert render._ass_time(3599.999) == "1:00:00.00"


def test_ass_omits_words_ending_before_clip_and_escapes_style_fields():
    style_field = "Synthetic, Font\r\nMarker"
    words = [
        {"word": "before", "start": -1, "end": 0},
        {"word": "inside", "start": 0, "end": 1},
    ]
    cfg = {"width": 1080, "height": 1920, "font": style_field, "karaoke_accent": "invalid}"}
    ass = render.build_ass({"segments": [{"words": words}]}, "", 2, cfg)
    # ASS styles are comma-separated rows. Pre-clip words end at the exclusive clip start.
    assert "\nMarker" not in ass
    assert "before" not in ass and "invalid}" not in ass
    (row,) = dialogue(ass)
    assert row[1:4] == ["0:00:00.00", "0:00:01.00", "Karaoke"]
    assert r"\c&H0000FFFF&}inside" in row[-1]


@pytest.mark.parametrize("bad_start", [float("nan"), float("inf"), "broken"])
def test_choose_bounds_uses_fallback_and_keeps_speech_snap_inside_media(bad_start):
    bounds = choose_bounds(
        {"start_s": bad_start, "end_s": 9},
        {"segments": [{"start": -1, "end": 20}]},
        4, 12, 4, 12, 4, 8,
    )
    # Peak ± context yields the full available span. ASR times cannot expand it.
    assert bounds == {"start": 0, "end": 12}


def test_crop_scales_narrow_sources_to_cover_output_frame():
    # Scaling 540×1920 to height 1920 leaves width 540, below the requested 1080.
    # FFmpeg's increase option scales to cover both target dimensions before crop.
    # https://ffmpeg.org/ffmpeg-filters.html#scale
    graph = render._game_chain({"width": 1080, "height": 1920, "mode": "crop"})
    assert "scale=1080:1920:force_original_aspect_ratio=increase:force_divisible_by=2" in graph
    assert "crop=1080:1920:(iw-1080)*0.5:(ih-1920)/2" in graph


def test_ass_filter_path_escapes_apostrophes_at_both_ffmpeg_levels(tmp_path):
    path = tmp_path / "Owner's media" / "clip.ass"
    prefix = tmp_path.resolve().as_posix().replace(":", r"\:")
    # The option value escapes quote/colon, then the graph quotes that value.
    # https://ffmpeg.org/ffmpeg-filters.html#Notes-on-filtergraph-escaping
    assert render._escape_filter_path(path) == "'" + prefix + r"/Owner\'\''s media/clip.ass" + "'"
