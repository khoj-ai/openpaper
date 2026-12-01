import base64
import itertools
import json
import logging
import os
import warnings
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import (
    Any,
    AsyncIterator,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Union,
)

import anthropic
import openai
from app.database.models import Message
from app.llm.citation_handler import CitationHandler
from app.llm.usage import LLMUsage
from app.llm.utils import (
    STREAM_HEARTBEAT,
    STREAM_RESTART,
    EmptyResponseError,
    LLMBlockedError,
    ResponseFailedError,
    stream_with_retry,
)
from app.schemas.responses import (
    FileContent,
    SupplementaryContent,
    TextContent,
    ToolCall,
    ToolResult,
    ToolTurn,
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
    FunctionResponse,
    FunctionResponseBlob,
    FunctionResponsePart,
    GenerateContentConfig,
    GenerateContentResponse,
    HttpOptions,
    Part,
    PartMediaResolution,
    PartMediaResolutionLevel,
    ThinkingConfig,
    Tool,
    ToolConfig,
)
from langfuse.openai import AsyncOpenAI as LangfuseAsyncOpenAI
from langfuse.openai import OpenAI as LangfuseOpenAI

logger = logging.getLogger(__name__)

# A conversation so far: its messages and, ahead of an answer that viewed or
# looked anything up, the tool turns that led to it.
ChatHistory = Sequence[Union[Message, ToolTurn]]

# Gemini 4 takes the thinking level MAX, which the SDK's ThinkingLevel doesn't
# list. It sends it as given, and warns.
warnings.filterwarnings("ignore", message="MAX is not a valid ThinkingLevel")


class LLMProvider(StrEnum):
    """The providers with a client of their own. Any other provider name is
    served over the OpenAI Responses API (see ResponsesProvider.from_env)."""

    GEMINI = "gemini"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"


class LLMResponse:
    """Standardized response format across all LLM providers"""

    def __init__(
        self,
        text: str,
        model: str,
        provider: str,
        thinking: Optional[str] = None,
        tool_calls: Optional[List[ToolCall]] = None,
        usage: Optional[LLMUsage] = None,
        replay: Any = None,
    ):
        self.text = text
        self.model = model
        self.provider = provider
        self.thinking = thinking
        self.tool_calls = tool_calls or []
        self.usage = usage
        # The response in the provider's own form, for a tool loop to replay
        # to the same model (see ToolTurn).
        self.replay = replay


class StreamChunk:
    """Standardized streaming chunk format across all LLM providers"""

    def __init__(
        self,
        text: str,
        model: str,
        provider: str,
        is_done: bool = False,
        is_restart: bool = False,
        usage: Optional[LLMUsage] = None,
        tool_calls: Optional[List[ToolCall]] = None,
        replay: Any = None,
    ):
        self.text = text
        self.model = model
        self.provider = provider
        self.is_done = is_done
        # Set when the upstream connection dropped and the request was re-sent.
        # Everything streamed before this chunk belongs to the abandoned
        # attempt and must be discarded; a full replacement answer follows.
        self.is_restart = is_restart
        # Set on the empty chunk that closes a completed stream: the usage of
        # every attempt the stream made, as far as the provider reported it,
        # and the tool calls the turn ended on, with its state to replay
        # them to the same model (see LLMResponse).
        self.usage = usage
        self.tool_calls = tool_calls or []
        self.replay = replay


