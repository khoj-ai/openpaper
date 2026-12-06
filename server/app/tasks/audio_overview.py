import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import UUID

from app.database.crud.audio_overview_crud import (
    AudioOverviewCreate,
    audio_overview_crud,
    audio_overview_job_crud,
)
from app.database.crud.paper_crud import paper_crud
from app.database.crud.projects.project_crud import project_crud
from app.database.database import SessionLocal
from app.database.models import ConversableType, JobStatus
from app.database.telemetry import track_event
from app.llm.operations import operations
from app.llm.speech import speaker
from app.schemas.responses import AudioOverviewForLLM
from app.schemas.user import CurrentUser

logger = logging.getLogger(__name__)


async def generate_audio_overview(
    user: CurrentUser,
    audio_overview_job_id: UUID,
    paper_id: Optional[UUID] = None,
    project_id: Optional[UUID] = None,
    additional_instructions: Optional[str] = None,
    length: Optional[Literal["short", "medium", "long"]] = "medium",
    voice: Literal[
        "alloy",
        "ash",
        "ballad",
        "coral",
        "echo",
        "fable",
        "onyx",
        "nova",
        "sage",
        "shimmer",
        "verse",
    ] = "nova",
) -> None:
    """
    Generate an audio overview for a paper by creating a narrative summary
    and converting it to speech.

    Creates its own DB session to avoid stale session issues in background tasks.
    """

    start_time = datetime.now(timezone.utc)
    assert paper_id or project_id, "Either paper_id or project_id must be provided"

    # Create a fresh DB session for the background task instead of reusing the
    # request-scoped session, which may be closed by the time this runs.
    db = SessionLocal()

    try:

        # Update job status to running
        await asyncio.to_thread(
            audio_overview_job_crud.update_status,
            db,
            job_id=audio_overview_job_id,
            status=JobStatus.RUNNING,
            current_user=user,
            status_message="Starting audio generation",
        )

        logger.info(
            f"Starting audio overview generation for paper/project {paper_id or project_id}"
        )

        conversable_title: str = ""

        # Step 1: Generate narrative summary
        narrative_summary: Optional[AudioOverviewForLLM] = None

        if paper_id:
            # Get paper details for title
            paper = await asyncio.to_thread(
                paper_crud.get, db, id=str(paper_id), user=user
            )
            if not paper:
                raise ValueError(f"Paper with ID {paper_id} not found")
            conversable_title = str(paper.title) or "Untitled Paper"

            await asyncio.to_thread(
                audio_overview_job_crud.update_status_message,
                db,
                job_id=audio_overview_job_id,
                status_message="Analyzing paper",
                current_user=user,
            )

            logger.info(f"Generating narrative summary for paper {paper_id}")

            narrative_summary = await asyncio.to_thread(
                operations.create_narrative_summary,
                paper_id=str(paper_id),
                user=user,
                length=length,
                additional_instructions=additional_instructions,
                db=db,
            )
        elif project_id:
            project = await asyncio.to_thread(
                project_crud.get, db, id=str(project_id), user=user
            )

            if not project:
                raise ValueError(f"Project with ID {project_id} not found")
            conversable_title = (
                f"{project.title} - {project.description}" or "Untitled Project"
            )

            await asyncio.to_thread(
                audio_overview_job_crud.update_status_message,
                db,
                job_id=audio_overview_job_id,
                status_message="Searching and analyzing papers",
                current_user=user,
            )

            logger.info(f"Generating narrative summary for project {project_id}")

            narrative_summary = await operations.create_multi_paper_narrative_summary(
                project_id=str(project_id),
                length=length,
                current_user=user,
                additional_instructions=additional_instructions,
                db=db,
            )

        if not narrative_summary or not narrative_summary.summary:
            raise ValueError("Failed to generate narrative summary")

        logger.info(
            f"Generated narrative summary ({len(narrative_summary.summary)} characters)"
        )

        await asyncio.to_thread(
            audio_overview_job_crud.update_status_message,
            db,
            job_id=audio_overview_job_id,
            status_message="Transcript generated",
            current_user=user,
        )

        # Track event creation of narrative summary
        track_event(
            "narrative_summary_generated",
            properties={
                "paper_id": paper_id or project_id,
                "project_id": project_id,
                "summary_length": len(narrative_summary.summary),
                "job_id": str(audio_overview_job_id),
                "num_citations": len(narrative_summary.citations),
            },
            user_id=str(user.id),
        )

        # Strip any citation syntax from the summary before passing it to the TTS using a regex
        cleaned_narration = re.sub(
            r"\s*\[\^[\d]+(?:,\s*\^[\d]+)*\]", "", narrative_summary.summary
        ).strip()

        # Step 2: Convert summary to speech
        await asyncio.to_thread(
            audio_overview_job_crud.update_status_message,
            db,
            job_id=audio_overview_job_id,
            status_message="Converting to audio",
            current_user=user,
        )

        logger.info(f"Converting summary to speech with voice: {voice}")

        # Run synchronous TTS in a thread pool to avoid blocking the event loop
        object_key, file_url = await asyncio.to_thread(
            speaker.generate_speech_from_text,
            title=conversable_title,
            text=cleaned_narration,
            voice=voice,
        )

        if not object_key:
            raise ValueError("Failed to generate speech audio")

        logger.info(f"Generated speech audio: {object_key}")

        await asyncio.to_thread(
            audio_overview_job_crud.update_status_message,
            db,
            job_id=audio_overview_job_id,
            status_message="Saving audio overview",
            current_user=user,
        )

        # Step 3: Create AudioOverview record
        audio_overview_data = AudioOverviewCreate(
            conversable_id=paper_id or project_id,  # type: ignore
            conversable_type=(
                ConversableType.PAPER if paper_id else ConversableType.PROJECT
            ),
            s3_object_key=object_key,
            transcript=narrative_summary.summary,
            citations=narrative_summary.citations,
            title=narrative_summary.title or conversable_title,
        )

        audio_overview = await asyncio.to_thread(
            audio_overview_crud.create,
            db,
            obj_in=audio_overview_data,
            current_user=user,
        )

        logger.info(f"Created AudioOverview record: {audio_overview.id}")

        # Step 4: Update job status to completed
        await asyncio.to_thread(
            audio_overview_job_crud.update_status,
            db,
            job_id=audio_overview_job_id,
            status=JobStatus.COMPLETED,
            current_user=user,
            status_message="Completed",
        )

        logger.info(
            f"Successfully completed audio overview generation for paper/project {paper_id or project_id}"
        )

        track_event(
            "audio_overview_completed",
            properties={
                "success": True,
                "job_id": str(audio_overview_job_id),
                "time_taken": (datetime.now(timezone.utc) - start_time).total_seconds(),
            },
            user_id=str(user.id),
        )

    except Exception as e:
        logger.error(
            f"Error generating audio overview for paper/project {paper_id or project_id}: {str(e)}",
            exc_info=True,
        )

        # Update job status to failed
        try:
            await asyncio.to_thread(
                audio_overview_job_crud.update_status,
                db,
                job_id=audio_overview_job_id,
                status=JobStatus.FAILED,
                current_user=user,
                # The exception text carries provider diagnostics (finish
                # reasons, model ids) that render verbatim in the job card;
                # the traceback above is where they belong.
                status_message="Failed to generate audio overview. Please try again.",
            )
            track_event(
                "audio_overview_failed",
                properties={
                    "success": False,
                    "job_id": str(audio_overview_job_id),
                    "time_taken": (
                        datetime.now(timezone.utc) - start_time
                    ).total_seconds(),
                },
                user_id=str(user.id),
            )

        except Exception as update_error:
            logger.error(f"Failed to update job status to failed: {str(update_error)}")

        # Deliberately not re-raised. This runs as a FastAPI background task,
        # so the only thing left to catch it is uvicorn, which logged the
        # traceback a second time as "Exception in ASGI application" after the
        # 202 had already gone out. The failure is recorded above, in the log
        # with its traceback and on the job the client polls.

    finally:
        db.close()


async def generate_audio_overview_async(
    user: CurrentUser,
    audio_overview_job_id: UUID,
    paper_id: Optional[UUID] = None,
    project_id: Optional[UUID] = None,
    additional_instructions: Optional[str] = None,
    voice: Literal[
        "alloy",
        "ash",
        "ballad",
        "coral",
        "echo",
        "fable",
        "onyx",
        "nova",
        "sage",
        "shimmer",
        "verse",
    ] = "nova",
    length: Optional[Literal["short", "medium", "long"]] = "medium",
    **kwargs,
) -> None:
    """
    Async wrapper for generate_audio_overview function.
    Useful for background task processing.

    Accepts and ignores extra kwargs (e.g. db) for backward compatibility
    with callers that still pass a db session.
    """
    return await generate_audio_overview(
        paper_id=paper_id,
        project_id=project_id,
        user=user,
        audio_overview_job_id=audio_overview_job_id,
        additional_instructions=additional_instructions,
        voice=voice,
        length=length,
    )
