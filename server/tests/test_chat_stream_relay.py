"""What the chat endpoint puts on the wire, and what it keeps to save.

A turn's events are relayed to the client as they come, and gathered into the
message that is saved once the turn ends. While the model is quiet, as it is
for a minute or more before the first token of a hard answer, the relay sends
bare delimiters so the proxies between the server and the browser don't close
the response as idle. A client decodes those as nothing at all. When an answer
is restarted, what was gathered of the abandoned attempt is dropped and the
client is told to clear it; when it fails, the client is told that too.
"""

import asyncio
import json
import unittest
from unittest.mock import patch

from app.api import message_api
from app.api.message_api import END_DELIMITER, _stream_chat_chunks


def parse_client_side(frames: list[str]) -> tuple[list[dict], str]:
    """Decode a stream the way the web app's chat clients do: accumulate,
    split on the delimiter, hold the trailing part back as incomplete, skip
    blank events, parse the rest. Returns the events a client would act on,
    and what is left in its buffer, which must be empty or a keep-alive has
    run into the frame behind it."""
    events: list[dict] = []
    buffer = ""
    for frame in frames:
        buffer += frame
        parts = buffer.split(END_DELIMITER)
        buffer = parts.pop() or ""
        for event in parts:
            if not event.strip():
                continue
            events.append(json.loads(event.strip()))
    return events, buffer


class RelayTestCase(unittest.IsolatedAsyncioTestCase):
    async def relay(self, chunk_generator):
        """Run a turn, for its wire frames and what the caller would save."""
        self.content_chunks: list[str] = []
        self.evidence: dict = {"evidence": None}
        self.artifacts: list = []
        self.status_messages: list = []
        return [
            frame
            async for frame in _stream_chat_chunks(
                chunk_generator=chunk_generator,
                content_chunks=self.content_chunks,
                evidence_container=self.evidence,
                artifacts=self.artifacts,
                status_messages=self.status_messages,
            )
        ]


class TurnEventsTest(RelayTestCase):
    async def test_a_restart_drops_the_abandoned_answer_but_not_what_led_to_it(self):
        async def chunks():
            yield {"type": "artifact", "content": {"id": "a1"}}
            yield {"type": "status", "content": "Reading papers..."}
            yield {"type": "content", "content": "partial ans"}
            yield {"type": "references", "content": {"citations": ["stale"]}}
            yield {"type": "reset", "content": ""}
            yield {"type": "content", "content": "full answer"}
            yield {"type": "references", "content": {"citations": ["fresh"]}}

        events, _ = parse_client_side(await self.relay(chunks()))

        # What gets saved is the replacement answer alone, not both attempts.
        self.assertEqual("".join(self.content_chunks), "full answer")
        self.assertEqual(self.evidence["evidence"], {"citations": ["fresh"]})
        # Artifacts and status come from the gathering that ran before the
        # answer stream opened, and outlive its restart.
        self.assertEqual(self.artifacts, [{"id": "a1"}])
        self.assertEqual(self.status_messages, ["Reading papers..."])
        # The client is told to clear what it already rendered.
        self.assertEqual(
            [event["type"] for event in events],
            [
                "artifact",
                "status",
                "content",
                "references",
                "reset",
                "content",
                "references",
            ],
        )

    async def test_a_failed_answer_reaches_the_client_as_an_error(self):
        async def chunks():
            yield {"type": "status", "content": "Reading papers..."}
            yield {"type": "error", "content": "Sorry, an error occurred."}

        events, _ = parse_client_side(await self.relay(chunks()))

        self.assertEqual(
            events[-1], {"type": "error", "content": "Sorry, an error occurred."}
        )
        self.assertEqual(self.content_chunks, [])


class KeepAliveTest(RelayTestCase):
    def setUp(self):
        patcher = patch.object(message_api, "KEEPALIVE_INTERVAL_SECONDS", 0.02)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_quiet_model_still_puts_bytes_on_the_wire(self):
        async def thinks_then_answers():
            await asyncio.sleep(0.12)
            yield {"type": "content", "content": "the answer"}

        frames = await self.relay(thinks_then_answers())

        # Several ticks fit in the gap, each one its own write.
        self.assertGreaterEqual(len(frames), 3)
        self.assertEqual(frames[0], END_DELIMITER)

    async def test_a_keepalive_reaches_neither_the_client_nor_the_saved_message(self):
        """A client that has never heard of a keep-alive decodes exactly the
        events the turn produced, and what is saved is untouched. A tick sent
        as, say, an empty content chunk would pass neither."""

        async def thinks_then_answers():
            await asyncio.sleep(0.07)
            yield {"type": "content", "content": "part one"}
            await asyncio.sleep(0.07)
            yield {"type": "content", "content": " and two"}
            yield {"type": "references", "content": {"citations": [{"key": 1}]}}

        frames = await self.relay(thinks_then_answers())
        rendered, leftover = parse_client_side(frames)

        self.assertGreater(len(frames), 3)  # ticks did fire
        self.assertEqual(
            rendered,
            [
                {"type": "content", "content": "part one"},
                {"type": "content", "content": " and two"},
                {"type": "references", "content": {"citations": [{"key": 1}]}},
            ],
        )
        self.assertEqual(leftover, "")
        self.assertEqual(self.content_chunks, ["part one", " and two"])
        self.assertEqual(self.evidence["evidence"], {"citations": [{"key": 1}]})

    async def test_a_failure_during_the_gap_still_surfaces(self):
        """The turn is drained on another task, which passes its exception on
        through a queue. Losing it there would turn a failed turn into a
        clean empty one, which is saved and reported quite differently."""

        async def thinks_then_fails():
            await asyncio.sleep(0.07)
            raise RuntimeError("upstream gave up")
            yield  # pragma: no cover - makes this an async generator

        with self.assertRaises(RuntimeError) as caught:
            await self.relay(thinks_then_fails())

        self.assertEqual(str(caught.exception), "upstream gave up")

    async def test_the_drain_stops_when_the_client_goes_away(self):
        """The task draining an abandoned turn holds the provider's response
        open until it is cancelled.

        Closing the relay releases the drain through async-generator
        finalization, which takes a few loop turns to chain, hence the wait.
        """

        async def never_ends():
            yield {"type": "content", "content": "first"}
            await asyncio.sleep(30)
            yield {"type": "content", "content": "second"}  # pragma: no cover

        def still_running():
            return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

        stream = _stream_chat_chunks(
            chunk_generator=never_ends(),
            content_chunks=[],
            evidence_container={"evidence": None},
        )
        self.assertIn("first", await stream.__anext__())
        await stream.aclose()

        for _ in range(50):
            if not still_running():
                break
            await asyncio.sleep(0.01)
        self.assertEqual(still_running(), [])


if __name__ == "__main__":
    unittest.main()
