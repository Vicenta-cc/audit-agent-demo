from unittest.mock import Mock

import pytest
from PIL import Image

from backend.audit_agent.config import settings
from backend.audit_agent.qwen_client import QwenClient


@pytest.mark.parametrize("remote", [False, True], ids=["direct", "remote"])
@pytest.mark.parametrize("image", [False, True], ids=["text", "image"])
@pytest.mark.parametrize(
    "options, expected",
    [({}, False), ({"enable_thinking": False}, False),
     ({"enable_thinking": True}, True), ({"enable_thinking": None}, None)],
    ids=["default-disabled", "explicit-disabled", "explicit-enabled", "explicit-unset"],
)
def test_thinking_setting_reaches_provider(monkeypatch, tmp_path, remote, image, options, expected):
    monkeypatch.setattr(settings, "use_remote_llm", remote)
    monkeypatch.setattr(settings, "use_remote_vlm", remote)
    client = QwenClient()
    client.api_key = "test-only-key"
    client.chat_url = "https://example.invalid/chat/completions"
    client.remote = Mock(enabled=True)
    result = {"comments": []}
    client.remote.audit_text.return_value = result
    client.remote.analyze_image.return_value = result
    response = Mock()
    response.json.return_value = {
        "choices": [{"message": {"content": '{"comments":[]}'}, "finish_reason": "stop"}],
    }
    post = Mock(return_value=response)
    monkeypatch.setattr("backend.audit_agent.qwen_client.requests.post", post)

    if image:
        path = tmp_path / "sample.png"
        Image.new("RGB", (8, 8), "red").save(path)
        actual = client.analyze_image(path, "Audit this image", **options)
    else:
        actual = client.audit_text("Audit this text", **options)
    assert actual["comments"] == []

    if remote:
        post.assert_not_called()
        call = client.remote.analyze_image if image else client.remote.audit_text
        call.assert_called_once()
        assert call.call_args.kwargs["enable_thinking"] is expected
    else:
        post.assert_called_once()
        payload = post.call_args.kwargs["json"]
        if expected is None:
            assert "enable_thinking" not in payload
        else:
            assert payload["enable_thinking"] is expected
