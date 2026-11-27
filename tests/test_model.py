import asyncio
import json

import httpx
import pytest
from openai import AsyncOpenAI

from desktop_monitor.server.llm import (
    VISION,
    Model,
    ModelFailure,
    ModelSettings,
    Triage,
    Visual,
    _validate_response,
)
from desktop_monitor.server.storage import Storage


def test_openai_compatible_image_request_and_usage(tmp_path):
    async def exercise():
        store = Storage(tmp_path)
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            assert request.url.path == "/chat/completions"
            return httpx.Response(
                200,
                json={
                    "id": "test",
                    "model": "deepseek-flash",
                    "object": "chat.completion",
                    "created": 0,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(
                                    {"verdict": "inconclusive", "observation": "test"}
                                ),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )

        settings = ModelSettings(max_attempts=2, final_attempts=1)
        model = Model(store, demo=True, settings=settings)
        model.demo = False
        model.model = "deepseek-flash"
        model.client = AsyncOpenAI(
            api_key="testing-placeholder",
            base_url="https://example.invalid",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            max_retries=0,
        )
        try:
            result = await model.ask(
                "s1", Visual, VISION, {}, user_text="Question Q", image=b"\x89PNG-test"
            )
            assert result.verdict == "inconclusive"
            payload = requests[0]
            assert payload["model"] == "deepseek-flash"
            assert payload["thinking"]["type"] == "disabled"
            assert payload["response_format"] == {"type": "json_object"}
            assert payload["messages"][1]["content"][0] == {"type": "text", "text": "Question Q"}
            assert payload["messages"][1]["content"][1]["image_url"]["url"].startswith(
                "data:image/png;base64,"
            )
            assert store.usage("s1") == (1, 15)
            with pytest.raises(ModelFailure, match="budget"):
                await model.ask("s1", Visual, VISION, {"question": "Q"})
            assert len(requests) == 1
        finally:
            await model.close()
            store.db.close()

    asyncio.run(exercise())


def test_oversized_reference_list_keeps_grounded_analysis():
    ids = [f"a{i}" for i in range(24)]
    finding = {"activity_ids": ids, "text": "Test evidence", "risk": "low"}
    content = json.dumps(
        {
            "summary": "Recorded actions",
            "findings": [finding, {**finding, "activity_ids": [*ids, "invented"]}],
            "evidence_requests": [],
        }
    )
    result = _validate_response(Triage, content, {"activities": [{"activity_id": i} for i in ids]})
    assert result.summary == "Recorded actions"
    assert len(result.findings) == 1
    assert result.findings[0].activity_ids == ids[:8] + ids[-8:]


def test_triage_ignores_an_extra_image_label_and_keeps_valid_batch():
    content = json.dumps(
        {
            "summary": "Viewed documents",
            "findings": [],
            "evidence_requests": [
                {"evidence_id": "e1", "question": "What is visible?", "title": "Image"}
            ],
        }
    )
    result = _validate_response(Triage, content, {})
    assert result.summary == "Viewed documents"
    assert result.evidence_requests[0].model_dump() == {
        "evidence_id": "e1",
        "question": "What is visible?",
    }