# Whether a model may call the tools it is shown.
ToolChoice = Literal["auto", "none"]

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
        history: Optional[ChatHistory] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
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
            tool_turns: The tool loop so far, replayed after the message. A
                model that answers without calling a tool ends the loop.
            tool_choice: "none" has the model reply without calling any of
                the tools it is still shown, as a loop's last turn does.
                Keeping the declarations keeps the cached prefix.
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
        history: ChatHistory,
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Send a streaming message. With function declarations, the stream
        may end on tool calls instead of an answer, carried by its last chunk,
        as generate_content returns them."""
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


def pdf_detail_from_env() -> str:
    """How finely a provider that offers the choice renders a file's pages
    when the caller doesn't ask: LLM_PDF_DETAIL, low unless set. The text is
    read either way, so high detail only pays for itself when figures must be
    read closely."""
    detail = (os.getenv("LLM_PDF_DETAIL") or "low").strip().lower()
    if detail not in ("low", "high"):
        raise ValueError(f"LLM_PDF_DETAIL must be low or high, not {detail!r}")
    return detail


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
        history: Optional[ChatHistory] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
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

        config = GenerateContentConfig(
            http_options=HttpOptions(timeout=int(timeout * 1000)) if timeout else None
        )

        # Apply structured output schema if provided
        if schema:
            config.response_mime_type = "application/json"
            config.response_json_schema = schema

        self._offer_tools(config, function_declarations, tool_choice)
        config.thinking_config = self._thinking_config(
            reasoning_effort, include_thoughts=enable_thinking
        )

        if system_prompt:
            config.system_instruction = system_prompt

        # Build contents list directly without intermediate conversion
        all_contents = self._prepare_gemini_messages(
            history=history or [],
            new_message=contents,
            tool_turns=tool_turns,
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

        content = response.candidates[0].content if response.candidates else None
        tool_calls = self._tool_calls(content.parts or [] if content else [])

        thinking = get_thought(response)

        return LLMResponse(
            text=response.text or "",
            model=model,
            provider=LLMProvider.GEMINI,
            thinking=thinking,
            tool_calls=tool_calls,
            usage=LLMUsage.from_gemini(response.usage_metadata),
            # Replayed whole: Gemini needs the thought signatures its parts
            # carry to continue from them.
            replay=content,
        )

    @staticmethod
    def _offer_tools(
        config: GenerateContentConfig,
        function_declarations: Optional[List[Dict]],
        tool_choice: ToolChoice,
    ) -> None:
        """Offer the tools, taking their parameters as JSON Schema, as the
        other providers do. The model decides whether to call one, so a tool
        loop ends when it replies without one."""
        if not function_declarations:
            return
        config.tools = [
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
        ]
        config.automatic_function_calling = AutomaticFunctionCallingConfig(disable=True)
        if tool_choice == "none":
            config.tool_config = ToolConfig(
                function_calling_config=FunctionCallingConfig(
                    mode=FunctionCallingConfigMode.NONE
                )
            )

    @staticmethod
    def _tool_calls(parts: Sequence[Part]) -> List[ToolCall]:
        return [
            ToolCall(
                id=part.function_call.id,
                name=part.function_call.name,
                args=dict(part.function_call.args or {}),
            )
            for part in parts
            if part.function_call and part.function_call.name
        ]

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
        history: ChatHistory,
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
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
        self._offer_tools(config, function_declarations, tool_choice)

        # Start with file content for caching if present
        contents = self._prepare_gemini_messages(
            history=history, new_message=message, file=file, tool_turns=tool_turns
        )

        # `chunk.text` skips thought parts and function-call parts, so a stream
        # can run to completion and hand the caller nothing at all. Without
        # this tally the caller cannot tell that apart from a model that
        # answered with silence, and the user gets a blank message with no
        # error raised anywhere. The parts are kept whole, thought signatures
        # and all, to replay a turn that ends on tool calls.
        state: Dict[str, Any] = {"saw_text": False, "finish_reason": None, "parts": []}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            # A retry re-opens the stream, so the previous attempt's text and
            # finish reason stop counting.
            state.update(saw_text=False, finish_reason=None, parts=[])
            attempt_usage.append(None)
            return await self.client.aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
                **kwargs,
            )

        def raise_if_no_answer() -> None:
            # A block that cut the answer off midway leaves it unfinished.
            if state["finish_reason"] in BLOCKED_FINISH_REASONS or not (
                state["saw_text"] or self._tool_calls(state["parts"])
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
                content = getattr(candidate, "content", None)
                if content:
                    state["parts"].extend(content.parts or [])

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
        tool_calls = self._tool_calls(state["parts"])
        if usage is not None or tool_calls:
            yield StreamChunk(
                text="",
                model=model,
                provider=LLMProvider.GEMINI,
                is_done=True,
                usage=usage,
                tool_calls=tool_calls,
                replay=(
                    Content(role="model", parts=state["parts"]) if tool_calls else None
                ),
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
        history: ChatHistory,
        new_message: MessageParam,
        file: FileContent | None = None,
        tool_turns: Optional[List[ToolTurn]] = None,
    ) -> ContentListUnion:
        """The file, the history, the new message, then each tool turn. The
        file leads so the longest stable prefix is cached."""
        messages: List[Content] = []

        if file:
            messages.append(self._convert_message_content([file]))
        messages.extend(self._convert_chat_history_to_api_format(history))
        messages.append(self._convert_message_content(new_message))

        for turn in tool_turns or []:
            messages.extend(self._tool_turn_contents(turn))

        return messages  # type: ignore

    def _tool_turn_contents(self, turn: ToolTurn) -> List[Content]:
        """The model's content, and a user turn answering each of its calls."""
        own = turn.replay is not None
        return [
            turn.replay if own else self._model_turn(turn),
            Content(
                role="user",
                parts=[
                    self._function_response(call.id if own else None, call.name, result)
                    for call, result in zip(turn.calls, turn.results)
                ],
            ),
        ]

    @staticmethod
    def _function_response(id: Optional[str], name: str, result: ToolResult) -> Part:
        """A call's result, its images attached to it as parts in order."""
        if isinstance(result, str):
            text, images = result, []
        else:
            text = "\n".join(p.text for p in result if isinstance(p, TextContent))
            images = [p for p in result if isinstance(p, FileContent)]
        return Part(
            function_response=FunctionResponse(
                id=id,
                name=name,
                response={"result": text},
                parts=[
                    FunctionResponsePart(
                        inline_data=FunctionResponseBlob(
                            mime_type=image.mime_type, data=image.data
                        ),
                        media_resolution=GeminiProvider._media_resolution(image),
                    )
                    for image in images
                ]
                or None,
            )
        )

    @staticmethod
    def _media_resolution(file: FileContent) -> Optional[PartMediaResolution]:
        """High resolution for an image the caller needs read closely."""
        if file.detail == "high" and file.mime_type.startswith("image/"):
            return PartMediaResolution(
                level=PartMediaResolutionLevel.MEDIA_RESOLUTION_HIGH
            )
        return None

    @staticmethod
    def _model_turn(turn: ToolTurn) -> Content:
        """Another model's turn, as Gemini would have made it. Gemini 3 takes
        a function call only with a thought signature, and the docs prescribe
        this sentinel for a call it did not make."""
        parts = [Part.from_text(text=turn.text)] if turn.text else []
        for call in turn.calls:
            part = Part.from_function_call(name=call.name, args=call.args)
            part.thought_signature = b"context_engineering_is_the_way_to_go"
            parts.append(part)
        return Content(role="model", parts=parts)

    def _convert_chat_history_to_api_format(
        self,
        messages: ChatHistory,
    ) -> list[Content]:
        """
        Convert chat history to Chat API format
        """
        api_format = []
        for message in messages:
            if isinstance(message, ToolTurn):
                api_format.extend(self._tool_turn_contents(message))
                continue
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
                    part = Part.from_bytes(data=item.data, mime_type=item.mime_type)
                    part.media_resolution = self._media_resolution(item)
                    parts.append(part)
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


