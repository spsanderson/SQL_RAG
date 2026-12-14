"""
LLM Models.

Configuration and response models for the LLM client layer.
"""
from dataclasses import dataclass
from typing import Optional

from pydantic import BaseModel, Field


class LLMConfig(BaseModel):
    """Configuration for LLM client."""

    base_url: str = Field(
        default="http://localhost:11434",
        description="Ollama API base URL",
    )
    model_name: str = Field(
        default="sqlcoder:7b",
        description="Name of the model to use",
    )
    local_only: bool = Field(
        default=True,
        description=(
            "Enforce local-only execution (reject :cloud models and "
            "non-loopback URLs)"
        ),
    )
    timeout: int = Field(
        default=45,
        gt=0,
        description="Request timeout in seconds",
    )
    temperature: float = Field(
        default=0.1,
        ge=0.0,
        description="Generation temperature",
    )
    max_tokens: int = Field(
        default=512,
        gt=0,
        description="Maximum tokens to generate",
    )
    top_p: float = Field(
        default=0.9,
        gt=0.0,
        le=1.0,
        description="Top P sampling",
    )
    retry_attempts: int = Field(
        default=3,
        ge=1,
        description="Number of retry attempts",
    )
    rate_limit_requests: int = Field(
        default=60,
        ge=1,
        description="Max requests per period",
    )
    rate_limit_period: float = Field(
        default=60.0,
        gt=0.0,
        description="Rate limit period in seconds",
    )


@dataclass
class LLMResponse:
    """Response from the LLM."""

    content: str
    model: str
    prompt_eval_count: Optional[int] = None
    eval_count: Optional[int] = None
    total_duration: Optional[int] = None
