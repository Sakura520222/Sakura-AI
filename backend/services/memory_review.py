"""A single, tool-free memory review runtime shared by project and Chat jobs."""

from contextlib import aclosing

from pydantic import BaseModel, ConfigDict, Field

from backend.core.log_sanitizer import sanitize_text
from backend.services.memory_policy import MemoryContent
from backend.services.platform_runtime import get_platform_runtime
from backend.services.service_execution_capacity import service_execution_scope


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    content: MemoryContent
    evidence: str = Field(min_length=8, max_length=800)


async def run_memory_review(
    evidence: str,
    instructions: str,
    *,
    require_native: bool = False,
    reject_redacted_result: bool = False,
) -> Candidate | None:
    from backend.services.ai_reviewer.api_client import AIApiClient

    messages = [
        {
            "role": "system",
            "content": instructions
            + '\nReturn JSON {"content":"a short factual note","evidence":"verbatim excerpt supporting it"} or null.',
        },
        {"role": "user", "content": evidence},
    ]

    async def tool(_call):
        raise RuntimeError("Memory extraction does not allow tool effects")

    runtime = get_platform_runtime()
    async with (
        service_execution_scope("memory_reflection", admit_billing=False),
        aclosing(AIApiClient()) as client,
    ):

        async def model(transcript, _tools):
            response = await client.call_with_retry(
                role="summary",
                model="",
                messages=transcript,
                output_token_cap=800,
            )
            if not response.choices:
                raise RuntimeError("Memory model returned no choices")
            return {
                "role": "assistant",
                "content": response.choices[0].message.content or "",
            }

        if runtime.available():
            result = await runtime.run(
                messages=messages,
                tools=[],
                invoke_model=model,
                invoke_tool=tool,
                max_turns=1,
            )
            if result.finish_reason != "stop":
                raise RuntimeError("Memory extraction did not complete")
            content = result.messages[-1]["content"]
        elif require_native:
            raise RuntimeError("Memory review runtime is unavailable")
        else:
            content = (await model(messages, []))["content"]
    content = content.strip().removeprefix("```json").removesuffix("```").strip()
    if content == "null":
        return None
    candidate = Candidate.model_validate_json(content)
    if candidate.evidence not in evidence:
        return None
    safe_content = sanitize_text(candidate.content)
    if reject_redacted_result and safe_content != candidate.content:
        return None
    candidate.content = safe_content
    return candidate
