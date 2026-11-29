"""
Simplified LLM client for metadata extraction.
"""
import json
import logging
import os
import re
import io
import asyncio
import random
import httpx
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

from pydantic import BaseModel, ValidationError, create_model, Field, ConfigDict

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
from src.utils import retry_llm_operation, time_it

logger = logging.getLogger(__name__)


def _format_api_error(e: Exception) -> Any:
    """Pull the concise 'error' payload out of a genai API error for logging.

    google-genai's APIError stores the raw response JSON on `.details` (see
    errors.py) and stringifies as "<code> <status>. <details>", so the full
    payload is what bloats the logs. When `.details` is a dict, return its
    'error' value; otherwise (e.g. httpx.TimeoutException, or no 'error' key)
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
    """Make a JSON schema meet OpenAI's strict structured outputs: every object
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
    if isinstance(e, httpx.TimeoutException):
        return True
    if isinstance(e, ServerError):
        return True
    if isinstance(e, APIError):
        return getattr(e, "code", None) in RETRYABLE_STATUS_CODES
    return False


# Constants
DEFAULT_CHAT_MODEL = "gemini-3.8-flash"
FAST_CHAT_MODEL = "gemini-3.5-flash-lite"

# A metadata step that keeps failing on Gemini's side gets one more attempt on
# this model (see _with_model_fallback): OpenAI's, which a Gemini-wide outage
# doesn't reach, or Gemini's default model when no OpenAI key is set.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
METADATA_FALLBACK_MODEL = "gpt-6-luna" if OPENAI_API_KEY else DEFAULT_CHAT_MODEL
if not OPENAI_API_KEY:
    logger.warning(
        f"OPENAI_API_KEY is not set; metadata extraction falls back to "
        f"{DEFAULT_CHAT_MODEL} instead of OpenAI"
    )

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


