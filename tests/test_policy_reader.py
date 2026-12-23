"""Which AI service reads a policy: Claude first, OpenAI as the backup."""

from types import SimpleNamespace

import pytest
from app.core.uploads import DetectedFile
from app.modules.policies import extraction

ANSWER = '{"policy_number": "P/1"}'
PNG = DetectedFile(content_type="image/png", extension="png")


def _settings(**keys):
    base = {
        "anthropic_api_key": "",
        "anthropic_model_name": "claude-haiku-5-5",
        "openai_api_key": "",
        "openai_timeout_seconds": 5,
    }
    return SimpleNamespace(**(base | keys))


def _claude(monkeypatch, *, stop_reason="end_turn", error=None):
    calls = []

    class Client:
        def __init__(self, **_):
            self.messages = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def create(self, **request):
            calls.append(request)
            if error:
                raise error
            blocks = [
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=ANSWER),
            ]
            return SimpleNamespace(stop_reason=stop_reason, content=blocks)

    monkeypatch.setattr(extraction.anthropic, "AsyncAnthropic", Client)
    return calls


def _openai(monkeypatch):
    calls = []

    async def chat(_settings, messages):
        calls.append(messages)
        return {"policy_number": "P/2"}

    monkeypatch.setattr(extraction, "_chat_completion", chat)
    return calls


async def test_claude_reads_a_picture(monkeypatch):
    claude, openai = _claude(monkeypatch), _openai(monkeypatch)
    settings = _settings(anthropic_api_key="a", openai_api_key="o")
    result = await extraction.extract_policy(settings, data=b"img", detected=PNG)
    assert result["policy_number"] == "P/1"
    assert not openai
    image, text = claude[0]["messages"][0]["content"]
    assert image["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": "aW1n",
    }
    assert text["type"] == "text"


@pytest.mark.parametrize(
    "failure", [{"error": RuntimeError("down")}, {"stop_reason": "refusal"}]
)
async def test_openai_takes_over_when_claude_fails(monkeypatch, failure):
    _claude(monkeypatch, **failure)
    _openai(monkeypatch)
    settings = _settings(anthropic_api_key="a", openai_api_key="o")
    result = await extraction.extract_policy(settings, data=b"img", detected=PNG)
    assert result["policy_number"] == "P/2"


async def test_claude_failure_without_a_backup_is_reported(monkeypatch):
    _claude(monkeypatch, error=RuntimeError("down"))
    with pytest.raises(extraction.ExtractionError):
        await extraction.extract_policy(
            _settings(anthropic_api_key="a"), data=b"img", detected=PNG
        )


async def test_openai_alone_still_reads(monkeypatch):
    claude, _ = _claude(monkeypatch), _openai(monkeypatch)
    result = await extraction.extract_policy(
        _settings(openai_api_key="o"), data=b"img", detected=PNG
    )
    assert result["policy_number"] == "P/2"
    assert not claude
