"""The tool loop every agent in the app runs on.

Each request is the previous one plus the turn it produced and that turn's
results. Nothing earlier is rewritten, so the prompt prefix stays
byte-identical from one call to the next: providers serve it from their prompt
cache, and a reasoning model continues from its own replayed thinking instead
of starting over. The model calls as many tools at once as it likes, and the
loop ends when it replies without calling one:

    system, tools, history, message
    turn 1: thinking, calls a b    results a b
    turn 2: thinking, call c       result c
    reply
"""

import json
import logging
from dataclasses import dataclass
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Union,
)

from app.database.models import Message
from app.llm.model_config import ModelType
from app.llm.provider import LLMResponse, StreamChunk
from app.schemas.responses import (
    FileContent,
    TextContent,
    ToolCall,
    ToolResult,
    ToolTurn,
)

if TYPE_CHECKING:
    from app.llm.base import BaseLLMClient
    from app.llm.provider import MessageParam

logger = logging.getLogger(__name__)

# What an image counts for against a loop's budget of result characters:
# about as many tokens as a page of text.
IMAGE_CHARS = 4_000

LAST_TURN_NOTICE = (
    "\n\n[That was your last turn of tool calls. Reply now with what you found.]"
)


@dataclass(frozen=True)
class AgentTool:
    """A tool's declaration, and the function that runs it on the model's
    arguments."""

    declaration: Dict[str, Any]
    run: Callable[..., Any]

    @property
    def name(self) -> str:
        return str(self.declaration["name"])

    @classmethod
    def bind(
        cls, declaration: Dict[str, Any], fn: Callable[..., Any], **context: Any
    ) -> "AgentTool":
        """A tool whose function also takes context the model doesn't choose,
        such as whose papers it reads."""
        return cls(declaration, partial(fn, **context))