class ResponsesProvider(BaseLLMProvider):
    """A provider served over the OpenAI Responses API.

    Requests are stateless (`store=False`). In a tool loop, the reasoning a
    model turn produced comes back encrypted and is replayed in place, so a
    reasoning model keeps its chain of thought across tool calls without the
    provider holding any state:

        file, history, question
        reasoning (turn 1)  call a  call b  output a  output b
        reasoning (turn 2)  call c          output c

    With `cache_breakpoints`, requests mark the prefix the next request shares
    for the provider's prompt cache: the system prompt, sent as the first
    input item because newer models do not cache `instructions`, the paper,
    and the last user message of the history. Left to their implicit
    breakpoint, those models cache nothing a later request reuses.
    """

    def __init__(
        self,
        provider: str,
        api_key: str,
        base_url: Optional[str] = None,
        supports_pdf_input: bool = True,
        cache_breakpoints: bool = False,
    ):
        self.provider = provider
        self.cache_breakpoints = cache_breakpoints
        # The SDK makes one attempt; BaseLLMClient and stream_with_retry make
        # the second (see ATTEMPTS_PER_MODEL).
        self._client = LangfuseOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        # Streaming runs on the async client so chunk reads don't block the
        # event loop; everything else still uses the sync client.
        self._async_client = LangfuseAsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        # Some endpoints reject `input_file` parts. When False, FileContent for
        # PDFs uses text_fallback inline.
        self.supports_pdf_input = supports_pdf_input
        self.pdf_detail = pdf_detail_from_env()

    @classmethod
    def from_env(cls, provider: str) -> "ResponsesProvider":
        """A provider served from `<NAME>_BASE_URL`, authenticated with
        `<NAME>_API_KEY`."""
        prefix = provider.upper()
        base_url = os.getenv(f"{prefix}_BASE_URL")
        if not base_url:
            raise ValueError(
                f"{prefix}_BASE_URL is required to serve {provider!r} models "
                "over the OpenAI Responses API"
            )
        api_key = os.getenv(f"{prefix}_API_KEY")
        if not api_key:
            raise ValueError(f"{prefix}_API_KEY is required for {base_url}")
        return cls(provider, api_key, base_url)

    @property
    def client(self) -> openai.OpenAI:
        return self._client

    def _params(
        self,
        model: str,
        input: List[Dict[str, Any]],
        system_prompt: Optional[str],
        reasoning_effort: Optional[str],
        enable_thinking: bool = False,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"model": model, "input": input, "store": False}
        if system_prompt and self.cache_breakpoints:
            system = {"type": "input_text", "text": system_prompt}
            params["input"] = [
                {"role": "developer", "content": [self._cached(system)]},
                *input,
            ]
        elif system_prompt:
            params["instructions"] = system_prompt
        reasoning: Dict[str, Any] = {}
        if reasoning_effort:
            reasoning["effort"] = reasoning_effort
        if enable_thinking:
            reasoning["summary"] = "auto"
        if reasoning:
            params["reasoning"] = reasoning
        return params

    def generate_content(
        self,
        model: str,
        contents: Union[str, MessageParam],
        system_prompt: Optional[str] = None,
        history: Optional[ChatHistory] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
        enable_thinking: bool = False,
        schema: Optional[Dict] = None,
        reasoning_effort: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> LLMResponse:
        params = self._params(
            model,
            self._prepare_input(
                history=history or [],
                new_message=contents,
                tool_turns=tool_turns,
            ),
            system_prompt,
            reasoning_effort,
            enable_thinking,
        )
        self._offer_tools(params, function_declarations, tool_choice)
        if schema:
            params["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "structured_response",
                    "strict": True,
                    "schema": schema,
                }
            }
        params.update(kwargs)

        if timeout:
            params["timeout"] = timeout
        try:
            response = self.client.responses.create(**params)
        except openai.APIStatusError as e:
            self._raise_if_refused(e, model)
            raise

        output = response.output or []
        thinking = [
            part.text
            for item in output
            if item.type == "reasoning"
            for part in item.summary or []
        ]
        tool_calls = self._tool_calls(output, model)

        text = response.output_text or ""
        self._raise_for_block(response, model)
        if not text and not tool_calls:
            self._raise_for_no_answer(response, model)

        return LLMResponse(
            text=text,
            model=model,
            provider=self.provider,
            thinking="\n".join(thinking) or None,
            tool_calls=tool_calls,
            usage=LLMUsage.from_responses(response.usage),
            replay=self._replay(output),
        )

    def _offer_tools(
        self,
        params: Dict[str, Any],
        function_declarations: Optional[List[Dict]],
        tool_choice: ToolChoice,
    ) -> None:
        if function_declarations:
            params["tools"] = [self._tool(fd) for fd in function_declarations]
            params["tool_choice"] = tool_choice
            params["include"] = ["reasoning.encrypted_content"]

    def _tool_calls(self, output: Sequence[Any], model: str) -> List[ToolCall]:
        return [
            ToolCall(
                id=item.call_id,
                name=item.name,
                args=self._call_arguments(item, model),
            )
            for item in output
            if item.type == "function_call"
        ]

    @staticmethod
    def _replay(output: Sequence[Any]) -> Optional[List[Dict[str, Any]]]:
        """A turn's reasoning, replayed ahead of its calls."""
        return [
            item.model_dump(exclude_none=True)
            for item in output
            if item.type == "reasoning"
        ] or None

    def _call_arguments(self, call: Any, model: str) -> Dict[str, Any]:
        """A function call's arguments. Arguments that are not a JSON object
        make a malformed call, which a fresh draw usually clears, as it does
        Gemini's MALFORMED_FUNCTION_CALL."""
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            args = None
        if not isinstance(args, dict):
            raise LLMBlockedError(
                f"{self.provider} made a malformed call to {call.name} ({model}): "
                f"{(call.arguments or '')[:200]!r}",
                reason="MALFORMED_FUNCTION_CALL",
            )
        return tool_arguments(args)

    def _raise_for_block(self, response: Any, model: str) -> None:
        """Raise for a response the provider failed or the model declined,
        even one cut off after some text: what came before is unfinished."""
        if getattr(response, "error", None):
            self._raise_for_failure(response.error, model)
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        refused = any(
            getattr(part, "type", None) == "refusal"
            for item in getattr(response, "output", None) or []
            if item.type == "message"
            for part in item.content or []
        )
        if reason == "content_filter" or refused:
            raise LLMBlockedError(
                f"{self.provider} declined to answer ({model}): "
                f"status={getattr(response, 'status', None)}, reason={reason}",
                reason="CONTENT_FILTER" if reason == "content_filter" else "REFUSAL",
            )

    def _raise_for_no_answer(self, response: Any, model: str) -> None:
        # Out of output budget, or done with nothing to show: another draw may
        # answer.
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        raise EmptyResponseError(
            f"Empty response from {self.provider} ({model}): "
            f"status={getattr(response, 'status', None)}, reason={reason}"
        )

    # Error codes of a request the provider refuses rather than fails, as a 4xx
    # or in the response body: the prompt tripped moderation, or the account is
    # barred from the model. Either is a block, so the next model gets it.
    REFUSED_REQUEST_CODES = {
        "content_policy_violation": "CONTENT_FILTER",
        "invalid_prompt": "INVALID_PROMPT",
        "user_blocked": "ACCOUNT_BLOCKED",
    }

    def _raise_if_refused(self, error: openai.APIStatusError, model: str) -> None:
        reason = self.REFUSED_REQUEST_CODES.get(error.code or "")
        if reason:
            raise LLMBlockedError(
                f"{self.provider} refused the request ({model}): "
                f"{error.status_code} {error.code}: {error.message}",
                reason=reason,
            ) from error

    def _raise_for_failure(self, error: Any, model: str) -> None:
        code = getattr(error, "code", None)
        message = (
            f"{self.provider} failed the response ({model}): "
            f"{code}: {getattr(error, 'message', error)}"
        )
        if code in self.REFUSED_REQUEST_CODES:
            raise LLMBlockedError(message, reason=self.REFUSED_REQUEST_CODES[code])
        raise ResponseFailedError(message)

    async def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: ChatHistory,
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        params = self._params(
            model,
            self._prepare_input(history, message, file=file, tool_turns=tool_turns),
            system_prompt,
            reasoning_effort,
        )
        self._offer_tools(params, function_declarations, tool_choice)
        params.update(kwargs)

        # Same tally the Gemini path keeps: a stream that ends having produced
        # no text, nor tool calls, is a failure, and returning it quietly hands
        # the user a blank message with nothing raised anywhere.
        state: Dict[str, Any] = {"saw_text": False, "output": []}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            state.update(saw_text=False, output=[])
            attempt_usage.append(None)
            try:
                stream = await self._async_client.responses.create(
                    **params, stream=True
                )
            except openai.APIStatusError as e:
                self._raise_if_refused(e, model)
                raise

            # Failures are raised from within the stream, so stream_with_retry
            # re-sends the request as it would after a dropped connection.
            # The connection is released however the attempt ends: answered,
            # failed, or abandoned by its reader.
            async def text_deltas() -> AsyncIterator[Any]:
                try:
                    async for event in stream:
                        if event.type == "response.output_text.delta":
                            if event.delta:
                                state["saw_text"] = True
                                yield event.delta
                        elif event.type in (
                            "response.completed",
                            "response.incomplete",
                            "response.failed",
                        ):
                            attempt_usage[-1] = event.response.usage
                            self._raise_for_block(event.response, model)
                            state["output"] = event.response.output or []
                            if not state["saw_text"] and not self._tool_calls(
                                state["output"], model
                            ):
                                self._raise_for_no_answer(event.response, model)
                        elif event.type == "error":
                            self._raise_for_failure(event, model)
                        else:
                            # A reasoning model streams its reasoning items, and
                            # nothing else, for as long as it thinks.
                            yield STREAM_HEARTBEAT
                finally:
                    await stream.close()

            return text_deltas()

        def raise_if_no_answer() -> None:
            if not state["saw_text"] and not self._tool_calls(state["output"], model):
                raise EmptyResponseError(
                    f"{self.provider} stream produced no answer text ({model})"
                )

        async for text in stream_with_retry(
            open_stream,
            description=f"{self.provider}/{model}",
            on_complete=raise_if_no_answer,
        ):
            if text is STREAM_RESTART:
                yield StreamChunk(
                    text="", model=model, provider=self.provider, is_restart=True
                )
                continue
            yield StreamChunk(text=text, model=model, provider=self.provider)

        usage = LLMUsage.total(LLMUsage.from_responses(u) for u in attempt_usage)
        tool_calls = self._tool_calls(state["output"], model)
        if usage is not None or tool_calls:
            yield StreamChunk(
                text="",
                model=model,
                provider=self.provider,
                is_done=True,
                usage=usage,
                tool_calls=tool_calls,
                replay=self._replay(state["output"]),
            )

    @staticmethod
    def _tool(declaration: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": declaration["name"],
            "description": declaration.get("description", ""),
            "parameters": strict_tool_parameters(declaration),
            "strict": True,
        }

    def _convert_message_content(self, content: MessageParam) -> Any:
        """Convert generic message content to Responses API input parts"""
        if isinstance(content, str):
            return content

        parts: List[Dict[str, Any]] = []
        for item in content:
            if isinstance(item, TextContent):
                parts.append({"type": "input_text", "text": item.text})
            elif isinstance(item, FileContent):
                parts.append(self._file_part(item))
            elif isinstance(item, SupplementaryContent):
                # Format supplementary content with XML tags to clearly delineate it
                formatted = f"<{item.label}>\n{item.content}\n</{item.label}>"
                parts.append({"type": "input_text", "text": formatted})
        return parts

    def _file_part(self, file: FileContent) -> Dict[str, Any]:
        data_url = (
            f"data:{file.mime_type};base64,{base64.b64encode(file.data).decode()}"
        )
        detail = file.detail or self.pdf_detail
        if file.mime_type.startswith("image/"):
            return {"type": "input_image", "image_url": data_url, "detail": detail}
        if not self.supports_pdf_input:
            # Text-only endpoint. The caller must supply a pre-extracted text
            # alternative on FileContent.text_fallback.
            if file.text_fallback is None:
                raise ValueError(
                    "FileContent.text_fallback is required when sending a PDF "
                    "to a provider that does not support native file input. "
                    "Pass the paper's raw_content as text_fallback."
                )
            filename = file.filename or "document.pdf"
            return {
                "type": "input_text",
                "text": f'<document filename="{filename}">\n{file.text_fallback}\n</document>',
            }
        return {
            "type": "input_file",
            "filename": file.filename or "file.pdf",
            "file_data": data_url,
            "detail": detail,
        }

    def _cached(self, part: Dict[str, Any]) -> Dict[str, Any]:
        """The part, marked as the end of a prefix to cache if the provider
        takes breakpoints."""
        if not self.cache_breakpoints:
            return part
        return {**part, "prompt_cache_breakpoint": {"mode": "explicit"}}

    def _prepare_input(
        self,
        history: ChatHistory,
        new_message: MessageParam,
        file: FileContent | None = None,
        tool_turns: Optional[List[ToolTurn]] = None,
    ) -> List[Dict[str, Any]]:
        """Assemble the input items, front-loading the file for caching.

        The new message precedes the tool loop, so each turn's reasoning,
        calls and outputs are the last items the model sees and its reasoning
        carries through to the next call.
        """
        items: List[Dict[str, Any]] = []

        if file:
            items.append(
                {"role": "user", "content": [self._cached(self._file_part(file))]}
            )

        # Call ids are numbered across the request: some models recycle a call
        # id across turns, and duplicate ids in one request are rejected.
        call_ids = (f"call_{n}" for n in itertools.count())
        turns = [
            m
            for m in history
            if isinstance(m, ToolTurn) or m.role in ("user", "assistant")
        ]
        last_user = max(
            (
                i
                for i, m in enumerate(turns)
                if not isinstance(m, ToolTurn) and m.role == "user"
            ),
            default=None,
        )
        for i, hist_msg in enumerate(turns):
            if isinstance(hist_msg, ToolTurn):
                items.extend(self._tool_turn_items(hist_msg, call_ids))
            elif i == last_user and self.cache_breakpoints:
                text = {"type": "input_text", "text": str(hist_msg.content)}
                items.append({"role": "user", "content": [self._cached(text)]})
            else:
                items.append(
                    {"role": str(hist_msg.role), "content": str(hist_msg.content)}
                )

        items.append(
            {"role": "user", "content": self._convert_message_content(new_message)}
        )

        for turn in tool_turns or []:
            items.extend(self._tool_turn_items(turn, call_ids))

        return items

    def _tool_turn_items(
        self, turn: ToolTurn, call_ids: Iterator[str]
    ) -> List[Dict[str, Any]]:
        """The turn's reasoning, text and calls, then each call's output."""
        ids = [next(call_ids) for _ in turn.calls]
        return [
            *(turn.replay or []),
            *([{"role": "assistant", "content": turn.text}] if turn.text else []),
            *(
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": call.name,
                    "arguments": json.dumps(call.args),
                }
                for call_id, call in zip(ids, turn.calls)
            ),
            *(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": (
                        result
                        if isinstance(result, str)
                        else self._convert_message_content(result)
                    ),
                }
                for call_id, result in zip(ids, turn.results)
            ),
        ]


