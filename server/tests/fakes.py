"""The model providers' HTTP APIs, faked on a local socket.

A test builds the app's real provider adapter against a FakeAPI. The adapter
and the provider's own SDK then run as they do in production, transport
included, so the test reads each request as it went over the wire, and
scripts the replies the SDK parses: a JSON body, an event stream, an error
status, or a connection that drops partway.

The reply builders below give each API's replies in the shape it sends them.
"""

import json
import os
import threading
import time
import unittest
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType
from app.llm.provider import (
    AnthropicProvider,
    GeminiProvider,
    OpenAIProvider,
    ResponsesProvider,
)

SEARCH = {
    "name": "search",
    "description": "Search the papers",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"},
        },
        "required": ["query"],
    },
}


def llm_client(*chain: ModelEntry, cls: Any = BaseLLMClient, **providers: Any) -> Any:
    """A client, of the given class, whose every tier runs on the given
    models in order, each served by the provider registered under its name."""
    client = cls(models={})
    client.models = {tier: list(chain) for tier in ModelType}
    client._providers = dict(providers)
    return client


def no_backoff(test: unittest.TestCase) -> None:
    """For the length of a test, retry at once, and keep the events each call
    tracks out of the test's output."""
    for target in (
        "app.llm.base.retry_delay",
        "app.llm.utils.retry_delay",
        "app.llm.base.track_event",
    ):
        patcher = patch(target, return_value=0)
        patcher.start()
        test.addCleanup(patcher.stop)


@dataclass(frozen=True)
class Dropped:
    """An event stream whose connection is cut once `body` has been sent."""

    body: bytes


@dataclass(frozen=True)
class Paced:
    """An event stream sent one part every `every` seconds."""

    parts: Sequence[bytes]
    every: float


def sse(*events: Dict[str, Any]) -> bytes:
    """An event stream body. An event with a type is named for it, as the
    Responses and Messages APIs send theirs; Gemini's are bare."""
    return b"".join(
        (f"event: {e['type']}\n" if "type" in e else "").encode()
        + f"data: {json.dumps(e)}\n\n".encode()
        for e in events
    )


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        _, name, path = self.path.split("/", 2)
        api = FakeAPI._registered[name]
        api.paths.append(path)
        api.requests.append(json.loads(body))
        reply = api.replies.pop(0)
        # Each exchange gets its own connection, so none is left open on a
        # client the test never closes.
        self.close_connection = True

        if isinstance(reply, (bytes, Dropped, Paced)):
            self._stream(reply)
            return
        if isinstance(reply, int):
            reply = (reply, {"error": {"code": reply, "message": "failed"}})
        status, payload = reply if isinstance(reply, tuple) else (200, reply)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, reply: Any) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("transfer-encoding", "chunked")
        self.send_header("connection", "close")
        self.end_headers()
        if isinstance(reply, Paced):
            parts, pause = reply.parts, reply.every
        else:
            parts, pause = [reply.body if isinstance(reply, Dropped) else reply], 0
        for part in parts:
            time.sleep(pause)
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.flush()
        # Without its closing chunk the body ends short of what the response
        # promised, which is how a connection dropped mid-answer reads.
        if not isinstance(reply, Dropped):
            self.wfile.write(b"0\r\n\r\n")


class FakeAPI:
    """One provider's API. Answers each request with the next scripted reply
    and keeps the path and JSON body of every request sent.

    A reply is a JSON body (a dict), an event stream (bytes from `sse`, or a
    `Dropped` or `Paced` one), a failing status code, or a status code with
    the JSON body of its error.
    """

    _server: Optional[ThreadingHTTPServer] = None
    _registered: Dict[str, "FakeAPI"] = {}
    _ids = count()
    _lock = threading.Lock()

    def __init__(self, *replies: Any):
        self.replies = list(replies)
        self.requests: List[Dict[str, Any]] = []
        self.paths: List[str] = []
        # Every FakeAPI is a path on one server, which runs on a daemon
        # thread for as long as the tests do.
        with FakeAPI._lock:
            if FakeAPI._server is None:
                FakeAPI._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
                threading.Thread(
                    target=FakeAPI._server.serve_forever, daemon=True
                ).start()
            name = f"api{next(FakeAPI._ids)}"
            FakeAPI._registered[name] = self
        self.url = f"http://127.0.0.1:{FakeAPI._server.server_port}/{name}"


def gemini_provider(api: FakeAPI) -> GeminiProvider:
    env = {"GEMINI_API_KEY": "k", "GOOGLE_GEMINI_BASE_URL": api.url}
    with patch.dict(os.environ, env):
        return GeminiProvider()


