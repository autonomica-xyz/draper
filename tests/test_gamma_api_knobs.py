"""Unit tests for GammaAPIClient knob exposure (no live API)."""

from __future__ import annotations

import asyncio
from typing import Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from integrations.gamma_api import GammaAPIClient


class _FakeResponse:
    def __init__(self, data: Dict, status_code: int = 200):
        self._data = data
        self.status_code = status_code
        self.text = str(data)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Dict:
        return self._data


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def captured_payloads() -> List[Dict]:
    return []


@pytest.fixture
def client_with_capture(captured_payloads: List[Dict]):
    """Gamma client whose httpx POST captures JSON and returns a completed gen."""

    async def fake_post(url, headers=None, json=None, **kwargs):
        captured_payloads.append(json or {})
        return _FakeResponse({"generationId": "gen_test_1"})

    async def fake_get(url, headers=None, **kwargs):
        return _FakeResponse(
            {
                "status": "completed",
                "gammaUrl": "https://gamma.app/docs/test",
                "exportUrl": "https://example.com/export.png",
                "credits": {"deducted": 3, "remaining": 9999},
            }
        )

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)
    mock_client.get = AsyncMock(side_effect=fake_get)

    with patch("integrations.gamma_api.httpx.AsyncClient", return_value=mock_client):
        with patch("integrations.gamma_api.asyncio.sleep", new_callable=AsyncMock):
            yield GammaAPIClient(api_key="test-key"), captured_payloads


def test_defaults_include_flux_quick_model(client_with_capture):
    client, payloads = client_with_capture
    result = _run(client.generate_carousel(content="Hello", title="T", num_cards=1))
    assert result["success"] is True
    assert len(payloads) == 1
    p = payloads[0]
    assert p["textMode"] == "preserve"
    assert p["textOptions"]["amount"] == "medium"
    assert "audience" not in p["textOptions"]
    assert p["imageOptions"]["source"] == "aiGenerated"
    assert p["imageOptions"]["model"] == "flux-1-quick"
    assert p["cardSplit"] == "auto"
    assert "headerFooter" not in p["cardOptions"]
    assert p["title"] == "T"


def test_branding_env_adds_footer(client_with_capture, monkeypatch):
    client, payloads = client_with_capture
    monkeypatch.setenv("GAMMA_BRANDING", "acme.example")
    result = _run(client.generate_carousel(content="Hello", title="T", num_cards=1))
    assert result["success"] is True
    footer = payloads[0]["cardOptions"]["headerFooter"]
    assert footer["bottomLeft"]["value"] == "acme.example"


def test_kwargs_override_and_no_model_when_no_images(client_with_capture):
    client, payloads = client_with_capture
    result = _run(
        client.generate_carousel(
            content="Body",
            title="Gen",
            num_cards=2,
            platform="twitter",
            text_mode="generate",
            audience="engineering leads evaluating CI tools",
            amount="brief",
            image_source="noImages",
            image_model="should-be-ignored",
            theme_id="consultant",
            branding="acme.example",
            card_split="inputTextBreaks",
            additional_instructions="Punch it.",
        )
    )
    assert result["success"] is True
    p = payloads[0]
    assert p["textMode"] == "generate"
    assert p["textOptions"]["amount"] == "brief"
    assert p["textOptions"]["audience"] == "engineering leads evaluating CI tools"
    assert p["imageOptions"]["source"] == "noImages"
    assert "model" not in p["imageOptions"]
    assert "style" not in p["imageOptions"]
    assert p["themeId"] == "consultant"
    assert p["cardSplit"] == "inputTextBreaks"
    assert p["cardOptions"]["dimensions"] == "1x1"
    assert p["additionalInstructions"] == "Punch it."
    assert p["exportAs"] == "png"


def test_visual_prop_twitter_png_1x1(client_with_capture):
    client, payloads = client_with_capture
    result = _run(
        client.generate_visual_prop(
            content="Flaky tests hide real failures",
            title="Punch",
            platform="twitter",
            text_mode="generate",
            audience="founders",
            amount="brief",
            image_source="themeAccent",
            theme_id="aurum",
        )
    )
    assert result["success"] is True
    p = payloads[0]
    assert p["exportAs"] == "png"
    assert p["numCards"] == 1
    assert p["cardOptions"]["dimensions"] == "1x1"
    assert p["textMode"] == "generate"
    assert p["imageOptions"]["source"] == "themeAccent"
    assert "model" not in p["imageOptions"]
    assert p["themeId"] == "aurum"


def test_ai_generated_custom_model(client_with_capture):
    client, payloads = client_with_capture
    _run(
        client.generate_carousel(
            content="x",
            image_source="aiGenerated",
            image_model="flux-1-pro",
            platform="linkedin",
        )
    )
    p = payloads[0]
    assert p["imageOptions"]["model"] == "flux-1-pro"
    assert p["exportAs"] == "pdf"
    assert p["cardOptions"]["dimensions"] == "4x5"
