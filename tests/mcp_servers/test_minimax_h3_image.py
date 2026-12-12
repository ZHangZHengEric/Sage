import json
from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_servers.image_generation import unified_image_generation_server as server
from mcp_servers.image_generation.image_providers import MinimaxProvider


def mock_transport(monkeypatch, handler):
    client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client(transport=transport))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "region", "host"),
    [
        ("MiniMax-H3-Image", None, "api.minimax.cn"),
        ("MiniMax-H3-Image-Highspeed", "global", "api.minimax.io"),
    ],
)
async def test_h3_generation(monkeypatch, model, region, host):
    monkeypatch.setenv("MINIMAX_MODEL", model)
    if region is None:
        monkeypatch.delenv("MINIMAX_IMAGE_REGION", raising=False)
    else:
        monkeypatch.setenv("MINIMAX_IMAGE_REGION", region)

    def generate(request):
        assert request.url == f"https://{host}/v1/images/generations"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer test"
        assert request.extensions["timeout"]["read"] >= 600
        assert json.loads(request.content) == {
            "model": model,
            "prompt": "An alpine lake",
            "aspect_ratio": "3:2",
            "response_format": "b64_json",
            "output_format": "jpeg",
        }
        return httpx.Response(200, json={"data": [{"b64_json": "aW1hZ2U="}]})

    mock_transport(monkeypatch, generate)
    provider = MinimaxProvider("test")
    image = await provider.generate_image("An alpine lake", "3:2")
    assert image.is_base64
    assert (image.model, image.image_data, image.image_format) == (
        model,
        "aW1hZ2U=",
        "jpeg",
    )
    assert not server.get_reference_image_providers([provider])


@pytest.mark.asyncio
async def test_failed_h3_generation_is_not_resubmitted(monkeypatch):
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-H3-Image")
    monkeypatch.setenv("MINIMAX_IMAGE_REGION", "cn")
    requests = []

    def missing_result(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"error": "generation failed"}]})

    mock_transport(monkeypatch, missing_result)
    fallback = AsyncMock()
    monkeypatch.setattr(
        server, "get_available_providers", lambda: [MinimaxProvider("test"), fallback]
    )
    result, error = await server.generate_image_impl("An alpine lake")
    assert result is None
    assert "no image data" in error
    assert len(requests) == 1
    fallback.generate_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_reference_image_and_invalid_region_do_not_dispatch(monkeypatch):
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-H3-Image")
    monkeypatch.setenv("MINIMAX_IMAGE_REGION", "invalid")
    provider = MinimaxProvider("test")
    mock_transport(monkeypatch, lambda _: pytest.fail("Unexpected image request"))
    with pytest.raises(ValueError, match="text prompts only"):
        await provider.generate_image("An alpine lake", reference_image="input.jpg")
    with pytest.raises(ValueError, match="MINIMAX_IMAGE_REGION"):
        await provider.generate_image("An alpine lake")


@pytest.mark.asyncio
async def test_default_model_retains_reference_image_support(monkeypatch):
    monkeypatch.delenv("MINIMAX_MODEL", raising=False)

    def generate(request):
        assert request.url == MinimaxProvider.API_ENDPOINT
        payload = json.loads(request.content)
        assert payload["response_format"] == "base64"
        assert payload["subject_reference"][0]["image_file"] == "input.jpg"
        return httpx.Response(200, json={"data": {"image_base64": ["aW1hZ2U="]}})

    mock_transport(monkeypatch, generate)
    provider = MinimaxProvider("test")
    assert server.get_reference_image_providers([provider]) == [provider]
    assert provider.allow_generation_fallback
    result = await provider.generate_image(
        "An alpine lake", reference_image="input.jpg"
    )
    assert result.image_data == "aW1hZ2U="
