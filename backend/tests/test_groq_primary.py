"""Tests for PRIMARY_PROVIDER=groq using in-memory transports; no paid requests."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.dataset import BASE
from app.lesson_schemas import Lesson
from app.main import create_app
from app.services import freellm, groq
from app.services.lesson_ai import LessonAI, WorkflowError

REAL_GENERATE, REAL_EVALUATE = LessonAI.generate, LessonAI.evaluate
REAL_GROQ_REQUEST = groq.request_groq
REAL_FREELLM_REQUEST = freellm.request_freellm
REAL_HTTP_CLIENT = httpx.AsyncClient


def checks(ids):
    return {"checks": [{"check_id": key, "passed": True, "evidence": BASE["title"],
                        "reason": "Mocked Groq primary test judgment.", "required_change": "",
                        "claim_ids": [], "missing_content": False, "evidence_path": ""} for key in ids]}


def wire(monkeypatch, groq_handler, freellm_handler=None):
    monkeypatch.setattr(LessonAI, "_call_gemini", AsyncMock(side_effect=AssertionError("Gemini must not be called when primary_provider=groq")))
    monkeypatch.setattr(LessonAI, "generate", REAL_GENERATE)
    monkeypatch.setattr(LessonAI, "evaluate", REAL_EVALUATE)
    monkeypatch.setattr(groq, "request_groq", REAL_GROQ_REQUEST)
    monkeypatch.setattr(freellm, "request_freellm", REAL_FREELLM_REQUEST)

    def dispatch(request):
        if request.url.host == "api.groq.com":
            return groq_handler(request)
        if freellm_handler is not None and request.url.host == "127.0.0.1":
            return freellm_handler(request)
        raise AssertionError(f"Unexpected HTTP request in test: {request.url}")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: REAL_HTTP_CLIENT(**kwargs, transport=httpx.MockTransport(dispatch)))


def test_primary_provider_config_defaults_and_normalizes(tmp_path):
    assert Settings(_env_file=None, database_path=tmp_path / "a.sqlite3").primary_provider == "gemini"
    env = tmp_path / ".env"
    env.write_text("PRIMARY_PROVIDER=  GROQ  \n", encoding="utf-8")
    assert Settings(_env_file=env, database_path=tmp_path / "b.sqlite3").primary_provider == "groq"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, primary_provider="unknown", database_path=tmp_path / "c.sqlite3")


def test_groq_primary_calls_groq_directly_without_gemini_and_records_provider(settings, monkeypatch):
    settings.primary_provider = "groq"
    settings.gemini_api_key = None
    settings.groq_api_key = "fake-groq-secret"
    settings.groq_model = "qwen/qwen3.8-27b"
    settings.groq_evaluator_model = "qwen/qwen3.8-27b"
    settings.groq_min_interval_seconds = 0
    settings.technical_retries = 0

    def handle_groq(request):
        body = json.loads(request.content)
        assert body["model"] == "qwen/qwen3.8-27b"
        payload = json.loads(body["messages"][1]["content"].split("\n", 1)[1])
        result = checks(payload["expected_check_ids"]) if "expected_check_ids" in payload else BASE
        return httpx.Response(200, json={
            "model": "qwen/qwen3.8-27b",
            "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 150, "total_tokens": 350},
        })

    wire(monkeypatch, handle_groq)
    with TestClient(create_app(settings=settings)) as client:
        ws = client.get("/api/workspace").json()
        assert ws["provider"] == "groq"
        assert ws["configured"] is True
        assert ws["fallback"] is None
        assert ws["generator_model"] == "qwen/qwen3.8-27b"
        assert ws["evaluator_model"] == "qwen/qwen3.8-27b"

        run_id = client.post("/api/runs", json={"reference_pack_id": "rag-primary-v1"}).json()["id"]
        for _ in range(100):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] != "RUNNING":
                break
        assert run["status"] == "APPROVED"
        assert run["provider"] == "groq"
        assert run["generator_model"] == "qwen/qwen3.8-27b"
        assert run["attempts"][0]["generation_usage"]["provider"] == "groq"
        assert run["attempts"][0]["generation_usage"]["fallback"] is False
        assert run["providers_used"] == [{"provider": "groq", "model": "qwen/qwen3.8-27b"}]
        audit = client.get(f"/api/runs/{run_id}/export?format=json").json()
        assert "configured Groq primary" in audit["provider_note"]
        assert "fake-groq-secret" not in json.dumps(audit)


def test_groq_primary_requires_groq_key_and_rejects_runs_when_missing(settings):
    settings.primary_provider = "groq"
    settings.gemini_api_key = "fake-gemini-key"
    settings.groq_api_key = None
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/api/workspace").json()["configured"] is False
        response = client.post("/api/runs", json={"reference_pack_id": "rag-primary-v1"})
        assert response.status_code == 503
        assert response.json()["error_code"] == "NOT_CONFIGURED"
        assert "GROQ_API_KEY" in response.json()["message"]
    with pytest.raises(WorkflowError) as exc:
        asyncio.run(LessonAI(settings).call("qwen/qwen3.8-27b", "Test", {}, Lesson))
    assert exc.value.code == "NOT_CONFIGURED"


def test_groq_primary_falls_back_to_freellm_on_quota_and_stops_on_auth(settings, monkeypatch):
    settings.primary_provider = "groq"
    settings.groq_api_key = "fake-groq-secret"
    settings.freellm_api_key = "fake-freellm-secret"
    settings.groq_min_interval_seconds = 0
    settings.technical_retries = 0
    events = []

    wire(
        monkeypatch,
        lambda request: httpx.Response(429, json={"error": {"message": "rate limit"}}),
        lambda request: httpx.Response(200, json={
            "model": "reported/router-model",
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(BASE)}}],
            "usage": {"total_tokens": 100},
        }),
    )
    ai = LessonAI(settings)
    value, usage = asyncio.run(ai.call(ai.generator_model, "Return JSON", {}, Lesson, on_provider_event=events.append))
    assert value["title"] == BASE["title"]
    assert usage["provider"] == "freellm"
    assert usage["primary_provider"] == "groq"
    assert usage["fallback"] is True
    assert any(e["type"] == "PROVIDER_FALLBACK" and e["from_provider"] == "groq" and e["provider"] == "freellm" for e in events)

    wire(
        monkeypatch,
        lambda request: httpx.Response(401, json={"error": {"message": "bad key"}}),
        lambda request: pytest.fail("FreeLLM must not be called on Groq 401 auth errors"),
    )
    with pytest.raises(WorkflowError) as exc:
        asyncio.run(LessonAI(settings).call(ai.generator_model, "Return JSON", {}, Lesson))
    assert exc.value.code == "INVALID_CREDENTIALS"
