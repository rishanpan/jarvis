"""DeepSeek streaming client over OpenRouter's OpenAI-compatible chat API.

One model everywhere: `deepseek/deepseek-v4.1-flash-1017`. Streaming is
sentence-chunked upstream by the caller, not here — this module's job is to turn
SSE into text deltas, tool calls and a usage record, and to fail with a typed
error the model can read.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

from .errors import ToolError, not_configured
from .persona import split_protocol_stream, strip_protocol_markup
from .upstream import Upstream, estimate_cost_usd

logger = logging.getLogger("jarvis.llm")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    usd: float = 0.0
    finish_reason: str = ""
    model: str = ""


class LLMClient:
    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.settings = upstream.settings

    async def _mock_stream(
        self, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[tuple[str, Any]]:
        """Deterministic offline stream: what every test runs against."""
        prompt = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                prompt = str(message.get("content") or "")
                break
        text = f"Mock reply to: {prompt[:120]}" if prompt else "Mock reply."
        for word in text.split(" "):
            yield "delta", word + " "
        response = LLMResponse(
            text=text,
            input_tokens=max(1, len(json.dumps(messages)) // 4),
            output_tokens=max(1, len(text) // 4),
            finish_reason="stop",
            model="mock/" + self.settings.model,
        )
        response.usd = estimate_cost_usd(response.input_tokens, response.output_tokens)
        yield "done", response

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        *,
        max_tokens: int = 400,
        temperature: float = 0.4,
        timeout: float = 30.0,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Yield ("delta", str) ... then ("done", LLMResponse). Never raises a raw error."""
        if self.settings.mock_upstream:
            async for item in self._mock_stream(messages, tools or []):
                yield item
            return
        if not self.settings.has_key:
            response = LLMResponse(
                text="",
                finish_reason="error",
                model=self.settings.model,
            )
            yield "error", not_configured("The language model")
            yield "done", response
            return

        body: dict[str, Any] = {
            "model": self.settings.model,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "usage": {"include": True},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        url = f"{self.settings.openrouter_base}/chat/completions"
        collected: list[str] = []
        calls: dict[int, ToolCall] = {}
        # Protocol markup (a model's own tool envelope) is not speech and not a
        # caption: hold it out of the text stream here, where every consumer
        # downstream reads from (B2-020 spoke the envelope aloud).
        protocol_held = ""
        usage_in = usage_out = 0
        finish = ""

        try:
            if self.upstream.client is None:
                await self.upstream.start()
            breaker = self.upstream.breaker("openrouter-chat")
            if breaker.is_open:
                yield "error", ToolError(
                    "upstream_unavailable",
                    "My brain is having a moment; give me a minute.",
                    retry_after_s=120,
                    safe_to_retry=True,
                )
                yield "done", LLMResponse(finish_reason="error", model=self.settings.model)
                return

            assert self.upstream.client is not None
            async with self.upstream.client.stream(
                "POST",
                url,
                json=body,
                headers={**self.upstream.auth_headers(), "Accept": "text/event-stream"},
                timeout=timeout,
            ) as response:
                if response.status_code == 429:
                    breaker.record_failure()
                    yield "error", ToolError(
                        "upstream_rate_limited",
                        "I'm being rate limited; try again in a moment.",
                        retry_after_s=30,
                        safe_to_retry=True,
                    )
                    yield "done", LLMResponse(finish_reason="error", model=self.settings.model)
                    return
                if response.status_code >= 400:
                    breaker.record_failure()
                    detail = (await response.aread())[:200].decode("utf-8", "replace")
                    logger.warning("openrouter %s: %s", response.status_code, detail)
                    yield "error", ToolError(
                        "upstream_unavailable",
                        "The language model refused the request.",
                        safe_to_retry=True,
                    )
                    yield "done", LLMResponse(finish_reason="error", model=self.settings.model)
                    return

                breaker.record_ok()
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usage"):
                        usage_in = int(chunk["usage"].get("prompt_tokens") or usage_in)
                        usage_out = int(chunk["usage"].get("completion_tokens") or usage_out)
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        finish = choice.get("finish_reason") or finish
                        piece = delta.get("content")
                        if piece:
                            safe, protocol_held = split_protocol_stream(protocol_held + piece)
                            if safe:
                                collected.append(safe)
                                yield "delta", safe
                        for index, call in enumerate(delta.get("tool_calls") or []):
                            slot = int(call.get("index", index))
                            current = calls.setdefault(
                                slot, ToolCall(id="", name="", arguments="")
                            )
                            if call.get("id"):
                                current.id = call["id"]
                            function = call.get("function") or {}
                            if function.get("name"):
                                current.name += function["name"]
                            if function.get("arguments"):
                                current.arguments += function["arguments"]
        except Exception as exc:  # noqa: BLE001 - the turn loop must never see this
            logger.warning("llm stream failed: %s", exc)
            self.upstream.breaker("openrouter-chat").record_failure()
            yield "error", ToolError(
                "upstream_unavailable",
                "I lost the connection to my brain for a second.",
                safe_to_retry=True,
            )
            yield "done", LLMResponse(finish_reason="error", model=self.settings.model)
            return

        tail, _ = split_protocol_stream(protocol_held, final=True)
        if tail:
            collected.append(tail)
            yield "delta", tail
        text = "".join(collected)
        if not usage_in:
            usage_in = max(1, len(json.dumps(messages)) // 4)
        if not usage_out:
            usage_out = max(1, len(text) // 4)
        final = LLMResponse(
            text=text,
            tool_calls=[c for c in calls.values() if c.name],
            input_tokens=usage_in,
            output_tokens=usage_out,
            finish_reason=finish or "stop",
            model=self.settings.model,
        )
        final.usd = estimate_cost_usd(final.input_tokens, final.output_tokens)
        yield "done", final

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 200,
        temperature: float = 0.0,
        timeout: float = 15.0,
    ) -> LLMResponse:
        """Non-streaming convenience for the addressee band and summary rolls."""
        if self.settings.mock_upstream:
            prompt = messages[-1].get("content", "") if messages else ""
            text = "yes"
            return LLMResponse(
                text=text,
                input_tokens=max(1, len(str(prompt)) // 4),
                output_tokens=1,
                finish_reason="stop",
                model="mock/" + self.settings.model,
            )
        if not self.settings.has_key:
            return LLMResponse(finish_reason="error", model=self.settings.model)

        body = {
            "model": self.settings.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        try:
            response = await self.upstream.request(
                "POST",
                f"{self.settings.openrouter_base}/chat/completions",
                name="openrouter-chat",
                json_body=body,
                timeout=timeout,
            )
            if response.status_code >= 400:
                return LLMResponse(finish_reason="error", model=self.settings.model)
            data = response.json()
            choice = (data.get("choices") or [{}])[0]
            usage = data.get("usage") or {}
            result = LLMResponse(
                text=strip_protocol_markup((choice.get("message") or {}).get("content") or ""),
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                finish_reason=choice.get("finish_reason") or "stop",
                model=data.get("model") or self.settings.model,
            )
            result.usd = estimate_cost_usd(result.input_tokens, result.output_tokens)
            return result
        except ToolError:
            return LLMResponse(finish_reason="error", model=self.settings.model)
