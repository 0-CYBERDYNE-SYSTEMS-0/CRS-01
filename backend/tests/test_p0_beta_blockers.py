"""Regression tests for the P0 beta-readiness fixes:
1. SearXNG omits categories="general" when explicit engines are configured.
2. LLM extractor captures HTTP error details (e.g. OpenRouter 403 spend cap)
   without silently swallowing them or leaking API keys.
3. Provider config prefers OPENROUTER_API_KEY when targeting openrouter.ai.
4. GET /api/v1/graph/stats exposes runtime provider & LLM diagnostics.
"""
from __future__ import annotations

import httpx
import pytest

from src.ingestion.research import llm_extractor as llm_mod
from src.ingestion.research import providers as prov_mod
from src.ingestion.research.providers import SearXNGProvider


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.reason_phrase = "Forbidden" if status_code == 403 else "OK"

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def test_searxng_omits_categories_when_engines_set(monkeypatch):
    captured = []

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            captured.append((url, dict(params or {})))
            return _FakeResp(200, {"results": []})

    monkeypatch.setattr(prov_mod.httpx, "Client", _FakeClient)

    p_targeted = SearXNGProvider("http://searx.local", engines="google cse,wikipedia")
    p_targeted._fetch("Wedding Cake cannabis", limit=8)
    assert captured[-1][1]["engines"] == "google cse,wikipedia"
    assert "categories" not in captured[-1][1]

    p_general = SearXNGProvider("http://searx.local", engines="")
    p_general._fetch("Wedding Cake cannabis", limit=8)
    assert captured[-1][1]["categories"] == "general"
    assert "engines" not in captured[-1][1]


def test_llm_extractor_surfaces_http_403_and_recovers_on_200(monkeypatch):
    llm_mod._reset_llm_status_for_tests()
    monkeypatch.setenv("CRS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-secret-must-not-leak")
    monkeypatch.setenv("CRS_LLM_MODEL", "anthropic/claude-haiku-5.5")

    responses = [
        _FakeResp(
            403,
            {
                "error": {
                    "message": "Key limit exceeded (total limit). $37.02 of $37.00 used.",
                    "code": 403,
                }
            },
        ),
        _FakeResp(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"lineage": [], "metadata": {}}',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        ),
    ]

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            return responses.pop(0)

    monkeypatch.setattr(llm_mod.httpx, "Client", _FakeClient)

    sample = [{"title": "GMO", "url": "https://leafly.com/strains/gmo", "snippet": "GMO is Chem D x GSC"}]

    # First call: HTTP 403 recorded honestly in llm_status(), never leaking secret
    out1 = llm_mod.extract_with_llm("GMO", sample)
    assert out1 is None
    st1 = llm_mod.llm_status()
    assert st1["configured"] is True
    assert st1["status"] == "error"
    assert st1["host"] == "openrouter.ai"
    assert "403" in (st1["last_error"] or "")
    assert "Key limit exceeded" in (st1["last_error"] or "")
    assert "sk-or-v1" not in str(st1)

    # Second call: HTTP 200 clears error state back to ok
    out2 = llm_mod.extract_with_llm("GMO", sample)
    assert out2 is not None
    st2 = llm_mod.llm_status()
    assert st2["status"] == "ok"
    assert st2["last_error"] is None
    assert st2["last_ok_at"] is not None
    llm_mod._reset_llm_status_for_tests()


def test_openrouter_base_url_prefers_openrouter_key(monkeypatch):
    monkeypatch.delenv("CRS_LLM_API_KEY", raising=False)
    monkeypatch.setenv("CRS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-wrong")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-right")
    base_url, api_key, _ = llm_mod._provider_config()
    assert base_url == "https://openrouter.ai/api/v1"
    assert api_key == "sk-or-right"


def test_tailscale_cgnat_local_llm_works_without_leaking_cloud_keys(monkeypatch):
    monkeypatch.delenv("CRS_LLM_API_KEY", raising=False)
    monkeypatch.setenv("CRS_LLM_BASE_URL", "http://100.72.41.118:8012/v1")
    monkeypatch.setenv("CRS_LLM_MODEL", "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-cloud-must-not-forward")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-must-not-forward")

    assert llm_mod._is_local_url("http://100.72.41.118:8012/v1") is True
    assert llm_mod.llm_configured() is True
    base_url, api_key, model = llm_mod._provider_config()
    assert base_url == "http://100.72.41.118:8012/v1"
    assert api_key == ""
    assert model == "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"


def test_stats_endpoint_exposes_runtime_diagnostics(client):
    body = client.get("/api/v1/graph/stats").json()
    rt = body["runtime"]
    assert isinstance(rt["providers"], list)
    assert "wikipedia" in rt["providers"]
    assert "searxng_configured" in rt
    assert "searxng_engines" in rt
    assert "llm" in rt
    assert set(rt["llm"]) >= {"configured", "model", "host", "status", "last_error"}


def test_extractor_blocks_descendant_inversion_and_keeps_true_parents():
    from src.ingestion.research.extractor import extract_lineage

    # Reproduces the Chemdog 91 inversion: Chemdog 91 is the ANCESTOR of
    # OG Kush and Sour Diesel — must NOT extract OG Kush × Sour Diesel as parents.
    inverted_result = {
        "title": "Chemdog 91 Strain History",
        "url": "https://example.com/chemdog-91",
        "snippet": (
            "Chemdog 91 is the legendary parent of OG Kush and Sour Diesel. "
            "It was used to breed Sour Diesel × Super Skunk and gave rise to "
            "OG Kush × Bubba Kush hybrids worldwide."
        ),
        "source": "searxng",
    }
    assert extract_lineage("Chemdog 91", inverted_result) == []

    # A clause mentioning a breeder ("bred by Brothers Grimm") alongside an
    # explicit parent cross ("crossing Princess with P.94") MUST still extract!
    valid_with_breeder = {
        "title": "Cinderella 99 Lineage",
        "url": "https://example.com/c99",
        "snippet": (
            "Cinderella 99 was bred by Brothers Grimm by crossing Princess with P.94."
        ),
        "source": "searxng",
    }
    claims = extract_lineage("Cinderella 99", valid_with_breeder)
    assert len(claims) == 1
    assert {claims[0].parent_a, claims[0].parent_b} == {"Princess", "P.94"}

    # Clause-level scoping: a descendant sentence followed by a real parent
    # sentence keeps ONLY the real parents.
    mixed = {
        "title": "GMO Genetics",
        "url": "https://example.com/gmo",
        "snippet": (
            "GMO gave rise to Donny Burger × Han Solo Burger crosses. "
            "GMO itself is a cross of Chem D and Girl Scout Cookies."
        ),
        "source": "searxng",
    }
    claims2 = extract_lineage("GMO", mixed)
    assert len(claims2) == 1
    assert {claims2[0].parent_a, claims2[0].parent_b} == {"Chem D", "Girl Scout Cookies"}
