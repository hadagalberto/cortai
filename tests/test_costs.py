"""Custos por chamada (cortai/costs.py): valores que aparecem no painel."""

import pytest

from cortai import costs

PRICING = {
    "asr": {"groq": 0.0004, "openai": 0.006, "local": 0},
    "llm": {
        "anthropic/claude-sonnet-4.5": {"in": 3, "out": 15},
        "default": {"in": 0.5, "out": 2},
    },
    "brl_per_usd": 5.0,
}


def test_asr_cost_uses_per_minute_price_of_backend():
    assert costs.asr_cost(PRICING, "openai", 90) == pytest.approx(0.009)
    assert costs.asr_cost(PRICING, "groq", 60) == pytest.approx(0.0004)


def test_asr_cost_prefers_cost_reported_by_provider():
    assert costs.asr_cost(PRICING, "openai", 600, api_cost=0.0012345678) == 0.001235


@pytest.mark.parametrize("backend, seconds", [
    (None, 60), ("", 60), ("openai", 0), ("openai", -5), ("local", 600), ("unknown", 600),
])
def test_asr_cost_is_zero_without_billable_audio(backend, seconds):
    assert costs.asr_cost(PRICING, backend, seconds) == 0.0


def test_asr_cost_tolerates_missing_pricing_section():
    assert costs.asr_cost({}, "openai", 60) == 0.0


def test_llm_cost_prefers_cost_reported_by_provider():
    usage = {"in": 1_000_000, "out": 1_000_000, "cost": 0.0421}
    assert costs.llm_cost(PRICING, "anthropic/claude-sonnet-4.5", usage) == 0.0421


def test_llm_cost_byok_ignores_reported_cost_and_uses_price_table():
    usage = {"in": 2000, "out": 500, "cost": 0.0001, "byok": True}
    # 2000 * 3/1e6 + 500 * 15/1e6
    assert costs.llm_cost(PRICING, "anthropic/claude-sonnet-4.5", usage) == pytest.approx(0.0135)


def test_llm_cost_unknown_model_falls_back_to_default_price():
    usage = {"in": 1_000_000, "out": 100_000}
    assert costs.llm_cost(PRICING, "some/new-model", usage) == pytest.approx(0.7)
    # sem tabela nenhuma vale o preco embutido (0.5 / 2.0 por milhao)
    assert costs.llm_cost({}, "some/new-model", usage) == pytest.approx(0.7)


@pytest.mark.parametrize("model, usage", [
    ("anthropic/claude-sonnet-4.5", None),
    ("anthropic/claude-sonnet-4.5", {}),
    (None, {"in": 1000, "out": 1000}),
])
def test_llm_cost_is_zero_without_usage_or_model(model, usage):
    assert costs.llm_cost(PRICING, model, usage) == 0.0


def test_brl_converts_with_configured_rate_and_default():
    assert costs.brl(PRICING, 1.234) == 6.17
    assert costs.brl({}, 1.0) == 5.4