def claude_provider(api: FakeAPI) -> AnthropicProvider:
    with patch.dict(os.environ, {"ANTHROPIC_BASE_URL": api.url}):
        return AnthropicProvider(api_key="k")


def openai_provider(api: FakeAPI) -> OpenAIProvider:
    return OpenAIProvider(api_key="k", base_url=api.url)


def meta_provider(api: FakeAPI) -> ResponsesProvider:
    """A provider configured in env, served over the Responses API."""
    return ResponsesProvider("meta", "k", api.url)


# Gemini's generateContent. A stream is `sse` of the same bodies.


def gemini(
    *parts: Dict[str, Any], finish: Optional[str] = "STOP", **usage: int
) -> Dict[str, Any]:
    candidate: Dict[str, Any] = {"content": {"role": "model", "parts": list(parts)}}
    if finish:
        candidate["finishReason"] = finish
    return {
        "candidates": [candidate],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, **usage},
    }


def gemini_call(query: str, signature: str) -> Dict[str, Any]:
    return {
        "functionCall": {"name": "search", "args": {"query": query}},
        "thoughtSignature": signature,
    }


# Claude's Messages API.

CLAUDE_USAGE = {"input_tokens": 10, "output_tokens": 5}


def claude(*content: Dict[str, Any], stop_reason: Optional[str] = None) -> Dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": list(content),
        "stop_reason": stop_reason
        or (
            "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        ),
        "stop_sequence": None,
        "usage": CLAUDE_USAGE,
    }


def claude_events(
    *content: Dict[str, Any],
    stop_reason: Optional[str] = None,
    usage: Dict[str, int] = CLAUDE_USAGE,
) -> List[Dict[str, Any]]:
    """The message as the events its stream sends: each block opened empty,
    filled by deltas, text and tool input in two pieces, and closed."""
    message = claude(*content, stop_reason=stop_reason)
    events: List[Dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                **message,
                "content": [],
                "stop_reason": None,
                "usage": {**usage, "output_tokens": 1},
            },
        }
    ]

    def halves(text: str) -> List[str]:
        return [text[: len(text) // 2], text[len(text) // 2 :]]

    for index, block in enumerate(content):
        if block["type"] == "thinking":
            empty = {**block, "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        elif block["type"] == "tool_use":
            empty = {**block, "input": {}}
            deltas = [
                {"type": "input_json_delta", "partial_json": piece}
                for piece in halves(json.dumps(block["input"]))
            ]
        else:
            empty = {**block, "text": ""}
            deltas = [
                {"type": "text_delta", "text": piece} for piece in halves(block["text"])
            ]
        events += [
            {"type": "content_block_start", "index": index, "content_block": empty},
            *(
                {"type": "content_block_delta", "index": index, "delta": delta}
                for delta in deltas
            ),
            {"type": "content_block_stop", "index": index},
        ]
    return events + [
        {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": usage["output_tokens"]},
        },
        {"type": "message_stop"},
    ]


def thinking(signature: str) -> Dict[str, Any]:
    return {"type": "thinking", "thinking": "Search both.", "signature": signature}


def tool_use(id: str, query: str) -> Dict[str, Any]:
    # Strict tools make an optional argument nullable.
    return {
        "type": "tool_use",
        "id": id,
        "name": "search",
        "input": {"query": query, "limit": None},
    }


# The Responses API, as OpenAI and providers configured in env serve it.

REASONING = {
    "id": "rs_1",
    "type": "reasoning",
    "summary": [{"type": "summary_text", "text": "Search both terms."}],
    "encrypted_content": "opaque-reasoning",
}

RESPONSES_USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 0},
    "output_tokens": 200,
    "output_tokens_details": {"reasoning_tokens": 120},
    "total_tokens": 1200,
}


def response(*output: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": "m",
        "status": "completed",
        "output": list(output),
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        **fields,
    }


def call(call_id: str, query: str) -> Dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": "search",
        # Strict tools make an optional argument nullable.
        "arguments": json.dumps({"query": query, "limit": None}),
        "status": "completed",
    }


def message(text: str) -> Dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def delta(text: str) -> Dict[str, Any]:
    return {
        "type": "response.output_text.delta",
        "delta": text,
        "sequence_number": 1,
        "item_id": "msg_1",
        "output_index": 0,
        "content_index": 0,
        "logprobs": [],
    }


def completed(*output: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    """The event that ends a stream, carrying the whole response."""
    return {
        "type": "response.completed",
        "sequence_number": 2,
        "response": response(*output, **fields),
    }
