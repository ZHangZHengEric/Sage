import base64
import io
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from mcp_servers.image_generation import unified_image_generation_server as server
from mcp_servers.image_generation.image_providers import MinimaxProvider


@pytest.fixture
def jpeg():
    stream = io.BytesIO()
    Image.new("RGB", (3, 2), "blue").save(stream, format="JPEG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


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
async def test_h3_generation(monkeypatch, model, region, host, jpeg):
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
        return httpx.Response(200, json={"data": [{"b64_json": jpeg}]})

    mock_transport(monkeypatch, generate)
    provider = MinimaxProvider("test")
    image = await provider.generate_image("An alpine lake", "3:2")
    assert image.is_base64
    assert (image.model, image.image_data, image.image_format) == (
        model,
        jpeg,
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
async def test_default_model_retains_reference_image_support(monkeypatch, jpeg):
    monkeypatch.delenv("MINIMAX_MODEL", raising=False)

    def generate(request):
        assert request.url == MinimaxProvider.API_ENDPOINT
        payload = json.loads(request.content)
        assert payload["response_format"] == "base64"
        assert payload["subject_reference"][0]["image_file"] == "input.jpg"
        return httpx.Response(200, json={"data": {"image_base64": [jpeg]}})

    mock_transport(monkeypatch, generate)
    provider = MinimaxProvider("test")
    assert server.get_reference_image_providers([provider]) == [provider]
    assert provider.allow_generation_fallback
    result = await provider.generate_image(
        "An alpine lake", reference_image="input.jpg"
    )
    assert result.image_data == jpeg


@pytest.mark.asyncio
async def test_invalid_region_uses_next_provider_without_dispatch(monkeypatch):
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-H3-Image")
    monkeypatch.setenv("MINIMAX_IMAGE_REGION", "invalid")
    mock_transport(monkeypatch, lambda _: pytest.fail("Unexpected image request"))
    fallback = AsyncMock()
    monkeypatch.setattr(
        server, "get_available_providers", lambda: [MinimaxProvider("test"), fallback]
    )
    result, error = await server.generate_image_impl("lake")
    assert error is None and result is fallback.generate_image.return_value
    fallback.generate_image.assert_awaited_once_with(
        prompt="lake", aspect_ratio="1:1", reference_image=None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["save", "timeout", "invalid_json", "write_error"])
async def test_h3_dispatch_and_output(monkeypatch, tmp_path, jpeg, mode):
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-H3-Image")
    monkeypatch.setenv("MINIMAX_IMAGE_REGION", "cn")
    requests = []

    def generate(request):
        requests.append(request)
        if mode == "timeout":
            raise httpx.ReadTimeout("response timed out")
        if mode == "invalid_json":
            return httpx.Response(200, content=b"invalid")
        return httpx.Response(200, json={"data": [{"b64_json": jpeg}]})

    mock_transport(monkeypatch, generate)
    fallback = AsyncMock()
    monkeypatch.setattr(
        server, "get_available_providers", lambda: [MinimaxProvider("test"), fallback]
    )
    path = tmp_path if mode == "write_error" else tmp_path / "lake.jpg"
    result, error = await server.generate_image_impl("lake", output_path=str(path))
    assert len(requests) == 1
    fallback.generate_image.assert_not_awaited()
    if mode == "save":
        assert error is None and not result.is_base64 and result.image_data == str(path)
        assert path.read_bytes() == base64.b64decode(jpeg)
        with Image.open(path) as image:
            image.load()
            assert image.format == "JPEG" and image.size == (3, 2)
    else:
        assert result is None and error