def is_content(value: Any) -> bool:
    """Whether a tool handed back text and images, as a list of parts."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(part, (TextContent, FileContent)) for part in value)
    )


def with_notice(result: ToolResult, notice: str) -> ToolResult:
    if isinstance(result, str):
        return result + notice
    return [*result, TextContent(text=notice.strip())]


def tool_result_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value if isinstance(value, str) else str(value)


class AgentLoop:
    """A model working through a task with tools, over an append-only
    transcript.

    `next` asks the model for its turn and returns the calls it made, `run`
    runs one of them, and `record` appends the turn and its results for the
    next request. `stream` is `next` for a caller showing the reply as it is
    written. Callers that just want the reply use `run_to_completion`; those
    that report progress or collect what the tools found drive the steps
    themselves.

    The loop makes at most `max_turns` model calls, a ceiling the system
    prompt states. A result longer than `result_chars` is cut, and the cut is
    announced, so the model knows to read the rest in parts. When the turns or
    the `budget_chars` of results run out, a loop that `wants_reply` makes one
    last call, on which the model is told to reply and may not call tools. One
    whose caller reads only what the tools collected spends every turn on tool
    calls, and stops.
    """

    def __init__(
        self,
        client: "BaseLLMClient",
        *,
        system_prompt: str,
        message: "MessageParam",
        tools: Sequence[AgentTool],
        max_turns: int,
        wants_reply: bool = True,
        history: Optional[List[Message]] = None,
        model_type: ModelType = ModelType.FAST,
        enable_thinking: bool = False,
        result_chars: int = 30_000,
        budget_chars: int = 120_000,
    ):
        ceiling = (
            f"You have {max_turns} turns in all: tool calls in up to "
            f"{max_turns - 1} of them, then your reply."
            if wants_reply
            else f"You can call tools in up to {max_turns} turns. Only the calls "
            "and their results are kept, not your reply, so once you are done, "
            "reply DONE and nothing else: no summary, notes or explanation."
        )
        self.client = client
        self.system_prompt = f"{system_prompt.rstrip()}\n\n{ceiling}"
        self.message = message
        self.tools = {tool.name: tool for tool in tools}
        self.max_turns = max_turns
        self.wants_reply = wants_reply
        self.history = history or []
        self.model_type = model_type
        self.enable_thinking = enable_thinking
        self.result_chars = result_chars
        self.budget_chars = budget_chars

        self.turns: List[ToolTurn] = []
        self.reply = ""
        self.response: Optional[LLMResponse] = None
        self.calls: List[ToolCall] = []
        self.done = False
        # Whether the next call is the last, which may not call tools.
        self._final = wants_reply and max_turns <= 1
        self._seen: set[str] = set()
        self._spent = 0

    def next(self) -> List[ToolCall]:
        """Ask the model for its next turn. Returns the calls to run, or none
        once it has replied."""
        if self.done:
            return []
        self.response = self.client.generate_content(
            contents=self.message,
            enable_thinking=self.enable_thinking,
            **self._request(),
        )
        return self._calls()

    async def stream(self) -> AsyncIterator[StreamChunk]:
        """Stream the model's next turn as it is written. Once it ends, the
        turn is in `response`, and the calls to run in `calls`."""
        if self.done:
            return
        text, last = "", None
        async for chunk in self.client.send_message_stream(
            message=self.message, **self._request()
        ):
            text = "" if chunk.is_restart else text + chunk.text
            last = chunk
            yield chunk
        assert last is not None
        self.response = LLMResponse(
            text=text,
            model=last.model,
            provider=last.provider,
            tool_calls=last.tool_calls,
            replay=last.replay,
        )
        self._calls()

    def _request(self) -> Dict[str, Any]:
        return dict(
            system_prompt=self.system_prompt,
            history=self.history,
            function_declarations=[tool.declaration for tool in self.tools.values()],
            tool_turns=self.turns,
            tool_choice="none" if self._final else "auto",
            model_type=self.model_type,
        )

    def _calls(self) -> List[ToolCall]:
        """The calls the turn made, or none if it replied, which ends the
        loop, as does the last turn, on which it may only reply."""
        assert self.response is not None
        self.calls = [] if self._final else self.response.tool_calls
        if not self.calls:
            self.reply = self.response.text.strip()
            self.done = True
        return self.calls

    def run(self, call: ToolCall) -> ToolResult:
        """Run one of the turn's calls, and return what the model is told."""
        tool = self.tools.get(call.name)
        if tool is None:
            return f"Error: there is no tool named {call.name}."
        key = f"{call.name}:{json.dumps(call.args, sort_keys=True, default=str)}"
        if key in self._seen:
            return "This exact call was already made; use its result above."
        self._seen.add(key)
        if self._spent >= self.budget_chars:
            return "Not run: there is no room left for more results."
        try:
            result = tool.run(**call.args)
        except Exception as e:
            logger.warning(f"Tool {call.name} failed: {e}")
            return f"Error: {e}"
        if is_content(result):
            parts: List[Union[TextContent, FileContent]] = result
            self._spent += sum(
                IMAGE_CHARS if isinstance(part, FileContent) else len(part.text)
                for part in parts
            )
            return parts
        text = tool_result_text(result)
        if len(text) > self.result_chars:
            text = (
                f"{text[: self.result_chars]}\n\n[Truncated: this shows the first "
                f"{self.result_chars} of {len(text)} characters. Ask for a "
                "narrower part to read the rest.]"
            )
        self._spent += len(text)
        return text

    def record(self, results: List[ToolResult]) -> None:
        """Append the turn and its results, one per call, to the transcript."""
        assert self.response is not None
        out_of_room = self._spent >= self.budget_chars
        if self.wants_reply and (len(self.turns) + 2 >= self.max_turns or out_of_room):
            results = [*results[:-1], with_notice(results[-1], LAST_TURN_NOTICE)]
            self._final = True
        elif not self.wants_reply and (
            len(self.turns) + 1 >= self.max_turns or out_of_room
        ):
            self.done = True
        self.turns.append(
            ToolTurn(
                provider=self.response.provider,
                model=self.response.model,
                text=self.response.text,
                calls=self.response.tool_calls,
                results=results,
                replay=self.response.replay,
            )
        )

    def run_to_completion(self) -> str:
        """Run the loop to its end, and return the model's reply."""
        while calls := self.next():
            self.record([self.run(call) for call in calls])
        return self.reply
