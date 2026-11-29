"""What happens when Gemini refuses to narrate a paper it has memorized.

Narrating a whole paper is the longest single generation this app asks for, and
it runs against a published PDF — the exact conditions under which Gemini's
recitation filter kills the candidate and returns nothing at all.

Recitation is the one block reason that is not a property of the request. Safety
and blocklist verdicts are stable: the same prompt earns the same refusal, and
re-asking only burns tokens. Recitation depends on the continuation that got
sampled, so a second draw usually lands somewhere else and succeeds. These tests
hold that distinction — recitation is resampled exactly once, everything else
still surfaces immediately.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType
from app.llm.provider import GeminiProvider, LLMProvider, LLMResponse
from app.llm.utils import LLMBlockedError
from google.genai.types import FinishReason


def blocked_response(finish_reason) -> SimpleNamespace:
    """A candidate the filter emptied: a finish reason and no parts."""
    return SimpleNamespace(
        prompt_feedback=None,
        candidates=[
            SimpleNamespace(
                finish_reason=finish_reason,
                content=SimpleNamespace(parts=[]),
            )
        ],
    )


class BlockReasonTaggingTest(unittest.TestCase):
    def raise_for(self, finish_reason) -> LLMBlockedError:
        with self.assertRaises(LLMBlockedError) as caught:
            GeminiProvider._raise_for_empty_response(
                blocked_response(finish_reason), "gemini-3.8-flash"
            )
        return caught.exception

    def test_recitation_is_tagged_as_worth_another_draw(self):
        error = self.raise_for(FinishReason.RECITATION)

        self.assertEqual(error.reason, "RECITATION")
        self.assertTrue(error.is_resamplable)

    def test_safety_is_tagged_as_stable(self):
        error = self.raise_for(FinishReason.SAFETY)

        self.assertEqual(error.reason, "SAFETY")
        self.assertFalse(error.is_resamplable)


class RecitationResampleTest(unittest.TestCase):
    """The client draws once more on the same model after a recitation, and
    raises a stable block at once."""

    def generate(self, *outcomes):
        """generate_content on one Gemini model that plays `outcomes` back,
        one per call: an answer, or an exception to raise."""
        calls = []

        def generate_content(model, contents, **kwargs):
            calls.append(model)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return LLMResponse(text=outcome, model=model, provider=LLMProvider.GEMINI)

        client = BaseLLMClient(models={})
        client.models = {
            role: [ModelEntry(LLMProvider.GEMINI, "flash")] for role in ModelType
        }
        client._providers = {
            LLMProvider.GEMINI: SimpleNamespace(generate_content=generate_content)
        }
        with patch("app.llm.base.track_event"), patch("time.sleep"):
            try:
                return client.generate_content("narrate the paper"), len(calls)
            except LLMBlockedError as e:
                return e, len(calls)

    def test_recitation_is_drawn_again_and_the_second_draft_is_returned(self):
        response, calls = self.generate(
            LLMBlockedError("recited", reason="RECITATION"), "A paper, narrated."
        )

        self.assertEqual((response.text, calls), ("A paper, narrated.", 2))

    def test_a_stable_block_is_not_drawn_again(self):
        error, calls = self.generate(LLMBlockedError("unsafe", reason="SAFETY"))

        self.assertEqual((error.reason, calls), ("SAFETY", 1))

    def test_a_second_recitation_gives_up_rather_than_looping(self):
        recited = LLMBlockedError("recited", reason="RECITATION")

        error, calls = self.generate(recited, recited, "never reached")

        self.assertEqual((error.reason, calls), ("RECITATION", 2))


if __name__ == "__main__":
    unittest.main()
