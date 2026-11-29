import base64
import json
import logging
import os
import warnings
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Union

import anthropic
import openai
from app.database.models import Message
from app.llm.citation_handler import CitationHandler
from app.llm.usage import LLMUsage
from app.llm.utils import (
    STREAM_RESTART,
    EmptyResponseError,
    LLMBlockedError,
    stream_with_retry,
)
from app.schemas.responses import (
    FileContent,
    SupplementaryContent,
    TextContent,
    ToolCall,
    ToolCallResult,
)
from google import genai
from google.genai.types import (
    AutomaticFunctionCallingConfig,
    Content,
    ContentListUnion,
    FinishReason,
    FunctionCallingConfig,
    FunctionCallingConfigMode,
    FunctionDeclaration,
    GenerateContentConfig,
    GenerateContentResponse,
    HttpOptions,
    Part,
    ThinkingConfig,
    Tool,
    ToolConfig,
)
from langfuse.openai import AsyncOpenAI as LangfuseAsyncOpenAI
from langfuse.openai import OpenAI as LangfuseOpenAI
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionToolMessageParam,
    ChatCompletionToolParam,
    ChatCompletionUserMessageParam,
)

logger = logging.getLogger(__name__)

# Gemini 4 takes the thinking level MAX, which the SDK's ThinkingLevel doesn't
# list. It sends it as given, and warns.
warnings.filterwarnings("ignore", message="MAX is not a valid ThinkingLevel")


class LLMProvider(Enum):
    GEMINI = "gemini"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"


class LLMResponse:
    """Standardized response format across all LLM providers"""

    def __init__(
        self,
        text: str,
        model: str,
        provider: LLMProvider,
        thinking: Optional[str] = None,
        tool_calls: Optional[List[ToolCall]] = None,
        usage: Optional[LLMUsage] = None,
    ):
        self.text = text
        self.model = model
        self.provider = provider
        self.thinking = thinking
        self.tool_calls = tool_calls or []
        self.usage = usage


class StreamChunk:
    """Standardized streaming chunk format across all LLM providers"""

    def __init__(
        self,
        text: str,
        model: str,
        provider: LLMProvider,
        is_done: bool = False,
        is_restart: bool = False,
        usage: Optional[LLMUsage] = None,
    ):
        self.text = text
        self.model = model
        self.provider = provider
        self.is_done = is_done
        # Set when the upstream connection dropped and the request was re-sent.
        # Everything streamed before this chunk belongs to the abandoned
        # attempt and must be discarded; a full replacement answer follows.
        self.is_restart = is_restart
        # Set on the empty chunk that closes a completed stream, when the
        # provider reported its usage: that of every attempt the stream made.
        self.usage = usage


# Union type for all content types
MessageContent = Union[TextContent, FileContent, SupplementaryContent]
MessageParam = Union[str, Sequence[MessageContent]]


class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers"""

    @property
    @abstractmethod
    def client(self) -> Any:
        """Get the underlying client for this provider"""
        pass

    @abstractmethod
    def generate_content(
        self,
        model: str,
        contents: Union[str, MessageParam],
        system_prompt: Optional[str] = None,
        history: Optional[List[Message]] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
        enable_thinking: bool = False,
        schema: Optional[Dict] = None,
        reasoning_effort: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> LLMResponse:
        """Generate content using the provider's API

        Args:
            model: The model identifier to use
            contents: The message content to send
            system_prompt: Optional system prompt
            history: Optional conversation history
            function_declarations: Optional list of tool/function declarations
            tool_call_results: Optional list of tool call results from previous calls
            enable_thinking: Whether to enable thinking/reasoning mode
            schema: Optional JSON schema dict for structured output. When provided,
                the response will be constrained to match this schema.
            reasoning_effort: How hard a reasoning model should think, passed
                as the provider's own effort setting. None leaves the model at
                its default.
            timeout: Seconds the call may take before it counts as hung. None
                leaves the SDK's default.
            **kwargs: Additional provider-specific arguments
        """
        pass

    @abstractmethod
    def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Send a streaming message"""
        pass

    @abstractmethod
    def _convert_message_content(self, content: MessageParam) -> Any:
        """Convert generic message content to provider-specific format"""
        pass