class OpenAIProvider(ResponsesProvider):
    """OpenAI, over the Responses API"""

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        api_key = api_key or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OPENAI_API_KEY environment variable is required")
        super().__init__(LLMProvider.OPENAI, api_key, base_url, cache_breakpoints=True)


# Claude caches a prompt up to each breakpoint, at most four per request: the
# system prompt, a paper, the history and, in a tool loop, everything sent.
CACHE_BREAKPOINT = {"type": "ephemeral"}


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
        history: Optional[ChatHistory] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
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
                    "cache_control": CACHE_BREAKPOINT,
                }
            ]

        params["messages"] = self._prepare_anthropic_messages(
            history=history or [],
            new_message=contents,
            tool_turns=tool_turns,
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

        self._offer_tools(params, function_declarations, tool_choice)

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
        for block in response.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                text_parts.append(block.text)
            elif btype == "thinking":
                thinking_text = getattr(block, "thinking", "") or ""
                if thinking_text:
                    thinking_parts.append(thinking_text)
        tool_calls = self._tool_calls(response.content)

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
            replay=self._replay(response.content),
        )

    async def send_message_stream(
        self,
        model: str,
        message: MessageParam,
        history: ChatHistory,
        system_prompt: str,
        file: FileContent | None = None,
        reasoning_effort: Optional[str] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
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
                    "cache_control": CACHE_BREAKPOINT,
                }
            ]

        params["messages"] = self._prepare_anthropic_messages(
            history=history,
            new_message=message,
            file=file,
            tool_turns=tool_turns,
        )
        self._offer_tools(params, function_declarations, tool_choice)

        params.update(kwargs)

        state: Dict[str, Any] = {"saw_text": False, "content": []}
        # The usage each attempt last reported. A retry re-sends the request,
        # and the attempt it replaces was billed all the same.
        attempt_usage: List[Any] = []

        async def open_stream():
            state.update(saw_text=False, content=[])
            attempt_usage.append(None)

            async def text_chunks():
                async with self._async_client.messages.stream(**params) as stream:
                    async for text in stream.text_stream:
                        yield text
                    final = await stream.get_final_message()
                    attempt_usage[-1] = final.usage
                    self._raise_for_refusal(final, model)
                    state["content"] = final.content

            return text_chunks()

        def raise_if_no_answer() -> None:
            if not state["saw_text"] and not self._tool_calls(state["content"]):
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
        tool_calls = self._tool_calls(state["content"])
        if usage is not None or tool_calls:
            yield StreamChunk(
                text="",
                model=model,
                provider=LLMProvider.ANTHROPIC,
                is_done=True,
                usage=usage,
                tool_calls=tool_calls,
                replay=self._replay(state["content"]) if tool_calls else None,
            )

    def _offer_tools(
        self,
        params: Dict[str, Any],
        function_declarations: Optional[List[Dict]],
        tool_choice: ToolChoice,
    ) -> None:
        """Newer Claude models reject a forced tool_choice, so the model
        decides whether to call a tool, unless it may not call any. Callers
        end their tool loop on a reply without tool calls."""
        if not function_declarations:
            return
        params["tools"] = [
            self._convert_tool_declaration(fd) for fd in function_declarations
        ]
        params["tool_choice"] = {"type": tool_choice}
        # A tool loop's next request is this one with a turn appended, so
        # caching all of it lets that request read it back.
        params["cache_control"] = CACHE_BREAKPOINT

    @staticmethod
    def _tool_calls(content: Sequence[Any]) -> List[ToolCall]:
        return [
            ToolCall(
                id=block.id,
                name=block.name,
                args=tool_arguments(dict(block.input or {})),
            )
            for block in content
            if getattr(block, "type", None) == "tool_use"
        ]

    @staticmethod
    def _replay(content: Sequence[Any]) -> List[Dict[str, Any]]:
        """The turn verbatim: Claude continues from its signed thinking blocks
        only while the conversation before them is unchanged, which a tool
        loop that only appends keeps true."""
        return [block.model_dump(exclude_none=True) for block in content]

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

        Paper PDFs dominate the prefix and repeat across turns, so a PDF is a
        cache breakpoint; images, such as pages a tool showed, are not, as
        Claude allows only four.
        """
        base64_data = base64.b64encode(file.data).decode("utf-8")
        source = {
            "type": "base64",
            "media_type": file.mime_type,
            "data": base64_data,
        }
        if file.mime_type == "application/pdf":
            return {
                "type": "document",
                "source": source,
                "cache_control": CACHE_BREAKPOINT,
            }
        return {"type": "image", "source": source}

    def _convert_chat_history_to_api_format(
        self, messages: ChatHistory, call_ids: Iterator[str]
    ) -> List[Dict[str, Any]]:
        """Convert our DB Message rows to Anthropic message dicts."""
        api_format: List[Dict[str, Any]] = []
        for message in messages:
            if isinstance(message, ToolTurn):
                api_format.extend(self._tool_turn_messages(message, call_ids))
                continue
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

    @staticmethod
    def _cache_through(message: Dict[str, Any]) -> None:
        """Make the end of a message a cache breakpoint."""
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        message["content"] = [
            *content[:-1],
            {**content[-1], "cache_control": CACHE_BREAKPOINT},
        ]

    def _prepare_anthropic_messages(
        self,
        history: ChatHistory,
        new_message: MessageParam,
        file: FileContent | None = None,
        tool_turns: Optional[List[ToolTurn]] = None,
    ) -> List[Dict[str, Any]]:
        """Assemble the messages array: the history, the new message, then
        each tool turn, as the assistant's content and a user turn holding a
        result for each of its calls.

        To keep the file block stable across turns (for prompt caching), it
        goes at the front of the first user message — either the first history
        message or, if history is empty, the new user message — rather than in
        a standalone file message with a synthetic assistant ack.
        """
        messages: List[Dict[str, Any]] = []
        # Another model's calls get ids unique across the request, as Claude's
        # own are.
        call_ids = (f"toolu_{n}" for n in itertools.count())

        history_msgs = self._convert_chat_history_to_api_format(history, call_ids)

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
        # The history is all the next turn of the conversation will share
        # with this request, so it is cached apart from the new message.
        if messages:
            self._cache_through(messages[-1])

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

        for turn in tool_turns or []:
            messages.extend(self._tool_turn_messages(turn, call_ids))

        return messages

    def _tool_turn_messages(
        self, turn: ToolTurn, call_ids: Iterator[str]
    ) -> List[Dict[str, Any]]:
        """The turn as the assistant's content, and a user turn holding a
        result for each of its calls."""
        if turn.replay is not None:
            content = turn.replay
            ids = [block["id"] for block in content if block["type"] == "tool_use"]
        else:
            ids = [next(call_ids) for _ in turn.calls]
            content = [
                *([{"type": "text", "text": turn.text}] if turn.text else []),
                *(
                    {
                        "type": "tool_use",
                        "id": id,
                        "name": call.name,
                        "input": call.args,
                    }
                    for id, call in zip(ids, turn.calls)
                ),
            ]
        return [
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": id,
                        "content": (
                            result
                            if isinstance(result, str)
                            else self._convert_message_content(result)
                        ),
                    }
                    for id, result in zip(ids, turn.results)
                ],
            },
        ]


NATIVE_PROVIDERS: Dict[str, type[BaseLLMProvider]] = {
    LLMProvider.GEMINI: GeminiProvider,
    LLMProvider.OPENAI: OpenAIProvider,
    LLMProvider.ANTHROPIC: AnthropicProvider,
}


def make_provider(name: str) -> BaseLLMProvider:
    native = NATIVE_PROVIDERS.get(name)
    return native() if native else ResponsesProvider.from_env(name)
