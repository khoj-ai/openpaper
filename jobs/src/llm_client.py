"""
Simplified LLM client for metadata extraction.
"""
import base64
import json
import logging
import os
import re
import asyncio
import warnings
import random
import httpx2
import openai
from dotenv import load_dotenv

load_dotenv()

from src.observability import configure_langfuse

configure_langfuse()

from openinference.instrumentation.google_genai import GoogleGenAIInstrumentor

GoogleGenAIInstrumentor().instrument()

from google import genai
from google.genai import types
from google.genai.errors import APIError, ClientError, ServerError
from langfuse.openai import AsyncOpenAI
from typing import Any, Awaitable, Dict, List, Optional, Type, TypeVar, Callable

from pydantic import BaseModel, create_model, Field, ConfigDict

from src.model_config import (
    ModelEntry,
    models_from_env,
    pdf_detail_from_env,
    responses_endpoint,
)
from src.prompts import EXTRACT_COLS_INSTRUCTION, SYSTEM_INSTRUCTIONS_CACHE, EXTRACT_METADATA_PROMPT_TEMPLATE
from src.schemas import (
    DataTableRow,
    PaperMetadataExtraction,
    TitleAuthorsAbstract,
    InstitutionsKeywords,
    SummaryAndCitations,
    Highlights,
    CellEntry,
    DataTableCellValue,
    ResponseCitation,
)
from src.utils import time_it

logger = logging.getLogger(__name__)

# Gemini 4 takes the thinking level MAX, which the SDK's ThinkingLevel doesn't
# list. It sends it as given, and warns.
warnings.filterwarnings("ignore", message="MAX is not a valid ThinkingLevel")


def _format_api_error(e: Exception) -> Any:
    """Pull the concise 'error' payload out of a genai API error for logging.

    google-genai's APIError stores the raw response JSON on `.details` (see
    errors.py) and stringifies as "<code> <status>. <details>", so the full
    payload is what bloats the logs. When `.details` is a dict, return its
    'error' value; otherwise (e.g. httpx2.TimeoutException, or no 'error' key)
    fall back to the whole exception.
    """
    details = getattr(e, "details", None)
    if isinstance(details, dict):
        return details.get("error", e)
    return e


# HTTP status codes worth another attempt. Everything else the API returns as a
# 4xx is deterministic — a 400 INVALID_ARGUMENT for an oversized prompt, a 403
# for a bad key, a 404 for an expired cache — and re-sending the identical
# request just burns quota and wall-clock before failing the same way.
RETRYABLE_STATUS_CODES = frozenset({408, 429})


