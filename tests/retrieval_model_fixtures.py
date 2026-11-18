"""Small catalog projections for isolated retrieval provider tests."""

from dataclasses import replace

from backend.core.ai_protocol.resolver import resolve_candidate


def retrieval_candidate(
    role, *, provider=None, model="model", key="test-only", base=None, account_id=None
):
    provider = provider or ("openai" if role == "embedding" else "siliconflow")
    candidate = resolve_candidate(provider, model, key, base, account_id=account_id)
    caps = replace(candidate.model.capabilities, chat=False, **{role: True})
    return replace(candidate, model=replace(candidate.model, capabilities=caps))
