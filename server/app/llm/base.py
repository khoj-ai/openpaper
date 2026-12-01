import logging
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Union

from app.database.models import Message
from app.database.telemetry import track_event
from app.llm.model_config import (
    ModelEntry,
    ModelType,
    ReasoningEffort,
    model_chains_from_env,
)
from app.llm.provider import (
    BaseLLMProvider,
    FileContent,
    LLMResponse,
    MessageParam,
    StreamChunk,
    ToolChoice,
    ToolTurn,
    make_provider,
    strict_json_schema,
)
from app.llm.usage import LLMUsage, current_usage_meter
from app.llm.utils import (
    ATTEMPTS_PER_MODEL,
    another_model_may_answer,
    is_provider_outage,
    retry_delay,
)
from langfuse import get_client, observe
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# How long one non-streamed call may take before it counts as hung, by role.
# Far longer than its answers take, so a timeout fails over a call that hung
# rather than one that is slow. Answer streams time out when idle instead (see
# stream_with_retry).
CALL_TIMEOUT_SECONDS = {
    ModelType.DEFAULT: 120,
    ModelType.FAST: 60,
    ModelType.PAPER: 120,
}


class BaseLLMClient:
    """Unified LLM client that runs each call on its role's models, falling
    back down the list when one fails outright."""

    def __init__(self, models: Optional[Dict[ModelType, List[ModelEntry]]] = None):
        self.models = models if models is not None else model_chains_from_env()
        # Only the providers some role runs on are set up. Each needs its API
        # key, and one served over the Responses API its base URL too.
        self._providers: Dict[str, BaseLLMProvider] = {}
        for chain in self.models.values():
            for entry in chain:
                if entry.provider not in self._providers:
                    self._providers[entry.provider] = make_provider(entry.provider)

    def configured_models(self) -> Dict[str, List[Dict[str, Optional[str]]]]:
        """The models each role runs on, in fallback order."""
        return {
            model_type.value: [entry.as_dict() for entry in chain]
            for model_type, chain in self.models.items()
        }

    @observe(
        name="generate-content",
        as_type="span",
        capture_input=False,
        capture_output=False,
    )
    def generate_content(
        self,
        contents: Any,
        system_prompt: Optional[str] = None,
        history: Optional[List[Message]] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
        model_type: ModelType = ModelType.DEFAULT,
        enable_thinking: bool = True,
        schema: Optional[Union[Dict, type[BaseModel]]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
        **kwargs,
    ) -> LLMResponse:
        """Generate content on the role's first model.

        A failure another draw could clear (see is_provider_outage) gets one
        more attempt on the same model, then the same request goes to the
        role's next model, as send_message_stream does. A block goes to the
        next model at once (see another_model_may_answer). A failure no other
        attempt could fix is raised as-is.

        Args:
            schema: Optional structured-output schema — a JSON schema dict, or a
                pydantic model class. When provided, the LLM response will be
                constrained to match this schema via the provider's native
                structured output support.
            reasoning_effort: Overrides each model's configured effort for
                this call, e.g. "low" for one as light as naming a
                conversation. "low" is a level every provider takes.
        """
        chain = self.models[model_type]
        for i, entry in enumerate(chain):
            fallback = chain[i + 1] if i + 1 < len(chain) else None
            for attempt in range(ATTEMPTS_PER_MODEL):
                try:
                    return self._generate_with(
                        entry,
                        contents,
                        system_prompt=system_prompt,
                        history=history,
                        function_declarations=function_declarations,
                        tool_turns=tool_turns,
                        tool_choice=tool_choice,
                        model_type=model_type,
                        enable_thinking=enable_thinking,
                        schema=schema,
                        reasoning_effort=reasoning_effort or entry.reasoning_effort,
                        **kwargs,
                    )
                except Exception as e:
                    retry = attempt + 1 < ATTEMPTS_PER_MODEL and is_provider_outage(e)
                    if not retry and not (fallback and another_model_may_answer(e)):
                        logger.error(
                            f"Error generating content with {entry}: {e}",
                            exc_info=True,
                        )
                        raise
                    if retry:
                        logger.warning(
                            f"{entry} failed ({type(e).__name__}: "
                            f"{str(e)[:120]}); trying it once more"
                        )
                        time.sleep(retry_delay(attempt))
                    elif fallback is not None:
                        self._log_fallback(
                            "llm_generate_fallback", entry, fallback, e, model_type
                        )
                        break
        raise ValueError(f"No models configured for the {model_type.value} role")

    def _generate_with(
        self,
        entry: ModelEntry,
        contents: Any,
        system_prompt: Optional[str],
        history: Optional[List[Message]],
        function_declarations: Optional[List[Dict]],
        tool_turns: Optional[List[ToolTurn]],
        tool_choice: ToolChoice,
        model_type: ModelType,
        enable_thinking: bool,
        schema: Optional[Union[Dict, type[BaseModel]]],
        reasoning_effort: Optional[ReasoningEffort],
        **kwargs,
    ) -> LLMResponse:
        """One model's attempt at generate_content."""
        start_time = time.time()
        provider, model = entry.provider, entry.model

        # Every provider takes the schema as a JSON schema dict in strict form.
        if schema is not None:
            if not isinstance(schema, dict):
                schema = schema.model_json_schema()
            schema = strict_json_schema(schema)
        tool_turns = self._readable_by(entry, tool_turns)
        langfuse = get_client()
        langfuse.update_current_span(
            input={
                "contents": contents,
                "system_prompt": system_prompt,
                "history_length": len(history or []),
                "tool_turn_count": len(tool_turns or []),
            },
            metadata={
                "provider": provider,
                "model": model,
                "model_type": model_type.value,
                "reasoning_effort": reasoning_effort,
            },
        )

        try:
            response = self._providers[provider].generate_content(
                model,
                contents,
                system_prompt=system_prompt,
                function_declarations=function_declarations,
                tool_turns=tool_turns,
                tool_choice=tool_choice,
                history=history,
                enable_thinking=enable_thinking,
                schema=schema,
                reasoning_effort=reasoning_effort,
                timeout=CALL_TIMEOUT_SECONDS[model_type],
                **kwargs,
            )

            end_time = time.time()
            duration_ms = (end_time - start_time) * 1000

            meter = current_usage_meter()
            if meter is not None:
                meter.add_call(response.usage)

            track_event(
                "llm_generate_content",
                {
                    "model": model,
                    "provider": provider,
                    "model_type": model_type.value,
                    "reasoning_effort": reasoning_effort,
                    "duration_ms": duration_ms,
                    "has_function_declarations": function_declarations is not None,
                    "enable_thinking": enable_thinking,
                    **(response.usage or LLMUsage()).as_properties(),
                },
            )

            logger.info(f"Generated content using {entry} in {duration_ms:.2f}ms")

            langfuse.update_current_span(
                output={
                    "text": response.text,
                    "tool_call_count": len(response.tool_calls),
                }
            )

            return response
        except Exception as e:
            end_time = time.time()
            duration_ms = (end_time - start_time) * 1000

            # Track failures too
            track_event(
                "llm_generate_content_error",
                {
                    "model": model,
                    "provider": provider,
                    "model_type": model_type.value,
                    "reasoning_effort": reasoning_effort,
                    "duration_ms": duration_ms,
                    "error": str(e),
                },
            )
            raise

    async def send_message_stream(
        self,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None = None,
        model_type: ModelType = ModelType.DEFAULT,
        reasoning_effort: Optional[ReasoningEffort] = None,
        function_declarations: Optional[List[Dict]] = None,
        tool_turns: Optional[List[ToolTurn]] = None,
        tool_choice: ToolChoice = "auto",
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Send a message and stream the response from the role's first model.

        Iterate with `async for`. A chunk with `is_restart` set means the
        answer streamed so far has been abandoned and a complete replacement
        follows: either the provider re-sent a dropped request, or the model
        failed outright or declined, and the same request went to the role's
        next model. A failure another model cannot fix — a malformed request,
        a bug — is raised as-is (see another_model_may_answer).
        `reasoning_effort` overrides each model's configured effort, as in
        generate_content. With function declarations, the stream may end on
        tool calls rather than an answer, on its last chunk, and tool turns
        replay a tool loop, as in generate_content.
        """
        chain = self.models[model_type]
        for i, entry in enumerate(chain):
            fallback = chain[i + 1] if i + 1 < len(chain) else None
            emitted = False
            try:
                async for chunk in self._stream(
                    entry,
                    message,
                    history,
                    system_prompt,
                    file,
                    reasoning_effort or entry.reasoning_effort,
                    function_declarations=function_declarations,
                    tool_turns=self._readable_by(entry, tool_turns),
                    tool_choice=tool_choice,
                    **kwargs,
                ):
                    emitted = True
                    yield chunk
                return
            except Exception as e:
                if fallback is None or not another_model_may_answer(e):
                    raise
                self._log_fallback(
                    "llm_stream_fallback",
                    entry,
                    fallback,
                    e,
                    model_type,
                    had_emitted=emitted,
                )
                if emitted:
                    yield StreamChunk(
                        text="",
                        model=fallback.model,
                        provider=fallback.provider,
                        is_restart=True,
                    )

    @staticmethod
    def _readable_by(
        entry: ModelEntry, tool_turns: Optional[List[ToolTurn]]
    ) -> Optional[List[ToolTurn]]:
        """A turn's replay state (signed thinking, thought signatures,
        encrypted reasoning) is only readable by the model that made it.
        Another model gets the turn's text, calls and results alone: another
        provider rejects the state, and another model of the same provider
        ignores it."""
        if not tool_turns:
            return tool_turns
        return [
            (
                turn
                if (turn.provider, turn.model) == (entry.provider, entry.model)
                else turn.without_replay()
            )
            for turn in tool_turns
        ]

    @staticmethod
    def _log_fallback(
        event: str,
        entry: ModelEntry,
        fallback: ModelEntry,
        failure: Exception,
        model_type: ModelType,
        **properties: Any,
    ) -> None:
        logger.warning(
            f"{entry} failed ({type(failure).__name__}: {str(failure)[:120]}); "
            f"falling back to {fallback}"
        )
        track_event(
            event,
            {
                "from_provider": entry.provider,
                "from_model": entry.model,
                "to_provider": fallback.provider,
                "to_model": fallback.model,
                "model_type": model_type.value,
                "error": str(failure)[:200],
                **properties,
            },
        )

    async def _stream(
        self,
        entry: ModelEntry,
        message: MessageParam,
        history: List[Message],
        system_prompt: str,
        file: FileContent | None,
        reasoning_effort: Optional[ReasoningEffort],
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """One model's answer stream. Once it completes, it counts towards
        the current usage meter as the answer."""
        usage: Optional[LLMUsage] = None
        async for chunk in self._providers[entry.provider].send_message_stream(
            entry.model,
            message,
            history,
            system_prompt,
            file,
            reasoning_effort=reasoning_effort,
            **kwargs,
        ):
            if chunk.usage is not None:
                usage = chunk.usage
            yield chunk

        meter = current_usage_meter()
        if meter is not None:
            meter.add_answer(usage, model=entry.model, provider=entry.provider)
