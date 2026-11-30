"""Resilient LLM invocation helper with Pydantic output validation and automated retry."""

import json
import logging
import os
from pathlib import Path
import time
from typing import Callable, Type, TypeVar

from dotenv import load_dotenv
from groq import (
    APIConnectionError,
    APITimeoutError,
    Groq,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_client: Groq | None = None


def get_groq_client() -> Groq:
    global _client
    if _client is None:
        _client = Groq(api_key=os.getenv("GROQ_API_KEY"), timeout=30.0)
    return _client


def call_llm_with_validation(
    schema: Type[T],
    prompt: str,
    system_prompt: str = "Return only valid JSON matching the requested schema.",
    pre_validate_hook: Callable[[dict], dict] | None = None,
    model: str | None = None,
    temperature: float = 0.0,
    max_retries: int = 1,
    timeout: float = 30.0,
) -> T:
    """Call Groq LLM with a 30s timeout, exponential backoff (3 tries) on network/rate errors,

    and strict Pydantic validation with schema feedback retry.
    """
    client = get_groq_client()
    model_name = model or os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]

    last_error: Exception | None = None
    raw_content = ""

    for attempt in range(max_retries + 1):
        # 1. Network invocation with 30s timeout and exponential backoff (3 tries)
        network_retries = 3
        response = None
        for net_attempt in range(network_retries):
            try:
                response = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=temperature,
                    timeout=timeout,
                )
                break
            except (APIConnectionError, RateLimitError, APITimeoutError, InternalServerError) as net_err:
                if net_attempt == network_retries - 1:
                    logger.exception(
                        "Groq call failed after %d network/rate-limit attempts: %s",
                        network_retries,
                        net_err,
                    )
                    raise
                backoff_delay = 1.0 * (2 ** net_attempt)
                logger.warning(
                    "Groq network/rate-limit error (attempt %d/%d): %s. Retrying in %.1fs...",
                    net_attempt + 1,
                    network_retries,
                    net_err,
                    backoff_delay,
                )
                time.sleep(backoff_delay)

        if response is None:
            raise RuntimeError("Groq invocation returned empty response.")

        # 2. Parse and validate JSON output
        try:
            raw_content = response.choices[0].message.content or "{}"
            parsed_json = json.loads(raw_content)

            if pre_validate_hook:
                parsed_json = pre_validate_hook(parsed_json)

            validated_model = schema.model_validate(parsed_json)
            return validated_model

        except (json.JSONDecodeError, ValidationError) as err:
            last_error = err
            logger.warning(
                "LLM validation failed (attempt %d/%d): %s",
                attempt + 1,
                max_retries + 1,
                err,
            )

            if attempt < max_retries:
                messages.append({"role": "assistant", "content": raw_content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your previous response failed Pydantic schema validation with error:\n{err}\n\n"
                            f"Please fix the fields, ensure all required fields are present with correct types, "
                            f"and output only valid JSON matching the schema."
                        ),
                    }
                )

    raise ValueError(
        f"LLM output failed validation after {max_retries + 1} attempts: {last_error}"
    )


async def call_llm_with_validation_async(
    schema: Type[T],
    prompt: str,
    system_prompt: str = "Return only valid JSON matching the requested schema.",
    pre_validate_hook: Callable[[dict], dict] | None = None,
    model: str | None = None,
    temperature: float = 0.0,
    max_retries: int = 1,
    timeout: float = 30.0,
) -> T:
    """Run call_llm_with_validation off the asyncio event loop in a worker thread."""
    return await run_in_threadpool(
        call_llm_with_validation,
        schema=schema,
        prompt=prompt,
        system_prompt=system_prompt,
        pre_validate_hook=pre_validate_hook,
        model=model,
        temperature=temperature,
        max_retries=max_retries,
        timeout=timeout,
    )
