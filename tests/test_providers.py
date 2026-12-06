import struct
import wave
from dataclasses import dataclass
from unittest.mock import Mock

import pytest

from cortai import asr, classify, llm


@dataclass
class Response:
    status_code: int
    payload: dict
    text: str = ""

    def json(self):
        return self.payload


def test_asr_retries_without_unsupported_keyterms_and_shapes_words(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-only")
    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as writer:
        writer.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        writer.writeframes(struct.pack("<h", 100) * 16_000)
    word = {"start": 0.1, "end": 0.8, "word": "olá"}
    post = Mock(
        side_effect=[
            Response(400, {}, "unsupported keyterms"),
            Response(200, {"words": [word]}),
        ]
    )
    monkeypatch.setattr(asr.requests, "post", post)
    engine = asr.ASR({"chain": ["openrouter"], "keyterms": ["cortai"]})

    # A one-word transcript spans the word timestamps, and 16000 frames at 16 kHz last 1 s.
    assert engine.transcribe(wav) == {
        "text": "olá",
        "segments": [{"start": 0.1, "end": 0.8, "text": "olá", "words": [word]}],
        "language": None,
        "usage_seconds": 1.0,
        "usage_cost": 0,
        "backend": "openrouter",
    }
    first, second = [call.kwargs for call in post.call_args_list]
    base_fields = [
        ("model", "elevenlabs/scribe-v2"),
        ("response_format", "verbose_json"),
        ("temperature", "0"),
        ("timestamp_granularities[]", "word"),
        ("language", "pt"),
    ]
    # A keyterm error changes only the unsupported field, keeping the model and transcript options.
    assert first["data"] == base_fields + [("keyterms", "cortai")]
    assert second["data"] == base_fields
    assert first["files"]["file"][0] == "speech.wav"
    assert second["timeout"] > 0


def test_asr_text_only_creates_segments_proportional_to_text_length():
    result = asr._shape({"text": "a b c d e f g h abcde", "usage": {"cost": 0.001}}, 8)
    assert result is not None
    # First chunk has 15 characters, the last 5, so they get 6 and 2 seconds.
    assert result["segments"] == [
        {"start": 0, "end": 6, "text": "a b c d e f g h", "words": []},
        {"start": 6, "end": 8, "text": "abcde", "words": []},
    ]
    assert result["usage_cost"] == 0.001
    assert asr._shape({"text": " "}, 8) is None


def test_asr_falls_back_and_skips_failed_backend_during_cooldown(
    tmp_path, monkeypatch, clock
):
    monkeypatch.setattr(asr, "time", clock)
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-primary")
    monkeypatch.setenv("GROQ_API_KEY", "fixture-secondary")
    wav = tmp_path / "speech.wav"
    wav.write_bytes(b"synthetic request bytes")
    answered = Response(200, {"text": "demo"})
    post = Mock(
        side_effect=[Response(401, {}, "invalid key"), answered, answered, answered]
    )
    monkeypatch.setattr(asr.requests, "post", post)
    model = asr.ASR({"chain": ["unknown", "openrouter", "groq"]})

    assert model.transcribe(wav)["backend"] == "groq"
    assert model.transcribe(wav)["backend"] == "groq"
    clock.now += 120
    assert model.transcribe(wav)["backend"] == "openrouter"
    assert [call.args[0].split("/")[2] for call in post.call_args_list] == [
        "openrouter.ai",
        "api.groq.com",
        "api.groq.com",
        "openrouter.ai",
    ]


def test_llm_fallback_parses_json_and_waits_for_provider_recovery(monkeypatch, clock):
    monkeypatch.setattr(llm, "time", clock)
    monkeypatch.setenv("PRIMARY_FIXTURE", "fixture-primary")
    monkeypatch.setenv("SECONDARY_FIXTURE", "fixture-secondary")
    router = llm.LLMRouter(
        [
            llm.Provider(
                "first",
                "openai",
                "https://primary.example.invalid/v1",
                "m1",
                "PRIMARY_FIXTURE",
            ),
            llm.Provider(
                "second",
                "anthropic",
                "https://secondary.example.invalid/v1",
                "m2",
                "SECONDARY_FIXTURE",
            ),
        ],
        cooldown_s=30,
    )
    secondary = Response(
        200,
        {
            "content": [{"type": "text", "text": '```json\n{"score": 8}\n```'}],
            "usage": {"input_tokens": 12, "output_tokens": 4},
        },
    )
    primary = Response(200, {"choices": [{"message": {"content": '{"score": 9}'}}]})
    post = Mock(
        side_effect=[Response(503, {}, "unavailable"), secondary, secondary, primary]
    )
    monkeypatch.setattr(llm.requests, "post", post)

    # The healthy fallback runs twice, then the preferred provider is tried at the cooldown boundary.
    expected = {
        "score": 8,
        "_provider": "second",
        "_model": "m2",
        "_usage": {"in": 12, "out": 4, "cost": 0},
    }
    assert router.chat_json("system", "user") == expected
    assert router.chat_json("system", "user") == expected
    clock.now += 30
    assert router.chat_json("system", "user")["score"] == 9
    assert [call.args[0].rsplit("/", 1)[-1] for call in post.call_args_list] == [
        "completions",
        "messages",
        "messages",
        "completions",
    ]


def test_llm_errors_when_no_provider_returns_an_object(monkeypatch):
    monkeypatch.setenv("PROVIDER_FIXTURE", "fixture-only")
    provider = llm.Provider(
        "demo",
        "openai",
        "https://provider.example.invalid/v1",
        "demo",
        "PROVIDER_FIXTURE",
    )
    monkeypatch.setattr(
        llm.requests,
        "post",
        Mock(
            return_value=Response(
                200,
                {"choices": [{"message": {"content": "[]"}}]},
            )
        ),
    )
    # An array is valid JSON but cannot carry the named fields in a classification verdict.
    with pytest.raises(RuntimeError, match="todos os providers falharam"):
        llm.LLMRouter([provider]).chat_json("system", "user")


@pytest.mark.parametrize("event", [0.2, 0.8])
def test_classifier_only_requests_copy_for_a_jev_event(monkeypatch, event):
    monkeypatch.setattr(classify.jev, "ready", lambda: True)
    decide = Mock(
        return_value={"answers": {"viral": {"score": 3.2}, "evento": {"noul": event}}}
    )
    monkeypatch.setattr(classify.jev, "decide", decide)
    router = Mock()
    router.chat_json_with_images.return_value = {
        "keep": True,
        "score": 9,
        "layout": "pip",
        "hashtags": "#demo plain #clip",
    }
    frames = ["first", "second", "third"]
    result = classify.classify(
        router,
        None,
        {},
        4,
        10,
        frames,
        gate_cfg={
            "mode": "cascade",
            "jev": {"enabled": True},
            "copy_frames": 2,
        },
    )
    # Jev score 3.2/4 is 8/10, but the visible-event threshold is 0.5.
    if event < 0.5:
        assert (result["keep"], result["score"], result["judge"]) == (False, 8, "jev")
        assert not router.mock_calls
    else:
        assert (result["keep"], result["score"], result["gate_score"]) == (True, 9, 8)
        assert result["layout"] == "game"  # With no facecam, PIP is impossible.
        assert result["hashtags"] == ["#demo", "#clip"]
        assert router.chat_json_with_images.call_args.args[2] == ["first", "second"]
    assert "layout" not in decide.call_args.args[1]