def _strict_json_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Make a JSON schema meet strict structured outputs: every object
    sets additionalProperties to false and lists all its properties as
    required, and a $ref carries no sibling keywords. A property that had a
    default is now always generated."""
    defs = schema.get("$defs", {})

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
            result["additionalProperties"] = False
            result["required"] = list(node["properties"])
        return result

    return strict(schema)


def _is_retryable(e: Exception) -> bool:
    """Whether re-sending the identical request could plausibly succeed.

    Transport-level failures (timeouts) and server-side errors are transient.
    Client errors are not, except for request timeout and rate limiting.
    """
    if isinstance(e, (httpx2.TimeoutException, openai.APIConnectionError)):
        return True
    if isinstance(e, ServerError):
        return True
    if isinstance(e, APIError):
        return getattr(e, "code", None) in RETRYABLE_STATUS_CODES
    if isinstance(e, openai.APIStatusError):
        return e.status_code in RETRYABLE_STATUS_CODES or e.status_code >= 500
    return False


PDF_DETAIL = pdf_detail_from_env()

# Extraction deletes its cache once done; the TTL bounds what a worker killed
# mid-extraction leaves behind.
CACHE_TTL_SECONDS = 600

# Gemini rejects caches below 1024 tokens. Below this many characters the content
# is likely under that floor, so caching can't help — skip it and inline instead
# of making a doomed caches.create call. ~5000 chars (~1024 tokens even for sparse
# text at ~5 chars/token) keeps us safely above the floor before we bother caching.
CACHE_MIN_CONTENT_CHARS = 5000

# Pydantic model type variable
T = TypeVar("T", bound=BaseModel)


class JSONParser:

    @staticmethod
    def validate_and_extract_json(json_data: str) -> dict:
        """Extract and validate JSON data from various formats"""
        if not json_data or not isinstance(json_data, str):
            raise ValueError("Invalid input: empty or non-string data")

        json_data = json_data.strip()

        # Case 1: Try parsing directly first
        try:
            return json.loads(json_data)
        except json.JSONDecodeError:
            pass

        # Case 2: Check for code block format
        if "```" in json_data:
            code_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)```", json_data)

            for block in code_blocks:
                block = block.strip()
                block = re.sub(r"}\s+\w+\s+}", "}}", block)
                block = re.sub(r"}\s+\w+\s+,", "},", block)

                try:
                    return json.loads(block)
                except json.JSONDecodeError:
                    continue

        raise ValueError(
            "Could not extract valid JSON from the provided string. "
            "Please ensure the response contains proper JSON format."
        )


# Every attempt a model gets at one extraction step, the SDK's included: one
# more after a failure another draw could clear, then the step moves to the
# next model. A refusal moves on at once. The SDKs retry nothing themselves.
ATTEMPTS_PER_MODEL = 2


class InvalidAnswerError(ValueError):
    """The model answered nothing, or nothing that fits the schema."""


class RefusedError(Exception):
    """The model declined the request. It would most likely decline again, but
    another model's safety thresholds may let a legitimate paper through."""


# Error codes of a request a Responses API provider refuses as a 4xx rather
# than fails: the prompt tripped moderation, or the account is barred from the
# model.
REFUSED_REQUEST_CODES = frozenset(
    {"content_policy_violation", "invalid_prompt", "user_blocked"}
)


# Gemini's verdicts on the request rather than on the draw. A recitation is
# left to InvalidAnswerError, since a fresh draw usually clears it.
GEMINI_BLOCKS = frozenset(
    {
        types.FinishReason.SAFETY,
        types.FinishReason.BLOCKLIST,
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.SPII,
    }
)


def _raise_for_gemini_block(response: Any, model: ModelEntry) -> None:
    reason = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
    candidates = getattr(response, "candidates", None) or []
    finish = getattr(candidates[0], "finish_reason", None) if candidates else None
    if reason or finish in GEMINI_BLOCKS:
        raise RefusedError(f"{model} declined the request: {reason or finish}")


def _raise_for_responses_block(response: Any, model: ModelEntry) -> None:
    reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
    refused = any(
        getattr(part, "type", None) == "refusal"
        for item in getattr(response, "output", None) or []
        if item.type == "message"
        for part in item.content or []
    )
    if reason == "content_filter" or refused:
        raise RefusedError(f"{model} declined the request: {reason or 'refusal'}")


def _parse_answer(text: Optional[str], schema: Type[T], model: ModelEntry) -> T:
    if not text:
        raise InvalidAnswerError(f"{model} returned no content")
    try:
        return schema.model_validate(JSONParser.validate_and_extract_json(text))
    except ValueError as e:
        raise InvalidAnswerError(
            f"{model}'s answer doesn't fit {schema.__name__}: {e}. "
            f"Raw response (first 1000 chars): {text[:1000]!r}"
        ) from e


def _is_transient(e: Exception) -> bool:
    """Whether another attempt, on this model or the next, could plausibly
    succeed: the provider failed on its side, or the answer was unusable."""
    return _is_retryable(e) or isinstance(e, InvalidAnswerError)