class AsyncLLMClient:
    """
    A simple LLM client for metadata extraction.
    This is a placeholder implementation that would need to be replaced
    with actual LLM API calls (OpenAI, Anthropic, Google, etc.)
    """

    DEFAULT_TIMEOUT = 90_000  # 90s for text/cached operations
    PDF_TIMEOUT = 120_000    # 120s for PDF file operations

    def __init__(
        self,
        api_key: str,
        default_model: Optional[str] = None,
    ):
        self.api_key = api_key
        self.default_model: str = default_model or DEFAULT_CHAT_MODEL

    def _create_client(self, timeout: int = DEFAULT_TIMEOUT) -> genai.Client:
        """Create a fresh client instance for thread-safe concurrent calls."""
        if not self.api_key:
            raise ValueError("API key is not set")
        return genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(timeout=timeout),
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

    async def count_tokens(self, text: str, model: Optional[str] = None) -> int:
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
                model=model or self.default_model,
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

    async def create_cache(self, cache_content: str, client: genai.Client, model: Optional[str] = None) -> str:
        """Create a cache entry for the given content.

        Args:
            cache_content (str): The content to cache.
            client: The genai client to use.
            model: Optional model override. Defaults to self.default_model.

        Returns:
            str: The cache key for the stored content.
        """
        cached_content = await client.aio.caches.create(
            model=model or self.default_model,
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

    async def create_file_cache(
        self,
        file_path: str,
        client: genai.Client,
        system_instructions: Optional[str] = None,
    ):
        """Create a cache entry for the given file.

        Args:
            file_path (str): The path to the file to cache.
            client: The genai client to use.

        Returns:
            str: The cache key for the stored file.
        """
        # Read the file content
        with open(file_path, 'rb') as f:
            file_content = f.read()

        doc_io = io.BytesIO(file_content)
        document = await client.aio.files.upload(
            file=doc_io,
            config=types.UploadFileConfig(
                mime_type='application/pdf',
            )
        )

        cached_content = await client.aio.caches.create(
            model=self.default_model,
            config=types.CreateCachedContentConfig(
                contents=document,
                display_name="Paper Metadata Cache",
                ttl=f"{CACHE_TTL_SECONDS}s",
                system_instruction=system_instructions or SYSTEM_INSTRUCTIONS_CACHE
            ),
        )

        if cached_content and cached_content.name:
            logger.info(f"File cache created successfully: {cached_content.name}")
        else:
            logger.error("Failed to create cache entry")
            raise ValueError("Cache creation failed")

        return cached_content.name

    async def generate_content(
        self,
        prompt: str,
        image_bytes: Optional[bytes] = None,
        image_mime_type: Optional[str] = None,
        cache_key: Optional[str] = None,
        model: Optional[str] = None,
        schema: Optional[Type[BaseModel]] = None,
        file_path: Optional[str] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        client: Optional[genai.Client] = None,
    ) -> str:
        """
        Generate content using the LLM with automatic retry and exponential backoff.

        Args:
            prompt: The prompt to send to the LLM
            model: Optional specific model to use, defaults to self.default_model
            max_retries: Maximum number of retry attempts (default: 3)
            base_delay: Base delay in seconds for exponential backoff (default: 1.0)
            client: Optional client to use (for concurrent calls)

        Returns:
            str: The generated content from the LLM
        """
        if not client:
            raise ValueError("Client is required for generate_content")

        if not model:
            model = self.default_model

        parts = []
        if image_bytes:
            parts.append(types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type or 'image/png'))

        if file_path:
            with open(file_path, "rb") as f:
                file_data = f.read()
            parts.append(types.Part.from_bytes(data=file_data, mime_type='application/pdf'))


        parts.append(types.Part.from_text(text=prompt))

        config = types.GenerateContentConfig(
            cached_content=cache_key
        )

        if schema:
            config.response_mime_type = 'application/json'
            config.response_schema = schema.model_json_schema()

        last_exception: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=types.Content(
                        role='user',
                        parts=parts
                    ),
                    config=config
                )

                if response and response.text:
                    return response.text

                raise ValueError("No content generated from LLM response")

            except (ServerError, ClientError, APIError, httpx.TimeoutException) as e:
                last_exception = e
                if not _is_retryable(e):
                    logger.error(f"Non-retryable LLM API error for generate_content: {_format_api_error(e)}")
                    break
                if attempt < max_retries:
                    # Exponential backoff with jitter
                    backoff_time = base_delay * (2 ** attempt) * (0.5 + 0.5 * random.random())
                    logger.warning(
                        f"LLM API error (attempt {attempt + 1}/{max_retries + 1}): {_format_api_error(e)}. "
                        f"Retrying in {backoff_time:.2f}s"
                    )
                    await asyncio.sleep(backoff_time)
                else:
                    logger.error(f"All {max_retries + 1} attempts failed for generate_content: {_format_api_error(e)}")

        # If we reach here, all retries failed
        raise last_exception or ValueError("Failed to generate content after all retries")

    async def generate_structured(
        self,
        prompt: str,
        schema: Type[T],
        client: genai.Client,
        model: Optional[str] = None,
        file_path: Optional[str] = None,
        cache_key: Optional[str] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
    ) -> T:
        """
        Generate content constrained to a Pydantic schema and return a validated instance.

        Prefers the SDK's parsed object (response.parsed); falls back to parsing the raw
        response text. Retries on transport errors as well as parse/validation failures,
        adding a corrective instruction on retry. Logs the raw response if all attempts fail.
        """
        if not client:
            raise ValueError("Client is required for generate_structured")

        if not model:
            model = self.default_model

        base_parts = []
        if file_path:
            with open(file_path, "rb") as f:
                file_data = f.read()
            base_parts.append(types.Part.from_bytes(data=file_data, mime_type='application/pdf'))
        base_parts.append(types.Part.from_text(text=prompt))

        # Passing the Pydantic class (not model_json_schema()) lets the SDK populate response.parsed.
        config = types.GenerateContentConfig(
            cached_content=cache_key,
            response_mime_type='application/json',
            response_schema=schema,
        )

        last_exception: Optional[Exception] = None
        last_raw: Optional[str] = None

        for attempt in range(max_retries + 1):
            parts = list(base_parts)
            if attempt > 0 and last_raw is not None:
                parts.append(types.Part.from_text(
                    text=(
                        "Your previous response could not be parsed as valid JSON. "
                        "Respond with ONLY a single JSON object matching the schema — "
                        "no prose, no markdown code fences, and properly escape any quotes inside string values."
                    )
                ))

            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=types.Content(role='user', parts=parts),
                    config=config,
                )

                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, schema):
                    return parsed

                last_raw = response.text if response else None
                if not last_raw:
                    raise ValueError("No content generated from LLM response")

                response_json = JSONParser.validate_and_extract_json(last_raw)
                return schema.model_validate(response_json)

            except (ServerError, ClientError, APIError, httpx.TimeoutException) as e:
                last_exception = e
                if not _is_retryable(e):
                    logger.error(
                        f"Non-retryable LLM API error for generate_structured "
                        f"({schema.__name__}): {_format_api_error(e)}"
                    )
                    break
                if attempt < max_retries:
                    backoff_time = base_delay * (2 ** attempt) * (0.5 + 0.5 * random.random())
                    logger.warning(
                        f"LLM API failed (attempt {attempt + 1}/{max_retries + 1}): {_format_api_error(e)}. "
                        f"Retrying in {backoff_time:.2f}s"
                    )
                    await asyncio.sleep(backoff_time)
                else:
                    # Warn: the caller decides whether this is final, and
                    # metadata extraction still has a fallback model to try.
                    logger.warning(f"All {max_retries + 1} attempts failed for generate_structured: {_format_api_error(e)}")
            except (ValueError, ValidationError) as e:
                last_exception = e
                if attempt < max_retries:
                    backoff_time = base_delay * (2 ** attempt) * (0.5 + 0.5 * random.random())
                    logger.warning(
                        f"Structured parse failed for {schema.__name__} "
                        f"(attempt {attempt + 1}/{max_retries + 1}): {e}. Retrying in {backoff_time:.2f}s"
                    )
                    await asyncio.sleep(backoff_time)
                else:
                    logger.error(
                        f"All {max_retries + 1} attempts failed to parse structured response for "
                        f"{schema.__name__}. Raw response (first 1000 chars): {(last_raw or '')[:1000]!r}"
                    )

        raise last_exception or ValueError("Failed to generate structured content after all retries")


