"""2026-12-21: Kimi K3 -> K3.1 Pro and DeepSeek 4.1 Flash 1017 -> 1214.

Ark's live answers that day: the dated K3.1 Pro id is kimi-k3-1-pro-261024 and
Ark reports it back as "kimi-k3.1-pro"; Flash 261214 is reported back as
"deepseek-v4-1-flash-1214"; K3.1 Pro rejects temperature=0 with a 400.
"""
import json

import httpx
import openai
import pytest

from app.config import Settings
from app.generation_policy import (ARK_KIMI_MODELS, FLASH_MODEL, FLASH_RESPONSE_MODELS, KIMI_MODEL,
                                   is_ark_kimi, reply_effort_options)
from app.knowledge_llm_rerank import ListwiseReranker
from app.providers.deepseek import DeepSeekProvider

ARK = "https://ark.cn-beijing.volces.com/api/coding/v3"


def ark_settings(**overrides):
    values = {"deepseek_api_key": "synthetic-test-only", "deepseek_base_url": ARK,
              "deepseek_model": KIMI_MODEL, "deepseek_router_model": KIMI_MODEL,
              "provider_max_retries": 0, **overrides}
    return Settings(_env_file=None, **values)


def test_new_ids_and_what_ark_reports_back():
    assert FLASH_MODEL == "deepseek-v4-1-flash-261214"
    assert KIMI_MODEL == "kimi-k3-1-pro-261024"
    assert "deepseek-v4-1-flash-1214" in FLASH_RESPONSE_MODELS
    assert "kimi-k3.1-pro" in ARK_KIMI_MODELS


@pytest.mark.parametrize("old", ["deepseek-v4-1-flash-261017", "deepseek-v4-1-flash", "deepseek-v4.1-flash"])
def test_older_flash_names_in_env_request_1214(old):
    settings = Settings(_env_file=None, risk_gate_model=old, reply_lead_model=old,
                        knowledge_hybrid_mediator_model=old)
    assert settings.risk_gate_model == settings.reply_lead_model == FLASH_MODEL
    assert settings.knowledge_hybrid_mediator_model == FLASH_MODEL


@pytest.mark.parametrize("name", [KIMI_MODEL, "kimi-k3"])
def test_k31_pro_and_old_name_keep_the_ark_kimi_wire(name):
    settings = ark_settings().model_copy(update={"deepseek_model": name})
    assert is_ark_kimi(settings, "deepseek")
    assert reply_effort_options(settings, "deepseek", model=name) == ("low", "high", "max")


def test_listwise_rerank_accepts_the_names_ark_reports():
    kimi = ListwiseReranker(ark_settings(knowledge_rerank_model=KIMI_MODEL), provider=object())
    assert "kimi-k3.1-pro" in kimi.accepted_models and kimi.is_k3
    flash = ListwiseReranker(ark_settings(knowledge_rerank_model=FLASH_MODEL), provider=object())
    assert "deepseek-v4-1-flash-1214" in flash.accepted_models and not flash.is_k3


@pytest.mark.asyncio
@pytest.mark.parametrize("router_model,temperature", [(KIMI_MODEL, None), ("kimi-k3", None), (FLASH_MODEL, 0)])
async def test_routing_call_sends_no_temperature_to_ark_kimi(monkeypatch, router_model, temperature):
    sent = []
    original = openai.AsyncOpenAI

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 1, "model": "kimi-k3.1-pro",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: original(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    provider = DeepSeekProvider(ark_settings(deepseek_router_model=router_model))
    try:
        assert await provider.route(system="s", user="u") == "{}"
    finally:
        await provider._client.close()
    assert sent[0]["model"] == router_model
    assert sent[0].get("temperature") == temperature
    assert ("temperature" in sent[0]) is (temperature is not None)
