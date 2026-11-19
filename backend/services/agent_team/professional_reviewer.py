"""Historical result types from the retired professional-review Agent."""

from dataclasses import dataclass, field


@dataclass
class ReviewFinding:
    """审查发现。"""

    severity: str
    file: str
    message: str
    suggestion: str = ""


@dataclass
class ReviewResult:
    """专业审查结果。"""

    verdict: str  # pass / needs_improvement / reject
    score: int
    summary: str
    findings: list[ReviewFinding] = field(default_factory=list)
    improvement_suggestions: list[str] = field(default_factory=list)
    passed: bool = False
    tool_calls_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
