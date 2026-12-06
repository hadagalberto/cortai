import struct
import wave
from dataclasses import dataclass
from unittest.mock import Mock

import pytest

from cortai import asr, classify, jev, llm, publish_youtube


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


def test_provider_http_errors_keep_echoed_credentials_out_of_logs(monkeypatch, tmp_path, capsys):
    secret = "sk-" + "0" * 24
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    post = Mock(return_value=Response(401, {}, "rejected credential " + secret))
    monkeypatch.setattr(asr.requests, "post", post)
    wav = tmp_path / "speech.wav"
    wav.write_bytes(b"synthetic")
    assert asr.ASR({"chain": ["openrouter"]}).transcribe(wav) is None
    client = llm.LLMRouter([
        llm.Provider("demo", "openai", "https://fixture.invalid/v1", "demo", "OPENROUTER_API_KEY"),
    ])
    with pytest.raises(RuntimeError) as error:
        client.chat_json("system", "user")
    assert jev.decide([], {}) is None
    assert secret not in str(error.value) + capsys.readouterr().err
    # A status redirect must leave these credentialed requests at their configured URLs.
    assert all(call.kwargs["allow_redirects"] is False for call in post.call_args_list)


def test_asr_falls_back_when_provider_reports_nonfinite_timestamps(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-primary")
    monkeypatch.setenv("GROQ_API_KEY", "fixture-secondary")
    wav = tmp_path / "speech.wav"
    wav.write_bytes(b"synthetic")
    responses = Mock(side_effect=[
        Response(200, {"words": [{"start": 0.0, "end": float("inf"), "word": "bad"}]}),
        Response(200, {"text": "valid"}),
    ])
    monkeypatch.setattr(asr.requests, "post", responses)
    result = asr.ASR({"chain": ["openrouter", "groq"]}).transcribe(wav)
    assert (result["backend"], result["text"]) == ("groq", "valid")


def test_jev_malformed_success_response_falls_back_to_llm(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-only")
    response = Mock(status_code=200)
    response.json.side_effect = ValueError("response was not JSON")
    monkeypatch.setattr(jev.requests, "post", Mock(return_value=response))
    router = Mock()
    router.chat_json.return_value = {"score": 8, "keep": True, "title": "Fallback"}
    result = classify.classify(
        router, None, {}, 5, 12,
        gate_cfg={"mode": "cascade", "jev": {"enabled": True}},
    )
    assert (result["score"], result["keep"], result["title"]) == (8, True, "Fallback")


def test_classifier_rejects_non_boolean_keep_and_nonfinite_score():
    router = Mock()
    router.chat_json.return_value = {
        "keep": "false", "score": 9, "title": {"wrong": 1}, "hashtags": ["#valid", 12],
    }
    result = classify.classify(router, None, {}, 5, 12)
    # JSON strings are distinct from booleans. Only a literal true approves a clip.
    assert (result["keep"], result["score"], result["title"], result["hashtags"]) == (
        False, 9, "", ["#valid"],
    )
    router.chat_json.return_value = {"keep": True, "score": "inf"}
    assert classify.classify(router, None, {}, 5, 12)["keep"] is False


@pytest.mark.parametrize("reply", [{"id": "fixture-123"}, {"id": ""}])
def test_youtube_upload_closes_media_and_requires_video_id(tmp_path, monkeypatch, reply):
    from contextlib import nullcontext

    from googleapiclient import discovery

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"synthetic clip")
    monkeypatch.setattr(publish_youtube, "_credentials", Mock())
    youtube = Mock()
    insert = youtube.videos.return_value.insert
    insert.return_value.next_chunk.return_value = (None, reply)
    stub_build = Mock(return_value=nullcontext(youtube))
    monkeypatch.setattr(discovery, "build", stub_build)
    if reply["id"]:
        result = publish_youtube.upload(video, "Fixture")
        assert result["url"] == "https://youtu.be/fixture-123"
    else:
        with pytest.raises(publish_youtube.YouTubeError, match="id de video"):
            publish_youtube.upload(video, "Fixture")
    media = insert.call_args.kwargs["media_body"]
    assert media.stream().closed
    assert media.chunksize() == 8 * 1024 * 1024


def test_youtube_stops_incomplete_upload_at_deadline(monkeypatch):
    # The first chunk starts before the deadline. A second one would start after it.
    clock = Mock(side_effect=[1.0, 2.0, 901.0])
    monkeypatch.setattr(publish_youtube, "time", Mock(monotonic=clock))
    request = Mock()
    request.next_chunk.return_value = (None, None)
    with pytest.raises(publish_youtube.YouTubeError, match="tempo limite"):
        publish_youtube._upload_chunks(request, None)
    request.next_chunk.assert_called_once_with()


def test_youtube_status_handling_invalid_oauth_file_shapes(tmp_path, monkeypatch):
    client = tmp_path / "client.json"
    token = tmp_path / "token.json"
    monkeypatch.setattr(publish_youtube, "CLIENT_SECRET_CANDIDATES", [client])
    monkeypatch.setattr(publish_youtube, "TOKEN_PATH", token)
    client.write_text('["installed"]', encoding="utf-8")
    token.write_text("null", encoding="utf-8")
    response = publish_youtube.status()
    assert response["can_authorize"] is False and response["ready"] is False


def test_llm_rejects_nonfinite_usage_cost(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-primary")
    post = Mock(return_value=Response(200, {
        "choices": [{"message": {"content": '{"score":8}'}}],
        "usage": {"cost": "Infinity"},
    }))
    monkeypatch.setattr(llm.requests, "post", post)
    provider = llm.Provider("demo", "openai", "https://fixture.invalid/v1", "m", "OPENROUTER_API_KEY")
    # Infinity cannot be represented in the JSON cost total returned by the dashboard.
    with pytest.raises(RuntimeError, match="todos os providers falharam"):
        llm.LLMRouter([provider]).chat_json("system", "user")
