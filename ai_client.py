import asyncio
from typing import Any, AsyncGenerator, Awaitable, Callable
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)
from config import API_BASE_URL, API_KEY, API_MAX_RETRIES

RETRYABLE_ERRORS = (
    InternalServerError,
    RateLimitError,
    APIConnectionError,
    APITimeoutError,
    APIError,
)


def _is_retryable(exc: Exception) -> bool:
    if isinstance(
        exc, (InternalServerError, RateLimitError, APIConnectionError, APITimeoutError)
    ):
        return True
    if isinstance(exc, APIError):
        status = getattr(exc, "status_code", None)
        if status is None or status >= 500 or status in (408, 429):
            return True
        msg = str(exc).lower()
        if any(k in msg for k in ("interrupted", "temporary", "busy", "timeout", "overloaded")):
            return True
    return False


class AIClient:
    def __init__(self, base_url: str = API_BASE_URL, api_key: str = API_KEY):
        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=180.0,
            max_retries=0,
        )

    @staticmethod
    def build_messages(
        system_prompt: str,
        history: list[dict[str, str]],
        user_text: str,
        image_data_uris: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history)

        if image_data_uris:
            content_parts: list[dict[str, Any]] = []
            if user_text:
                content_parts.append({"type": "text", "text": user_text})
            for uri in image_data_uris:
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": uri}}
                )
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": user_text})
        return messages

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        on_retry: Callable[[int, int, float, Exception], Awaitable[None]] | None = None,
    ) -> tuple[str, int, int, str]:
        """Returns (text, prompt_tokens, completion_tokens, finish_reason)."""
        for attempt in range(API_MAX_RETRIES + 1):
            try:
                resp = await self.client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    stream=False,
                )
                choice = resp.choices[0]
                text = choice.message.content or ""
                finish_reason = choice.finish_reason or "stop"
                prompt_tokens = resp.usage.prompt_tokens if resp.usage else 0
                completion_tokens = resp.usage.completion_tokens if resp.usage else 0
                return text, prompt_tokens, completion_tokens, finish_reason
            except Exception as exc:
                if not _is_retryable(exc) or attempt >= API_MAX_RETRIES:
                    raise
                delay = min(3.0 * (attempt + 1), 10.0)
                if on_retry:
                    await on_retry(attempt + 1, API_MAX_RETRIES, delay, exc)
                await asyncio.sleep(delay)
        return "", 0, 0, "stop"

    async def stream_complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        on_retry: Callable[[int, int, float, Exception], Awaitable[None]] | None = None,
    ) -> AsyncGenerator[tuple[str, int, int, str | None], None]:
        """
        Yields (delta_text, prompt_tokens, completion_tokens, finish_reason).
        Retries automatically on 503/429 before streaming AND handles mid-stream
        temporary APIError interruptions gracefully.
        """
        for attempt in range(API_MAX_RETRIES + 1):
            emitted_any = False
            try:
                stream = await self.client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    stream=True,
                )
                async for chunk in stream:
                    delta = ""
                    finish_reason = None
                    if chunk.choices:
                        c0 = chunk.choices[0]
                        if c0.delta:
                            delta = c0.delta.content or ""
                        finish_reason = c0.finish_reason
                    p_tok = 0
                    c_tok = 0
                    if getattr(chunk, "usage", None):
                        p_tok = chunk.usage.prompt_tokens or 0
                        c_tok = chunk.usage.completion_tokens or 0
                    if delta:
                        emitted_any = True
                    if delta or p_tok or c_tok or finish_reason:
                        yield delta, p_tok, c_tok, finish_reason
                return
            except Exception as exc:
                # If chunks were already emitted mid-stream, let caller resume from partial output
                if emitted_any:
                    yield "", 0, 0, "interrupted"
                    return
                if not _is_retryable(exc) or attempt >= API_MAX_RETRIES:
                    raise
                delay = min(3.0 * (attempt + 1), 10.0)
                if on_retry:
                    await on_retry(attempt + 1, API_MAX_RETRIES, delay, exc)
                await asyncio.sleep(delay)