class AsyncLLMClient:
    """
    A simple LLM client for metadata extraction.
    This is a placeholder implementation that would need to be replaced
    with actual LLM API calls (OpenAI, Anthropic, Google, etc.)
    """

    # Well past what a step takes, so a timeout fails over a call that hung.
    DEFAULT_TIMEOUT = 60_000  # 60s for text/cached operations
    PDF_TIMEOUT = 120_000    # 120s for PDF file operations

    def __init__(self, models: List[ModelEntry], api_key: Optional[str]):
        """`models` are tried in order; `api_key` is Gemini's."""
        self.models = models
        self.api_key = api_key
        # Gemini counts tokens and holds the context cache.
        self.gemini_model = next((m for m in models if m.provider == "gemini"), None)

    def _create_client(self, timeout: int = DEFAULT_TIMEOUT) -> genai.Client:
        """Create a fresh client instance for thread-safe concurrent calls."""
        if not self.api_key:
            raise ValueError("API key is not set")
        return genai.Client(
            api_key=self.api_key,
            # Context caches are only served by v1beta, and a request that
            # reads one must go to the same version.
            http_options=types.HttpOptions(timeout=timeout, api_version="v1beta"),
        )

    async def _close_client(self, client: genai.Client) -> None:
        """Close the async transport before the task's event loop goes away.

        The SDK's AsyncClient.__del__ schedules aclose() at GC time, which in
        a Celery worker lands on a *later* task's loop and dies with "Event
        loop is closed". Closing explicitly keeps cleanup on the loop that
        owns the connections.
        """
        try:
            await client.aio.aclose()
        except Exception as e:
            logger.debug(f"Error closing genai client: {e}")

    async def count_tokens(self, text: str, model: str) -> int:
        """Exact input token count for `text`, as `model` will tokenize it.

        countTokens is a separate, free endpoint with its own quota — it costs
        no generation tokens. Use it rather than a chars-per-token estimate
        whenever a request is near the input window: dense paper text (tables,
        math, reference lists, CJK) packs far more tokens per character than
        English prose, so a character heuristic under-counts and the request
        comes back as a 400 INVALID_ARGUMENT that no retry can fix.
        """
        client = self._create_client()
        try:
            response = await client.aio.models.count_tokens(
                model=model,
                contents=types.Content(
                    role='user',
                    parts=[types.Part.from_text(text=text)],
                ),
            )
        finally:
            await self._close_client(client)

        total_tokens = getattr(response, "total_tokens", None)
        if total_tokens is None:
            raise ValueError("count_tokens returned no total_tokens")
        return total_tokens

    async def create_cache(self, cache_content: str, client: genai.Client, model: str) -> str:
        """Create a cache entry for the given content.

        Args:
            cache_content (str): The content to cache.
            client: The genai client to use.
            model: The model the cache will serve.

        Returns:
            str: The cache key for the stored content.
        """
        cached_content = await client.aio.caches.create(
            model=model,
            config=types.CreateCachedContentConfig(
                contents=types.Content(
                    role='user',
                    parts=[
                        types.Part.from_text(text=cache_content),
                        types.Part.from_text(text=SYSTEM_INSTRUCTIONS_CACHE)
                    ]
                ),
                display_name="Paper Metadata Cache",
                ttl=f"{CACHE_TTL_SECONDS}s"
            )
        )

        if cached_content and cached_content.name:
            logger.info(f"Cache created successfully: {cached_content.name}")
        else:
            logger.error("Failed to create cache entry")
            raise ValueError("Cache creation failed")

        return cached_content.name

    async def delete_cache(self, cache_key: str, client: genai.Client) -> None:
        """Delete a cache entry, logging rather than raising on failure, so
        cleanup never fails work that already succeeded."""
        try:
            await client.aio.caches.delete(name=cache_key)
        except Exception as e:
            logger.warning(f"Failed to delete cache {cache_key}: {_format_api_error(e)}")

    async def generate_structured(
        self,
        prompt: str,
        schema: Type[T],
        client: Optional[genai.Client],
        model: ModelEntry,
        file_path: Optional[str] = None,
        cache_key: Optional[str] = None,
    ) -> T:
        """Generate content on Gemini, constrained to a Pydantic schema, and
        return a validated instance."""
        if not client:
            raise ValueError("Client is required for generate_structured")

        parts = []
        if file_path:
            with open(file_path, "rb") as f:
                file_data = f.read()
            parts.append(types.Part.from_bytes(data=file_data, mime_type='application/pdf'))
        parts.append(types.Part.from_text(text=prompt))

        # The same strict JSON Schema the Responses API providers get.
        config = types.GenerateContentConfig(
            cached_content=cache_key,
            response_mime_type='application/json',
            response_json_schema=_strict_json_schema(schema.model_json_schema()),
        )
        if model.reasoning_effort:
            config.thinking_config = types.ThinkingConfig(
                thinking_level=model.reasoning_effort.upper(),  # type: ignore[arg-type]
            )

        response = await client.aio.models.generate_content(
            model=model.model,
            contents=types.Content(role='user', parts=parts),
            config=config,
        )
        _raise_for_gemini_block(response, model)
        return _parse_answer(response.text if response else None, schema, model)

    async def generate_structured_responses(
        self,
        prompt: str,
        schema: Type[T],
        model: ModelEntry,
        system_prompt: Optional[str] = None,
        file_path: Optional[str] = None,
    ) -> T:
        """generate_structured over the Responses API, whose strict structured
        outputs take the schema in strict form."""
        content: List[Dict[str, Any]] = []
        if file_path:
            with open(file_path, "rb") as f:
                pdf = base64.b64encode(f.read()).decode()
            content.append(
                {
                    "type": "input_file",
                    "filename": "paper.pdf",
                    "file_data": f"data:application/pdf;base64,{pdf}",
                    "detail": PDF_DETAIL,
                }
            )
        content.append({"type": "input_text", "text": prompt})
        params: Dict[str, Any] = {
            "model": model.model,
            "input": [{"role": "user", "content": content}],
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema.__name__,
                    "strict": True,
                    "schema": _strict_json_schema(schema.model_json_schema()),
                }
            },
        }
        if system_prompt:
            params["instructions"] = system_prompt
        if model.reasoning_effort:
            params["reasoning"] = {"effort": model.reasoning_effort}
        endpoint = responses_endpoint(model.provider)
        # A hung call ends in time for the next model to answer.
        timeout = (self.PDF_TIMEOUT if file_path else self.DEFAULT_TIMEOUT) / 1000
        async with AsyncOpenAI(
            api_key=endpoint.api_key,
            base_url=endpoint.base_url,
            timeout=timeout,
            max_retries=0,
        ) as client:
            try:
                response = await client.responses.create(**params)
            except openai.APIStatusError as e:
                if e.code in REFUSED_REQUEST_CODES:
                    raise RefusedError(
                        f"{model} refused the request: {e.status_code} {e.code}"
                    ) from e
                raise
        _raise_for_responses_block(response, model)
        return _parse_answer(response.output_text, schema, model)

    async def _on_each_model(
        self, label: str, attempt: Callable[[int, ModelEntry], Awaitable[T]]
    ) -> T:
        """Run `attempt` on the first model. A failure another draw could
        clear (a timeout, 429 or 5xx, an empty or unparseable answer) gets one
        more attempt on the same model, then moves to the next model, as a
        refusal does at once. Any other failure is the request's, and is
        raised."""
        for i, model in enumerate(self.models):
            next_model = self.models[i + 1] if i + 1 < len(self.models) else None
            for n in range(ATTEMPTS_PER_MODEL):
                try:
                    return await attempt(i, model)
                except Exception as e:
                    retry = n + 1 < ATTEMPTS_PER_MODEL and _is_transient(e)
                    hand_off = next_model is not None and (
                        _is_transient(e) or isinstance(e, RefusedError)
                    )
                    if not (retry or hand_off):
                        raise
                    logger.warning(
                        f"{label} failed on {model}: {_format_api_error(e)}. "
                        f"Retrying on {model if retry else next_model}"
                    )
                    if not retry:
                        break
                    await asyncio.sleep(0.5 + 0.5 * random.random())
        raise ValueError("No models configured")