def strict_json_schema(
    schema: Dict[str, Any], optional_nullable: bool = False
) -> Dict[str, Any]:
    """Put a JSON schema in the strict form structured outputs take: every
    object sets additionalProperties to false and lists all its properties as
    required, and a $ref carries no sibling keywords. Every provider gets
    schemas in this form. A property that had a default is now always
    generated.

    With `optional_nullable`, a property that wasn't required may be null, for
    tool parameters, whose callers read a null as an argument left out.
    """
    defs = schema.get("$defs", {})

    def nullable(node: Dict[str, Any]) -> Dict[str, Any]:
        kind = node.get("type")
        if isinstance(kind, str):
            node = {**node, "type": [kind, "null"]}
            if "enum" in node:
                node["enum"] = [*node["enum"], None]
            return node
        return {"anyOf": [node, {"type": "null"}]}

    def strict(node: Any) -> Any:
        if isinstance(node, list):
            return [strict(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node and len(node) > 1:
            # Inline the definition, so its siblings (e.g. a description) can stay.
            target = defs[node["$ref"].split("/")[-1]]
            node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        result: Dict[str, Any] = {}
        for key, value in node.items():
            if key == "default":
                continue
            if key in ("properties", "$defs"):
                result[key] = {name: strict(sub) for name, sub in value.items()}
            else:
                result[key] = strict(value)
        if "properties" in node:
            if optional_nullable:
                required = set(node.get("required", []))
                result["properties"] = {
                    name: sub if name in required else nullable(sub)
                    for name, sub in result["properties"].items()
                }
            result["additionalProperties"] = False
            result["required"] = list(node["properties"])
        return result

    return strict(schema)


def strict_tool_parameters(declaration: Dict[str, Any]) -> Dict[str, Any]:
    """A tool's parameters in the strict form strict tools take. An optional
    parameter becomes nullable, and tool_arguments drops its null."""
    return strict_json_schema(
        declaration.get("parameters") or {"type": "object", "properties": {}},
        optional_nullable=True,
    )


def tool_arguments(args: Dict[str, Any]) -> Dict[str, Any]:
    """A strict tool call's arguments as the tool takes them: a null is an
    optional argument the model left out."""
    return {k: v for k, v in args.items() if v is not None}


# Finish reasons where the model landed on a verdict rather than failing. Some
# of them are stable properties of the request and re-asking only burns tokens;
# the rest depend on which continuation got sampled. LLMBlockedError.reason
# carries the distinction (see is_resamplable).
BLOCKED_FINISH_REASONS = {
    FinishReason.SAFETY,
    FinishReason.RECITATION,
    FinishReason.BLOCKLIST,
    FinishReason.PROHIBITED_CONTENT,
    FinishReason.SPII,
    FinishReason.MALFORMED_FUNCTION_CALL,
}


class GeminiProvider(BaseLLMProvider):
    """Gemini LLM provider implementation"""

    def __init__(self):
        self.api_key = os.getenv("GEMINI_API_KEY")
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY environment variable is required")

        # The SDK makes one attempt; BaseLLMClient and stream_with_retry make
        # the second (see ATTEMPTS_PER_MODEL).
        self._client = genai.Client(api_key=self.api_key)

    @property
    def client(self) -> genai.Client:
        return self._client

    def generate_content(
        self,
        model: str,
        contents: Union[str, MessageParam],
        system_prompt: Optional[str] = None,
        history: Optional[List[Message]] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
        enable_thinking: bool = False,
        schema: Optional[Dict] = None,
        reasoning_effort: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> LLMResponse:

        def get_thought(response: GenerateContentResponse) -> str:
            thoughts = ""
            if response.candidates and response.candidates[0].content:
                for part in response.candidates[0].content.parts or []:
                    if part.thought:
                        thoughts += str(part.text) + "\n"
            return thoughts.strip()

        # Gemini takes the parameters as JSON Schema, as the other providers do.
        tools = (
            Tool(
                function_declarations=[
                    FunctionDeclaration(
                        name=func["name"],
                        description=func.get("description"),
                        parameters_json_schema=func.get("parameters"),
                    )
                    for func in function_declarations
                ]
            )
            if function_declarations
            else None
        )

        config = GenerateContentConfig(
            http_options=HttpOptions(timeout=int(timeout * 1000)) if timeout else None
        )

        # Apply structured output schema if provided
        if schema:
            config.response_mime_type = "application/json"
            config.response_json_schema = schema

        if tools:
            config.tools = [tools]
            config.tool_config = ToolConfig(
                function_calling_config=FunctionCallingConfig(
                    mode=FunctionCallingConfigMode.ANY
                )
            )
            config.automatic_function_calling = AutomaticFunctionCallingConfig(
                disable=True  # Disable automatic function calling
            )

        config.thinking_config = self._thinking_config(
            reasoning_effort, include_thoughts=enable_thinking
        )

        if system_prompt:
            config.system_instruction = system_prompt

        # Build contents list directly without intermediate conversion
        all_contents = self._prepare_gemini_messages(
            history=history or [],
            new_message=contents,
            tool_call_results=tool_call_results,
        )

        response = self.client.models.generate_content(
            model=model, contents=all_contents, config=config, **kwargs
        )

        # A block that cut the answer off midway leaves it unfinished.
        if (
            not response
            or not (response.text or response.function_calls)
            or self._finish_reason(response) in BLOCKED_FINISH_REASONS
        ):
            self._raise_for_empty_response(response, model)

        # Extract tool calls from Gemini response, generating IDs for tracking.
        # Walk the raw parts (not response.function_calls) so each call's
        # thought_signature can be captured — Gemini 3 requires signatures to
        # be round-tripped when the calls are replayed in a later turn.
        tool_calls = []
        response_parts = []
        if response.candidates and response.candidates[0].content:
            response_parts = response.candidates[0].content.parts or []
        if response_parts:
            import base64
            import uuid

            for part in response_parts:
                fn = getattr(part, "function_call", None)
                if fn is None:
                    continue
                raw_signature = getattr(part, "thought_signature", None)
                signature = (
                    base64.b64encode(raw_signature).decode() if raw_signature else None
                )
                if fn.name and fn.args:
                    tool_calls.append(
                        ToolCall(
                            id=str(uuid.uuid4()),
                            name=fn.name,
                            args=dict(fn.args),
                            thought_signature=signature,
                        )
                    )
                elif fn.name == "STOP":
                    tool_calls.append(
                        ToolCall(
                            id=str(uuid.uuid4()),
                            name="stop",
                            args={},
                            thought_signature=signature,
                        )
                    )

        thinking = get_thought(response)

        return LLMResponse(
            text=response.text or "",
            model=model,
            provider=LLMProvider.GEMINI,
            thinking=thinking,
            tool_calls=tool_calls,
            usage=LLMUsage.from_gemini(response.usage_metadata),
        )

    @staticmethod
    def _thinking_config(
        reasoning_effort: Optional[str], include_thoughts: bool = False
    ) -> Optional[ThinkingConfig]:
        if not reasoning_effort and not include_thoughts:
            return None
        return ThinkingConfig(
            thinking_level=reasoning_effort.upper() if reasoning_effort else None,  # type: ignore[arg-type]
            include_thoughts=include_thoughts or None,
        )

    @staticmethod
    def _finish_reason(response: GenerateContentResponse) -> Any:
        candidates = response.candidates or []
        return getattr(candidates[0], "finish_reason", None) if candidates else None

    @staticmethod
    def _raise_for_empty_response(
        response: Optional[GenerateContentResponse], model: str
    ) -> None:
        if response is None:
            raise EmptyResponseError(f"No response object from Gemini ({model})")

        prompt_block = getattr(
            getattr(response, "prompt_feedback", None), "block_reason", None
        )
        if prompt_block:
            raise LLMBlockedError(
                f"Gemini blocked the prompt ({model}): block_reason={prompt_block}"
            )

        candidates = response.candidates or []
        if not candidates:
            raise EmptyResponseError(
                f"Gemini returned no candidates ({model}); prompt_feedback="
                f"{getattr(response, 'prompt_feedback', None)}"
            )

        candidate = candidates[0]
        finish_reason = getattr(candidate, "finish_reason", None)
        parts = (
            (getattr(candidate.content, "parts", None) or [])
            if candidate.content
            else []
        )
        thought_only = bool(parts) and all(getattr(p, "thought", False) for p in parts)

        detail = (
            f"finish_reason={finish_reason}, parts={len(parts)}, "
            f"thought_only={thought_only}"
        )

        if finish_reason in BLOCKED_FINISH_REASONS:
            raise LLMBlockedError(
                f"Gemini declined to answer ({model}): {detail}",
                reason=getattr(finish_reason, "name", str(finish_reason)),
            )

        # MAX_TOKENS, OTHER, or STOP-with-empty-text: another draw may answer.
        raise EmptyResponseError(f"Empty response from Gemini ({model}): {detail}")

    async def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Send streaming message to Gemini.

        Uses the async client so the socket reads yield to the event loop —
        the sync client blocks the whole worker, which starves other in-flight
        streams until their upstream gives up and closes the connection.
        """

        config = GenerateContentConfig(
            system_instruction=system_prompt,
            thinking_config=self._thinking_config(reasoning_effort),
        )

        # Start with file content for caching if present
        contents = self._prepare_gemini_messages(
            history=history, new_message=message, file=file
        )

        # `chunk.text` skips thought parts and function-call parts, so a stream
        # can run to completion and hand the caller nothing at all. Without
        # this tally the caller cannot tell that apart from a model that
        # answered with silence, and the user gets a blank message with no
        # error raised anywhere.
        state: Dict[str, Any] = {"saw_text": False, "finish_reason": None}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            # A retry re-opens the stream, so the previous attempt's text and
            # finish reason stop counting.
            state.update(saw_text=False, finish_reason=None)
            attempt_usage.append(None)
            return await self.client.aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
                **kwargs,
            )

        def raise_if_no_answer() -> None:
            # A block that cut the answer off midway leaves it unfinished.
            if (
                state["finish_reason"] in BLOCKED_FINISH_REASONS
                or not state["saw_text"]
            ):
                self._raise_for_empty_stream(state["finish_reason"], model)

        async for chunk in stream_with_retry(
            open_stream,
            description=f"gemini/{model}",
            on_complete=raise_if_no_answer,
        ):
            if chunk is STREAM_RESTART:
                yield StreamChunk(
                    text="",
                    model=model,
                    provider=LLMProvider.GEMINI,
                    is_restart=True,
                )
                continue

            for candidate in getattr(chunk, "candidates", None) or []:
                finish_reason = getattr(candidate, "finish_reason", None)
                if finish_reason:
                    state["finish_reason"] = finish_reason

            text = chunk.text if chunk.text else ""
            if text:
                state["saw_text"] = True

            yield StreamChunk(
                text=text,
                model=model,
                provider=LLMProvider.GEMINI,
                is_done=False,
            )
            # Each chunk's usage covers the attempt so far.
            if chunk.usage_metadata:
                attempt_usage[-1] = chunk.usage_metadata

        usage = LLMUsage.total(LLMUsage.from_gemini(u) for u in attempt_usage)
        if usage is not None:
            yield StreamChunk(
                text="",
                model=model,
                provider=LLMProvider.GEMINI,
                is_done=True,
                usage=usage,
            )

    @staticmethod
    def _raise_for_empty_stream(finish_reason: Any, model: str) -> None:
        """Classify a stream that ended having produced no answer text, or
        one a block cut off.

        The same split the non-streaming path makes: a verdict the model
        landed on is an LLMBlockedError, whose reason decides whether a fresh
        draw is worth taking. Anything else — an exhausted output budget, a
        bare STOP with nothing to show — is a transient miss worth re-issuing.
        """
        detail = f"finish_reason={finish_reason}"

        if finish_reason in BLOCKED_FINISH_REASONS:
            raise LLMBlockedError(
                f"Gemini declined to answer ({model}): {detail}",
                reason=getattr(finish_reason, "name", str(finish_reason)),
            )

        raise EmptyResponseError(
            f"Gemini stream produced no answer text ({model}): {detail}"
        )

    def _prepare_gemini_messages(
        self,
        history: List[Message],
        new_message: MessageParam,
        file: FileContent | None = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
    ) -> ContentListUnion:
        """Prepare Gemini messages format including history and new message with front-loading for caching

        For tool calling, the message structure is:
        1. User message (original query)
        2. Model message with function calls (reconstructed from tool_call_results)
        3. User message with function responses
        4. New user message (current query/continuation)
        """
        messages: List[Content] = []

        if file:
            formatted_file = self._convert_message_content([file])
            messages.append(formatted_file)

        # Add history after file
        formatted_history = self._convert_chat_history_to_api_format(history)
        messages.extend(formatted_history)

        # Add the new (user) message. When there are tool call results, this is
        # the original query and must precede the reconstructed tool exchange so
        # the sequence is a valid user -> model(call) -> user(response) turn.
        converted_message = self._convert_message_content(new_message)
        messages.append(converted_message)

        # Add tool call results if present (multi-turn function calling).
        # Gemini requires the function-response turn to come immediately after a
        # model turn containing the matching function calls, and validates the
        # replayed turn structure — so results accumulated over several model
        # turns must be replayed as several turns, not merged into one. Gemini
        # attaches a thought signature to the FIRST function-call part of each
        # model turn (parallel calls in the same turn carry none), so a
        # signature marks a turn boundary.
        if tool_call_results:
            turns: List[List[ToolCallResult]] = []
            for result in tool_call_results:
                if result.thought_signature or not turns:
                    turns.append([result])
                else:
                    turns[-1].append(result)

            for turn in turns:
                function_call_parts = []
                function_response_parts = []
                for result in turn:
                    call_part = Part.from_function_call(
                        name=result.name, args=result.args or {}
                    )
                    # Replay the thought signature Gemini attached to the
                    # original call — Gemini 3 rejects replayed calls without
                    # one. Some models (e.g. flash-lite) emit calls with no
                    # signature yet still validate on replay; the docs
                    # prescribe this sentinel for that case.
                    if result.thought_signature:
                        import base64

                        call_part.thought_signature = base64.b64decode(
                            result.thought_signature
                        )
                    else:
                        logger.debug(
                            f"Replaying tool call {result.name} without a captured "
                            "thought signature; using validation-bypass sentinel"
                        )
                        call_part.thought_signature = (
                            b"context_engineering_is_the_way_to_go"
                        )
                    function_call_parts.append(call_part)

                    # Serialize result to a format Gemini can handle
                    result_value = result.result
                    if isinstance(result_value, (dict, list)):
                        import json

                        result_value = json.dumps(result_value)
                    elif not isinstance(result_value, str):
                        result_value = str(result_value)

                    function_response_parts.append(
                        Part.from_function_response(
                            name=result.name,
                            response={"result": result_value},
                        )
                    )

                # Model turn with the function calls, then user turn with
                # responses.
                if function_response_parts:
                    messages.append(Content(role="model", parts=function_call_parts))
                    messages.append(Content(role="user", parts=function_response_parts))

        return messages  # type: ignore

    def _convert_chat_history_to_api_format(
        self,
        messages: List[Message],
    ) -> list[Content]:
        """
        Convert chat history to Chat API format
        """
        api_format = []
        for message in messages:
            references = CitationHandler.format_citations(message.references["citations"]) if message.references else None  # type: ignore

            f_message = (
                f"{message.content}\n\n{references}" if references else message.content
            )

            api_format.append(
                Content(
                    role="user" if message.role == "user" else "model",
                    parts=[{"text": f_message}],  # type: ignore
                )
            )

        return api_format

    def _convert_message_content(self, content: MessageParam) -> Any:
        """Convert generic message content to Gemini Part format"""
        from google.genai.types import Part

        if isinstance(content, str):
            return content

        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, TextContent):
                    parts.append(Part.from_text(text=item.text))
                elif isinstance(item, FileContent):
                    parts.append(
                        Part.from_bytes(data=item.data, mime_type=item.mime_type)
                    )
                elif isinstance(item, SupplementaryContent):
                    # Format supplementary content with XML tags to clearly delineate it
                    formatted = f"<{item.label}>\n{item.content}\n</{item.label}>"
                    parts.append(Part.from_text(text=formatted))

            # If we have multiple parts, we need to return them as proper Parts
            # If only one part, return it directly
            if len(parts) == 1:
                return parts[0]
            else:
                return parts

        return content


class OpenAIProvider(BaseLLMProvider):
    """OpenAI LLM provider implementation"""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        supports_pdf_input: bool = True,
    ):

        # Allow explicit api_key/base_url overrides while keeping env-based defaults.
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")

        if not self.api_key:
            raise ValueError("OPENAI_API_KEY environment variable is required")

        # For standard OpenAI, base_url should be None. For OpenAI-compatible
        # providers, pass a custom base_url when constructing this provider.
        # The SDK makes one attempt; BaseLLMClient and stream_with_retry make
        # the second (see ATTEMPTS_PER_MODEL).
        self._client = LangfuseOpenAI(
            api_key=self.api_key,
            base_url=base_url,
            max_retries=0,
        )
        # Streaming runs on the async client so chunk reads don't block the
        # event loop; everything else still uses the sync client.
        self._async_client = LangfuseAsyncOpenAI(
            api_key=self.api_key,
            base_url=base_url,
            max_retries=0,
        )
        # Some OpenAI-compatible endpoints reject `file` content blocks.
        # When False, FileContent for PDFs uses text_fallback inline.
        self.supports_pdf_input = supports_pdf_input

    @property
    def client(self) -> openai.OpenAI:
        return self._client

    def generate_content(
        self,
        model: str,
        contents: Union[str, MessageParam],
        system_prompt: Optional[str] = None,
        history: Optional[List[Message]] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
        enable_thinking: bool = True,
        schema: Optional[Dict] = None,
        reasoning_effort: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> LLMResponse:
        # Convert to OpenAI format
        all_messages = self._prepare_openai_messages(
            history=history or [],
            new_message=contents,
            system_prompt=system_prompt or "",
            tool_call_results=tool_call_results,
        )

        tools = (
            [
                self._cast_tool_declaration(func_decl)
                for func_decl in function_declarations
            ]
            if function_declarations
            else None
        )

        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        if tools:
            kwargs["tools"] = tools
            # gpt-5 and gpt-6 reasoning models reject function tools on
            # /v1/chat/completions unless reasoning is off (the alternative is
            # migrating to /v1/responses). Other models don't match the
            # prefix and are unaffected.
            if model.startswith(("gpt-5", "gpt-6")):
                kwargs["reasoning_effort"] = "none"

        # Apply structured output schema if provided
        if schema:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_response",
                    "strict": True,
                    "schema": schema,
                },
            }

        if timeout:
            kwargs["timeout"] = timeout
        response = self.client.chat.completions.create(
            model=model, messages=all_messages, **kwargs
        )

        if not response.choices or not response.choices[0].message:
            raise EmptyResponseError("Empty response from OpenAI API")

        message = response.choices[0].message

        # Extract tool calls from OpenAI response (preserving the ID)
        tool_calls = []
        if message.tool_calls:
            for tool_call in message.tool_calls:
                tool_calls.append(
                    ToolCall(
                        id=tool_call.id,
                        name=tool_call.function.name,
                        args=json.loads(tool_call.function.arguments),
                    )
                )

        if not message.content and not tool_calls:
            raise EmptyResponseError("Empty response from OpenAI API")

        return LLMResponse(
            text=message.content or "",
            model=model,
            provider=LLMProvider.OPENAI,
            tool_calls=tool_calls,
            usage=LLMUsage.from_openai(response.usage),
        )

    async def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Send streaming message to OpenAI"""
        messages = self._prepare_openai_messages(history, message, system_prompt, file)
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort

        # Same tally the Gemini path keeps: a stream that ends having produced
        # no text is a failure, and returning it quietly hands the user a blank
        # message with nothing raised anywhere.
        state = {"saw_text": False}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            state["saw_text"] = False
            attempt_usage.append(None)
            return await self._async_client.chat.completions.create(
                model=model,
                messages=messages,
                stream=True,
                stream_options={"include_usage": True},
                **kwargs,
            )

        def raise_if_no_answer() -> None:
            if not state["saw_text"]:
                raise EmptyResponseError(
                    f"OpenAI stream produced no answer text ({model})"
                )

        async for chunk in stream_with_retry(
            open_stream,
            description=f"openai/{model}",
            on_complete=raise_if_no_answer,
        ):
            if chunk is STREAM_RESTART:
                yield StreamChunk(
                    text="",
                    model=model,
                    provider=LLMProvider.OPENAI,
                    is_restart=True,
                )
                continue

            if chunk.choices and chunk.choices[0].delta.content:
                state["saw_text"] = True
                yield StreamChunk(
                    text=chunk.choices[0].delta.content,
                    model=model,
                    provider=LLMProvider.OPENAI,
                    is_done=chunk.choices[0].finish_reason is not None,
                )
            if chunk.usage:
                attempt_usage[-1] = chunk.usage

        usage = LLMUsage.total(LLMUsage.from_openai(u) for u in attempt_usage)
        if usage is not None:
            yield StreamChunk(
                text="",
                model=model,
                provider=LLMProvider.OPENAI,
                is_done=True,
                usage=usage,
            )

    def _convert_message_content(
        self, content: MessageParam, system_instructions: Optional[str] = None
    ) -> Any:
        """Convert generic message content to OpenAI format"""
        if isinstance(content, str):
            return content

        if isinstance(content, list):
            content_parts = []

            if system_instructions:
                content_parts.append({"type": "system", "text": system_instructions})

            for item in content:
                if isinstance(item, TextContent):
                    content_parts.append({"type": "text", "text": item.text})
                elif isinstance(item, FileContent):
                    if item.mime_type == "application/pdf":
                        if self.supports_pdf_input:
                            base64_data = base64.b64encode(item.data).decode("utf-8")
                            # OpenAI file handling - matches reference format
                            content_parts.append(
                                {
                                    "type": "file",
                                    "file": {
                                        "filename": item.filename or "file.pdf",
                                        "file_data": f"data:application/pdf;base64,{base64_data}",
                                    },
                                }
                            )
                        else:
                            # Text-only OpenAI-compatible provider.
                            # The caller must supply a pre-extracted text
                            # alternative on FileContent.text_fallback.
                            if item.text_fallback is None:
                                raise ValueError(
                                    "FileContent.text_fallback is required when "
                                    "sending a PDF to a provider that does not "
                                    "support native file input. Pass the paper's "
                                    "raw_content as text_fallback."
                                )
                            filename = item.filename or "document.pdf"
                            wrapped = (
                                f'<document filename="{filename}">\n'
                                f"{item.text_fallback}\n"
                                f"</document>"
                            )
                            content_parts.append({"type": "text", "text": wrapped})
                elif isinstance(item, SupplementaryContent):
                    # Format supplementary content with XML tags to clearly delineate it
                    formatted = f"<{item.label}>\n{item.content}\n</{item.label}>"
                    content_parts.append({"type": "text", "text": formatted})
            return content_parts

        return content

    def _prepare_openai_messages(
        self,
        history: List[Message],
        new_message: MessageParam,
        system_prompt: str = "",
        file: FileContent | None = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
    ) -> list[ChatCompletionMessageParam]:
        """Prepare OpenAI messages format including history and new message with front-loading for caching

        For tool calling, the message structure is:
        1. Previous messages (system, history)
        2. Assistant message with tool_calls (reconstructed from tool_call_results)
        3. Tool messages for each result
        4. New user message
        """
        messages: list[ChatCompletionMessageParam] = []

        # Follow with system prompt for caching
        if system_prompt:
            system_msg: ChatCompletionSystemMessageParam = {
                "role": "system",
                "content": system_prompt,
            }
            messages.append(system_msg)

        # Add file content early for caching if present
        if file:
            file_content = self._convert_message_content([file])
            file_msg: ChatCompletionUserMessageParam = {
                "role": "user",
                "content": file_content,
            }
            messages.append(file_msg)

        # Add history
        for hist_msg in history:
            if hist_msg.role == "user":
                user_msg: ChatCompletionUserMessageParam = {
                    "role": "user",
                    "content": str(hist_msg.content),
                }
                messages.append(user_msg)
            elif hist_msg.role == "assistant":
                assistant_msg: ChatCompletionAssistantMessageParam = {
                    "role": "assistant",
                    "content": str(hist_msg.content),
                }
                messages.append(assistant_msg)

        # Add tool call results if present (multi-turn function calling)
        if tool_call_results:
            # First, add an assistant message with the tool calls
            # This reconstructs what the model "said" when it made the tool calls
            # Reassign synthetic, guaranteed-unique ids paired by position with
            # the tool messages below. Some models/providers can recycle a
            # tool_call id across turns, and OpenAI rejects duplicate
            # tool_call.id values in the request, so we don't trust result.id here.
            tool_calls_for_assistant: List[ChatCompletionMessageToolCallParam] = []
            for i, result in enumerate(tool_call_results):
                tool_calls_for_assistant.append(
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": result.name,
                            "arguments": json.dumps(result.args),
                        },
                    }
                )

            assistant_with_tools: ChatCompletionAssistantMessageParam = {
                "role": "assistant",
                "content": None,
                "tool_calls": tool_calls_for_assistant,
            }
            messages.append(assistant_with_tools)

            # Then add tool messages with the results, matching the synthetic
            # ids assigned to the assistant tool_calls above by position.
            for i, result in enumerate(tool_call_results):
                # Serialize result to string for OpenAI
                result_value = result.result
                if isinstance(result_value, (dict, list)):
                    result_str = json.dumps(result_value)
                elif not isinstance(result_value, str):
                    result_str = str(result_value)
                else:
                    result_str = result_value

                tool_msg: ChatCompletionToolMessageParam = {
                    "role": "tool",
                    "tool_call_id": f"call_{i}",
                    "content": result_str,
                }
                messages.append(tool_msg)

        # Handle new message using the generic converter
        converted_content = self._convert_message_content(new_message)

        user_msg: ChatCompletionUserMessageParam = {
            "role": "user",
            "content": converted_content,
        }
        messages.append(user_msg)

        return messages

    def _cast_tool_declaration(
        self, func_decl: Dict[str, Any]
    ) -> ChatCompletionToolParam:
        return {
            "type": "function",
            "function": {
                "name": func_decl["name"],
                "description": func_decl.get("description", ""),
                "parameters": func_decl.get("parameters", {}),
            },
        }


class AnthropicProvider(BaseLLMProvider):
    """Anthropic (Claude) LLM provider implementation.

    Uses the first-party Anthropic Messages API — not the OpenAI-compat endpoint
    — so we get tool use, PDF input, extended thinking, structured outputs, and
    prompt caching.
    """

    # Default max_tokens sized for the SDK HTTP timeout: non-streaming stays
    # under the 10-minute limit; streaming can go much higher.
    DEFAULT_MAX_TOKENS_NONSTREAM = 16000
    DEFAULT_MAX_TOKENS_STREAM = 64000

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise ValueError("ANTHROPIC_API_KEY environment variable is required")

        # The SDK makes one attempt; BaseLLMClient and stream_with_retry make
        # the second (see ATTEMPTS_PER_MODEL).
        self._client = anthropic.Anthropic(api_key=self.api_key, max_retries=0)
        # Streaming runs on the async client so chunk reads don't block the
        # event loop; everything else still uses the sync client.
        self._async_client = anthropic.AsyncAnthropic(
            api_key=self.api_key, max_retries=0
        )

    @property
    def client(self) -> anthropic.Anthropic:
        return self._client

    def generate_content(
        self,
        model: str,
        contents: Union[str, MessageParam],
        system_prompt: Optional[str] = None,
        history: Optional[List[Message]] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
        enable_thinking: bool = False,
        schema: Optional[Dict] = None,
        reasoning_effort: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> LLMResponse:
        params: Dict[str, Any] = {
            "model": model,
            "max_tokens": kwargs.pop("max_tokens", self.DEFAULT_MAX_TOKENS_NONSTREAM),
        }

        # System prompt as a cacheable text block. Marker on the last system
        # block caches tools + system together.
        if system_prompt:
            params["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        params["messages"] = self._prepare_anthropic_messages(
            history=history or [],
            new_message=contents,
            tool_call_results=tool_call_results,
        )

        # Claude models think adaptively by default, and some reject
        # disabling thinking, so with no effort set "off" is low effort.
        # "summarized" makes the thinking text visible (the default is
        # "omitted").
        output_config: Dict[str, Any] = {}
        if enable_thinking:
            params["thinking"] = {"type": "adaptive", "display": "summarized"}
        effort = reasoning_effort or (None if enable_thinking else "low")
        if effort:
            output_config["effort"] = effort

        if function_declarations:
            # Sonnet 5.5 rejects a forced tool_choice, so the model decides
            # whether to call a tool. Callers end their tool loop on a reply
            # without tool calls.
            params["tools"] = [
                self._convert_tool_declaration(fd) for fd in function_declarations
            ]

        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if output_config:
            params["output_config"] = output_config

        params.update(kwargs)
        if timeout:
            params["timeout"] = timeout

        response = self._client.messages.create(**params)

        text_parts: List[str] = []
        thinking_parts: List[str] = []
        tool_calls: List[ToolCall] = []

        for block in response.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                text_parts.append(block.text)
            elif btype == "thinking":
                thinking_text = getattr(block, "thinking", "") or ""
                if thinking_text:
                    thinking_parts.append(thinking_text)
            elif btype == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=block.id,
                        name=block.name,
                        args=tool_arguments(dict(block.input or {})),
                    )
                )

        self._raise_for_refusal(response, model)
        if not text_parts and not tool_calls:
            raise EmptyResponseError("Empty response from Anthropic API")

        return LLMResponse(
            text="".join(text_parts),
            model=model,
            provider=LLMProvider.ANTHROPIC,
            thinking="\n".join(thinking_parts) if thinking_parts else None,
            tool_calls=tool_calls,
            usage=LLMUsage.from_anthropic(response.usage),
        )

    async def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        params: Dict[str, Any] = {
            "model": model,
            "max_tokens": kwargs.pop("max_tokens", self.DEFAULT_MAX_TOKENS_STREAM),
        }
        if reasoning_effort:
            params["output_config"] = {"effort": reasoning_effort}

        if system_prompt:
            params["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        params["messages"] = self._prepare_anthropic_messages(
            history=history,
            new_message=message,
            file=file,
        )

        params.update(kwargs)

        state = {"saw_text": False}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            state["saw_text"] = False
            attempt_usage.append(None)

            async def text_chunks():
                async with self._async_client.messages.stream(**params) as stream:
                    async for text in stream.text_stream:
                        yield text
                    final = await stream.get_final_message()
                    attempt_usage[-1] = final.usage
                    self._raise_for_refusal(final, model)

            return text_chunks()

        def raise_if_no_answer() -> None:
            if not state["saw_text"]:
                raise EmptyResponseError(
                    f"Anthropic stream produced no answer text ({model})"
                )

        async for text in stream_with_retry(
            open_stream,
            description=f"anthropic/{model}",
            on_complete=raise_if_no_answer,
        ):
            if text is STREAM_RESTART:
                yield StreamChunk(
                    text="",
                    model=model,
                    provider=LLMProvider.ANTHROPIC,
                    is_restart=True,
                )
                continue

            if text:
                state["saw_text"] = True

            yield StreamChunk(
                text=text,
                model=model,
                provider=LLMProvider.ANTHROPIC,
                is_done=False,
            )

        usage = LLMUsage.total(LLMUsage.from_anthropic(u) for u in attempt_usage)
        if usage is not None:
            yield StreamChunk(
                text="",
                model=model,
                provider=LLMProvider.ANTHROPIC,
                is_done=True,
                usage=usage,
            )

    @staticmethod
    def _raise_for_refusal(message: Any, model: str) -> None:
        """A refusal is the model's verdict on the request, which another
        draw would most likely repeat, and any text before it is cut short."""
        if getattr(message, "stop_reason", None) == "refusal":
            raise LLMBlockedError(
                f"Anthropic declined to answer ({model}): "
                f"{getattr(message, 'stop_details', None)}",
                reason="REFUSAL",
            )

    def _convert_tool_declaration(self, func_decl: Dict[str, Any]) -> Dict[str, Any]:
        """Convert the generic tool-declaration shape to Anthropic's.

        The generic shape uses OpenAI/Gemini's `parameters` key for the JSON
        schema; Anthropic calls it `input_schema`. Strict tools guarantee the
        input fits it.
        """
        return {
            "name": func_decl["name"],
            "description": func_decl.get("description", ""),
            "input_schema": strict_tool_parameters(func_decl),
            "strict": True,
        }

    def _convert_message_content(self, content: MessageParam) -> Any:
        """Convert generic message content to Anthropic content blocks."""
        if isinstance(content, str):
            return content

        if isinstance(content, list):
            blocks: List[Dict[str, Any]] = []
            for item in content:
                if isinstance(item, TextContent):
                    blocks.append({"type": "text", "text": item.text})
                elif isinstance(item, FileContent):
                    blocks.append(self._file_content_to_block(item))
                elif isinstance(item, SupplementaryContent):
                    formatted = f"<{item.label}>\n{item.content}\n</{item.label}>"
                    blocks.append({"type": "text", "text": formatted})
            return blocks

        return content

    def _file_content_to_block(self, file: FileContent) -> Dict[str, Any]:
        """Wrap FileContent as an Anthropic document or image content block.

        Paper PDFs dominate the prefix and repeat across turns, so caching
        them is the highest-leverage win for this app.
        """
        base64_data = base64.b64encode(file.data).decode("utf-8")
        source = {
            "type": "base64",
            "media_type": file.mime_type,
            "data": base64_data,
        }
        outer_type = "document" if file.mime_type == "application/pdf" else "image"
        return {
            "type": outer_type,
            "source": source,
            "cache_control": {"type": "ephemeral"},
        }

    def _convert_chat_history_to_api_format(
        self, messages: List[Message]
    ) -> List[Dict[str, Any]]:
        """Convert our DB Message rows to Anthropic message dicts."""
        api_format: List[Dict[str, Any]] = []
        for message in messages:
            references = (
                CitationHandler.format_citations(message.references["citations"])  # type: ignore
                if message.references
                else None
            )
            content_text = (
                f"{message.content}\n\n{references}" if references else message.content
            )
            api_format.append(
                {
                    "role": "user" if message.role == "user" else "assistant",
                    "content": str(content_text),
                }
            )
        return api_format

    def _prepare_anthropic_messages(
        self,
        history: List[Message],
        new_message: MessageParam,
        file: FileContent | None = None,
        tool_call_results: Optional[List[ToolCallResult]] = None,
    ) -> List[Dict[str, Any]]:
        """Assemble the messages array.

        Anthropic requires strict user/assistant alternation. To keep the file
        block stable across turns (for prompt caching), we inject it at the
        front of the first user message — either the first history message or,
        if history is empty, the new user message — rather than adding a
        standalone file message + synthetic assistant ack.

        For tool-call round-trips, the assistant's tool_use turn is reconstructed
        from `tool_call_results`, followed by a user turn containing the
        matching tool_result blocks.
        """
        messages: List[Dict[str, Any]] = []

        history_msgs = self._convert_chat_history_to_api_format(history)

        file_block = self._file_content_to_block(file) if file else None

        if file_block and history_msgs and history_msgs[0]["role"] == "user":
            first = history_msgs[0]
            messages.append(
                {
                    "role": "user",
                    "content": [
                        file_block,
                        {"type": "text", "text": str(first["content"])},
                    ],
                }
            )
            messages.extend(history_msgs[1:])
            file_block = None  # consumed
        else:
            messages.extend(history_msgs)

        if tool_call_results:
            assistant_tool_blocks: List[Dict[str, Any]] = []
            for result in tool_call_results:
                assistant_tool_blocks.append(
                    {
                        "type": "tool_use",
                        "id": result.id or "",
                        "name": result.name,
                        "input": result.args,
                    }
                )
            messages.append({"role": "assistant", "content": assistant_tool_blocks})

            tool_result_blocks: List[Dict[str, Any]] = []
            for result in tool_call_results:
                value = result.result
                if isinstance(value, (dict, list)):
                    value = json.dumps(value)
                elif not isinstance(value, str):
                    value = str(value)
                tool_result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": result.id or "",
                        "content": value,
                    }
                )
            messages.append({"role": "user", "content": tool_result_blocks})

        converted = self._convert_message_content(new_message)
        if file_block is not None:
            if isinstance(converted, str):
                new_content: List[Dict[str, Any]] = [
                    file_block,
                    {"type": "text", "text": converted},
                ]
            elif isinstance(converted, list):
                new_content = [file_block, *converted]
            else:
                new_content = [file_block]
            messages.append({"role": "user", "content": new_content})
        else:
            messages.append({"role": "user", "content": converted})

        return messages


PROVIDERS: Dict[LLMProvider, type[BaseLLMProvider]] = {
    LLMProvider.GEMINI: GeminiProvider,
    LLMProvider.OPENAI: OpenAIProvider,
    LLMProvider.ANTHROPIC: AnthropicProvider,
}