class PaperOperations(AsyncLLMClient):
    """
    Simplified LLM client for metadata extraction.
    This is a placeholder implementation that would need to be replaced
    with actual LLM API calls (OpenAI, Anthropic, Google, etc.)
    """

    def __init__(self, api_key: str, default_model: Optional[str] = None):
        """Initialize the LLM client for paper operations."""
        super().__init__(api_key, default_model=default_model)

    async def count_metadata_prompt_tokens(self, paper_content: str) -> int:
        """Token count for `paper_content` as the metadata extraction model sees it.

        Keeps the choice of extraction model (and therefore of tokenizer) inside
        this client, so callers can ask "does this fit?" without knowing it.
        """
        return await self.count_tokens(paper_content, model=FAST_CHAT_MODEL)

    async def _extract_single_metadata_field(
        self,
        model: Type[T],
        paper_content: str,
        schema: Type[BaseModel],
        status_callback: Callable[[str], None],
        client: genai.Client,
        cache_key: Optional[str] = None,
        llm_model: Optional[str] = None,
    ) -> T:
        """
        Helper function to extract a single metadata field.

        Args:
            model: The Pydantic model for the data to extract.
            paper_content: The paper content.
            status_callback: Optional function to update task status.
            client: The genai client to use.
            llm_model: Optional LLM model override.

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
        """Wrap a metadata extraction step so that, once its retries run out on
        an error that is Gemini's rather than the request's (5xx, 429, timeout),
        it runs once more on METADATA_FALLBACK_MODEL.
        """

        async def run(**kwargs: Any) -> T:
            try:
                return await extract(**kwargs)
            except Exception as e:
                if not _is_retryable(e):
                    raise
                logger.warning(
                    f"Metadata step {schema.__name__} failed on {kwargs.get('llm_model')} "
                    f"for job {job_id}: {_format_api_error(e)}. "
                    f"Retrying on {METADATA_FALLBACK_MODEL}"
                )
            if OPENAI_API_KEY:
                return await self._extract_with_openai(schema, kwargs["paper_content"])
            # Inline, since a context cache only serves the model it was made for.
            return await extract(
                **{**kwargs, "cache_key": None, "llm_model": METADATA_FALLBACK_MODEL}
            )

        return run

    async def _extract_with_openai(self, schema: Type[T], paper_content: str) -> T:
        """Extract one metadata step on METADATA_FALLBACK_MODEL. The paper goes
        inline, with the same instructions the Gemini context cache carries."""
        async with AsyncOpenAI(api_key=OPENAI_API_KEY) as client:
            response = await client.chat.completions.create(
                model=METADATA_FALLBACK_MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_INSTRUCTIONS_CACHE},
                    {
                        "role": "user",
                        "content": f"Paper Content:\n\n{paper_content}\n\n{EXTRACT_METADATA_PROMPT_TEMPLATE}",
                    },
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema.__name__,
                        "strict": True,
                        "schema": _strict_json_schema(schema.model_json_schema()),
                    },
                },
            )
        return schema.model_validate_json(response.choices[0].message.content or "")

    @retry_llm_operation(max_retries=3, delay=1.0)
    async def extract_title_authors_abstract(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: genai.Client,
        cache_key: Optional[str] = None,
        llm_model: Optional[str] = None,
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

    @retry_llm_operation(max_retries=3, delay=1.0)
    async def extract_institutions_keywords(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: genai.Client,
        cache_key: Optional[str] = None,
        llm_model: Optional[str] = None,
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

    @retry_llm_operation(max_retries=3, delay=1.0)
    async def extract_summary_and_citations(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: genai.Client,
        cache_key: Optional[str] = None,
        llm_model: Optional[str] = None,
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

    @retry_llm_operation(max_retries=3, delay=1.0)
    async def extract_highlights(
        self,
        paper_content: str,
        status_callback: Callable[[str], None],
        client: genai.Client,
        cache_key: Optional[str] = None,
        llm_model: Optional[str] = None,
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
            extraction_model = FAST_CHAT_MODEL

            # Create a fresh client for this operation
            client = self._create_client()
            cache_key: Optional[str] = None

            try:
                # Caching only pays off (and is only accepted by Gemini) above the
                # 1024-token floor; for small papers, skip straight to inline.
                if len(paper_content) < CACHE_MIN_CONTENT_CHARS:
                    logger.info(
                        f"Paper content ({len(paper_content)} chars) below cache floor; "
                        f"using inline extraction for job {job_id}"
                    )
                    cache_key = None
                else:
                    try:
                        async with time_it("Creating cache for paper content", job_id=job_id):
                            cache_key = await self.create_cache(paper_content, client, model=extraction_model)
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
                            llm_model=extraction_model,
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
                            llm_model=extraction_model,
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
                            llm_model=extraction_model,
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
                            llm_model=extraction_model,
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
                        extraction_model or self.default_model,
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
        client = self._create_client(timeout=self.PDF_TIMEOUT)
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

            values_instance = await self.generate_structured(
                prompt,
                schema=ValuesModel,
                model=self.default_model,
                file_path=file_path,
                client=client,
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
            await self._close_client(client)


# Create a single instance to use throughout the application
api_key = os.getenv("GOOGLE_API_KEY")

if not api_key:
    raise ValueError("GOOGLE_API_KEY environment variable is not set")

llm_client = PaperOperations(api_key=api_key, default_model=DEFAULT_CHAT_MODEL)
fast_llm_client = PaperOperations(api_key=api_key, default_model=FAST_CHAT_MODEL)