class PaperOperations(AsyncLLMClient):
    """
    Simplified LLM client for metadata extraction.
    This is a placeholder implementation that would need to be replaced
    with actual LLM API calls (OpenAI, Anthropic, Google, etc.)
    """

    async def count_metadata_prompt_tokens(self, paper_content: str) -> Optional[int]:
        """Token count for `paper_content` as the Gemini model sees it, or None
        when no Gemini model is configured to count with.

        Keeps the choice of tokenizer inside this client, so callers can ask
        "does this fit?" without knowing it.
        """
        if self.gemini_model is None:
            return None
        return await self.count_tokens(paper_content, model=self.gemini_model.model)

    async def _extract_single_metadata_field(
        self,
        model: Type[T],
        paper_content: str,
        schema: Type[BaseModel],
        status_callback: Callable[[str], None],
        client: Optional[genai.Client],
        llm_model: ModelEntry,
        cache_key: Optional[str] = None,
    ) -> T:
        """
        Helper function to extract a single metadata field.

        Args:
            model: The Pydantic model for the data to extract.
            paper_content: The paper content.
            status_callback: Optional function to update task status.
            client: The genai client to use.
            llm_model: The model to extract with.

        Returns:
            An instance of the provided Pydantic model.
        """
        prompt = EXTRACT_METADATA_PROMPT_TEMPLATE.format(
        )

        if paper_content and not cache_key:
            prompt = f"Paper Content:\n\n{paper_content}\n\n{prompt}"

        instance = await self.generate_structured(
            prompt, schema=model, cache_key=cache_key, client=client, model=llm_model
        )

        if model == SummaryAndCitations:
            n_citations = len(getattr(instance, "summary_citations", []))
            status_callback(f"Compiled with {n_citations} citations")
        elif model == InstitutionsKeywords:
            keywords = getattr(instance, "keywords", [])
            institutions = getattr(instance, "institutions", [])
            first_keyword = keywords[0] if keywords else ""
            if first_keyword:
                status_callback(
                    f"Building on {first_keyword} context"
                )
            elif institutions:
                institutions = getattr(instance, "institutions", [])
                first_institution = institutions[0] if institutions else ""
                status_callback(
                    f"Adding context from institution: {first_institution}"
                )
            else:
                status_callback("Processing without keyword data")
        elif model == Highlights:
            highlights = getattr(instance, "highlights", [])
            if highlights:
                status_callback(
                    f"Formulated {len(highlights)} annotations"
                )
            else:
                status_callback("No annotations extracted")
        elif model == TitleAuthorsAbstract:
            title = getattr(instance, "title", "")
            status_callback(
                f"Reading {title if title else 'untitled paper'}"
            )
        else:
            status_callback(f"Successfully extracted {model.__name__}")

        return instance

    def _with_model_fallback(
        self, extract: Callable[..., Awaitable[T]], schema: Type[T], job_id: str
    ) -> Callable[..., Awaitable[T]]:
        """Wrap a metadata extraction step so it runs on each model in turn
        while the one before it fails on the provider's side."""

        async def run(**kwargs: Any) -> T:
            async def attempt(i: int, model: ModelEntry) -> T:
                if model.provider != "gemini":
                    # The paper goes inline, with the instructions the Gemini
                    # context cache carries.
                    return await self.generate_structured_responses(
                        f"Paper Content:\n\n{kwargs['paper_content']}\n\n"
                        f"{EXTRACT_METADATA_PROMPT_TEMPLATE}",
                        schema=schema,
                        model=model,
                        system_prompt=SYSTEM_INSTRUCTIONS_CACHE,
                    )
                # A context cache only serves the model it was made for.
                cache_key = kwargs["cache_key"] if i == 0 else None
                return await extract(
                    **{**kwargs, "cache_key": cache_key, "llm_model": model}
                )

            return await self._on_each_model(
                f"Metadata step {schema.__name__} for job {job_id}", attempt
            )

        return run

    async def extract_title_authors_abstract(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: Optional[genai.Client],
        llm_model: ModelEntry,
        cache_key: Optional[str] = None,
    ) -> TitleAuthorsAbstract:
        result = await self._extract_single_metadata_field(
            model=TitleAuthorsAbstract,
            cache_key=cache_key,
            schema=TitleAuthorsAbstract,
            paper_content=paper_content,
            status_callback=status_callback,
            client=client,
            llm_model=llm_model,
        )
        return result

    async def extract_institutions_keywords(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: Optional[genai.Client],
        llm_model: ModelEntry,
        cache_key: Optional[str] = None,
    ) -> InstitutionsKeywords:
        return await self._extract_single_metadata_field(
            model=InstitutionsKeywords,
            cache_key=cache_key,
            schema=InstitutionsKeywords,
            paper_content=paper_content,
            status_callback=status_callback,
            client=client,
            llm_model=llm_model,
        )

    async def extract_summary_and_citations(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: Optional[genai.Client],
        llm_model: ModelEntry,
        cache_key: Optional[str] = None,
    ) -> SummaryAndCitations:
        result = await self._extract_single_metadata_field(
            model=SummaryAndCitations,
            cache_key=cache_key,
            schema=SummaryAndCitations,
            paper_content=paper_content,
            status_callback=status_callback,
            client=client,
            llm_model=llm_model,
        )
        return result

    async def extract_highlights(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: Optional[genai.Client],
        llm_model: ModelEntry,
        cache_key: Optional[str] = None,
    ) -> Highlights:
        return await self._extract_single_metadata_field(
            model=Highlights,
            paper_content=paper_content,
            status_callback=status_callback,
            cache_key=cache_key,
            schema=Highlights,
            client=client,
            llm_model=llm_model,
        )

    async def extract_paper_metadata(
        self,
        paper_content: str,
        job_id: str,  # Add job_id here
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> PaperMetadataExtraction:
        """
        Extract metadata from paper content using LLM.

        Args:
            paper_content: The extracted text content from the PDF
            status_callback: Optional function to update task status

        Returns:
            PaperMetadataExtraction: Extracted metadata
        """
        async with time_it("Extracting paper metadata from LLM", job_id=job_id):
            primary = self.models[0]

            # Create a fresh client for this operation
            client = self._create_client() if self.gemini_model else None
            cache_key: Optional[str] = None

            try:
                # Only Gemini takes a context cache. Caching only pays off (and
                # is only accepted) above the 1024-token floor; for small
                # papers, skip straight to inline.
                if primary.provider != "gemini":
                    cache_key = None
                elif len(paper_content) < CACHE_MIN_CONTENT_CHARS:
                    logger.info(
                        f"Paper content ({len(paper_content)} chars) below cache floor; "
                        f"using inline extraction for job {job_id}"
                    )
                    cache_key = None
                else:
                    try:
                        async with time_it("Creating cache for paper content", job_id=job_id):
                            cache_key = await self.create_cache(paper_content, client, model=primary.model)
                    except Exception as e:
                        # Inline fallback always covers us, so a cache miss is a warning, not a page.
                        logger.warning(f"Failed to create cache, falling back to inline extraction: {_format_api_error(e)}")
                        cache_key = None

                # Run all extraction tasks concurrently
                async with time_it("Running all metadata extraction tasks concurrently", job_id=job_id):
                    tasks = [
                        asyncio.create_task(time_it("Extracting title, authors, and abstract", job_id=job_id)(
                            self._with_model_fallback(
                                self.extract_title_authors_abstract, TitleAuthorsAbstract, job_id
                            )
                        )(
                            paper_content=paper_content,
                            cache_key=cache_key,
                            status_callback=status_callback,
                            client=client,
                        )),
                        asyncio.create_task(time_it("Extracting institutions and keywords", job_id=job_id)(
                            self._with_model_fallback(
                                self.extract_institutions_keywords, InstitutionsKeywords, job_id
                            )
                        )(
                            paper_content=paper_content,
                            cache_key=cache_key,
                            status_callback=status_callback,
                            client=client,
                        )),
                        asyncio.create_task(time_it("Extracting summary and citations", job_id=job_id)(
                            self._with_model_fallback(
                                self.extract_summary_and_citations, SummaryAndCitations, job_id
                            )
                        )(
                            paper_content=paper_content,
                            cache_key=cache_key,
                            status_callback=status_callback,
                            client=client,
                        )),
                        asyncio.create_task(time_it("Extracting highlights", job_id=job_id)(
                            self._with_model_fallback(
                                self.extract_highlights, Highlights, job_id
                            )
                        )(
                            paper_content=paper_content,
                            cache_key=cache_key,
                            status_callback=status_callback,
                            client=client,
                        )),
                    ]

                    # Use shield to prevent task cancellation during cleanup
                    shielded_tasks = [asyncio.shield(task) for task in tasks]
                    results = await asyncio.gather(*shielded_tasks, return_exceptions=True)

                # Process results and handle potential errors
                (
                    title_authors_abstract,
                    institutions_keywords,
                    summary_and_citations,
                    highlights,
                ) = results

                # gather(return_exceptions=True) hands back Exception objects in
                # place of failed results. Without this, getattr() below would
                # silently coerce a failed subtask into empty defaults, masking
                # the real error (e.g. an empty title surfacing downstream as a
                # generic "Failed to extract metadata from PDF"). Log every
                # failure with its traceback so the actual cause is visible.
                subtask_labels = (
                    "title_authors_abstract",
                    "institutions_keywords",
                    "summary_and_citations",
                    "highlights",
                )
                failed_subtasks = [
                    (label, result)
                    for label, result in zip(subtask_labels, results)
                    if isinstance(result, BaseException)
                ]
                if failed_subtasks:
                    # The four subtasks share content/cache/model and differ only by
                    # schema, so a failure common to all of them usually lives in the
                    # shared request. Log that shape (without dumping paper content) so
                    # we can see what an "invalid" request actually looks like — size,
                    # inline-vs-cached path, model, and any odd characters in the text.
                    non_printable = sum(
                        1 for c in paper_content
                        if not c.isprintable() and c not in "\n\r\t"
                    )
                    logger.error(
                        "Metadata extraction failed for job %s [%d/%d subtasks failed]: "
                        "model=%s, path=%s, paper_content_chars=%d, non_printable_chars=%d",
                        job_id,
                        len(failed_subtasks),
                        len(subtask_labels),
                        primary,
                        "inline" if cache_key is None else "cached",
                        len(paper_content),
                        non_printable,
                    )
                for label, result in failed_subtasks:
                    logger.error(
                        f"Metadata subtask '{label}' failed for job {job_id}: {result}",
                        exc_info=result,
                    )

                # Title/authors/abstract is the critical subtask — without it the
                # paper is unusable. Re-raise its real error instead of returning
                # an object with an empty title. The other subtasks can degrade
                # gracefully to their defaults via getattr() below.
                if isinstance(title_authors_abstract, BaseException):
                    raise title_authors_abstract

                # Combine the results into the final metadata object
                return PaperMetadataExtraction(
                    title=getattr(title_authors_abstract, "title", ""),
                    authors=getattr(title_authors_abstract, "authors", []),
                    abstract=getattr(title_authors_abstract, "abstract", ""),
                    institutions=getattr(institutions_keywords, "institutions", []),
                    keywords=getattr(institutions_keywords, "keywords", []),
                    summary=getattr(summary_and_citations, "summary", ""),
                    summary_citations=getattr(
                        summary_and_citations, "summary_citations", []
                    ),
                    highlights=getattr(highlights, "highlights", []),
                    publish_date=getattr(title_authors_abstract, "publish_date", None),
                )

            except Exception as e:
                logger.error(f"Error extracting metadata: {e}", exc_info=True)
                if status_callback:
                    status_callback(f"Error during metadata extraction: {e}")
                raise ValueError(f"Failed to extract metadata: {str(e)}")
            finally:
                if client:
                    if cache_key:
                        await self.delete_cache(cache_key, client)
                    await self._close_client(client)

    async def extract_data_table(
        self,
        columns: List[str],
        file_path: str,
        paper_id: str,
        list_columns: Optional[List[str]] = None,
    ) -> DataTableRow:
        """
        Extract structured data table from paper content.

        Args:
            columns: List of column names for the data table
            file_path: The file path to the PDF
            list_columns: Subset of columns extracted as collections (one
                cited entry per instance found) rather than single values
        Returns:
            str: JSON string representing the data table
        """
        # Create a fresh client with longer timeout since we're sending full PDFs
        client = (
            self._create_client(timeout=self.PDF_TIMEOUT) if self.gemini_model else None
        )
        list_column_set = set(list_columns or [])

        try:
            # Map each column to a safe field name. User-supplied column names can contain
            # quotes, apostrophes, accents, or spaces (e.g. Italian columns), which become
            # fragile JSON property names that the model struggles to generate correctly.
            aliases: Dict[str, str] = {f"col_{i}": col for i, col in enumerate(columns)}

            cols_str = "\n".join(
                f'- {alias}: "{col}"'
                + (" [LIST: one keyed entry per instance found in the paper]" if col in list_column_set else "")
                for alias, col in aliases.items()
            )
            prompt = EXTRACT_COLS_INSTRUCTION.format(
                cols_str=cols_str,
                n_cols=len(columns)
            )

            # The extraction model must only ever produce value + citations —
            # DataTableCellValue also carries fields the calculator owns
            # (entries), which must not appear in the LLM's output schema.
            class ExtractedCell(BaseModel):
                value: str
                citations: List[ResponseCitation] = []

            class ExtractedEntry(BaseModel):
                key: str = Field(
                    description=(
                        "Label identifying which instance this entry belongs to "
                        "(model name, dataset, condition, etc.). Empty string if "
                        "the paper gives no such label."
                    )
                )
                value: str
                citations: List[ResponseCitation] = []

            # Create the dynamic schema that matches DataTableRow structure.
            # Scalar columns map to one cell; list columns to a list of cells.
            field_definitions: Dict[str, Any] = {
                alias: (
                    (List[ExtractedEntry], Field(description=f"One keyed entry per instance found for column: {col!r}"))
                    if col in list_column_set
                    else (ExtractedCell, Field(description=f"Value and citations for column: {col!r}"))
                )
                for alias, col in aliases.items()
            }

            # Create the values model that enforces all column names as required fields
            ValuesModel = create_model(
                'ValuesModel',
                __config__=ConfigDict(),  # Prevent extra fields
                **field_definitions
            )

            async def attempt(i: int, model: ModelEntry) -> BaseModel:
                if model.provider != "gemini":
                    return await self.generate_structured_responses(
                        prompt, schema=ValuesModel, model=model, file_path=file_path
                    )
                return await self.generate_structured(
                    prompt,
                    schema=ValuesModel,
                    model=model,
                    file_path=file_path,
                    client=client,
                )

            values_instance = await self._on_each_model(
                f"Data table extraction for paper {paper_id}", attempt
            )

            # Map aliased fields back to the original column names.
            values_dict: Dict[str, DataTableCellValue] = {}
            for alias, col in aliases.items():
                extracted = getattr(values_instance, alias)
                if col in list_column_set:
                    entries = [
                        CellEntry(
                            value=e.value,
                            key=e.key.strip() or None,
                            citations=e.citations,
                        )
                        for e in extracted
                        if e.value.strip() and e.value.strip().upper() != "N/A"
                    ]
                    values_dict[col] = DataTableCellValue(
                        value="; ".join(
                            f"{e.key}: {e.value}" if e.key else e.value for e in entries
                        )
                        if entries
                        else "N/A",
                        citations=[],
                        entries=entries,
                    )
                else:
                    values_dict[col] = DataTableCellValue(
                        value=extracted.value, citations=extracted.citations
                    )

            # Create and return the DataTableRow
            return DataTableRow(
                paper_id=paper_id,
                values=values_dict
            )
        except Exception as e:
            logger.error(f"Error extracting data table: {str(e)}", exc_info=True)
            raise ValueError(f"Failed to extract DT for paper {paper_id}: {str(e)}")
        finally:
            if client:
                await self._close_client(client)


# Create a single instance to use throughout the application
llm_client = PaperOperations(models_from_env(), api_key=os.getenv("GOOGLE_API_KEY"))
