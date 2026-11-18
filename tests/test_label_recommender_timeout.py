"""标签辅助 AI 调用向模型层委托响应超时。"""

from types import SimpleNamespace

import pytest

from backend.services.ai_reviewer.label_recommender import LabelRecommender


class _Client:
    def __init__(self):
        self.calls = []

    async def call_with_retry(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))], usage=None
        )


class _PromptBuilder:
    def build_label_recommendation_message(self, *_args):
        return "labels"


class _Parser:
    def parse_label_recommendation(self, _text):
        return []


@pytest.mark.asyncio
async def test_auxiliary_labels_use_provider_timeout_policy():
    client = _Client()
    recommender = LabelRecommender(
        api_client=client,
        prompt_builder=_PromptBuilder(),
        result_parser=_Parser(),
    )

    result = await recommender.recommend_labels(
        {},
        {"bug": {}},
        {},
    )

    assert result == []
    assert len(client.calls) == 1
    assert client.calls[0]["role"] == "summary"
    assert "timeout" not in client.calls[0]
