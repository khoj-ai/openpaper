import json
import logging
import os
import random
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional, cast

from app.auth.dependencies import get_admin_user, get_current_user, get_required_user
from app.auth.email import email_auth_client
from app.auth.google import GoogleTokenError, google_auth_client
from app.auth.turnstile import passes_turnstile
from app.auth.utils import clear_session_cookie, normalize_email, set_session_cookie
from app.auth.zotero import zotero_auth_client
from app.database.crud.annotation_crud import annotation_crud
from app.database.crud.email_signin_crud import email_signin_crud
from app.database.crud.google_oauth_crud import ClaimOutcome, google_oauth_state_crud
from app.database.crud.highlight_crud import highlight_crud
from app.database.crud.message_crud import message_crud
from app.database.crud.paper_crud import paper_crud
from app.database.crud.projects.project_role_invitation_crud import (
    project_role_invitation_crud,
)
from app.database.crud.subscription_crud import subscription_crud
from app.database.crud.user_crud import user as user_crud
from app.database.crud.zotero_crud import zotero_crud
from app.database.crud.zotero_import_crud import zotero_import_crud
from app.database.database import get_db
from app.database.models import PaperStatus, Project
from app.database.models import Session as DBSession
from app.database.models import User
from app.database.telemetry import track_event
from app.helpers.abuse_detection import check_signup_abuse, send_abuse_alert
from app.helpers.email import (
    CLIENT_DOMAIN,
    add_to_default_audience,
    send_onboarding_email,
    send_project_invite_email,
)
from app.schemas.ids import UUIDStr
from app.schemas.user import CurrentUser, UserCreateWithProvider, UserUpdate
from app.schemas.zotero import (
    ZoteroConnectResponse,
    ZoteroDisconnectResponse,
    ZoteroStatusResponse,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

auth_router = APIRouter()

client_domain = os.getenv("CLIENT_DOMAIN", "http://localhost:3000")
api_domain = os.getenv("API_DOMAIN", "http://localhost:8000")


class AuthResponse(BaseModel):
    """Response model for auth routes."""

    success: bool
    message: str
    user: Optional[CurrentUser] = None
    newly_created: bool = False
    needs_name: bool = False


class ProfileUpdateRequest(BaseModel):
    """Request model for profile update."""

    name: str


@auth_router.get("/me", response_model=AuthResponse)
async def get_me(
    current_user: Optional[CurrentUser] = Depends(get_current_user),
):
    """Get the current user."""
    if not current_user:
        return AuthResponse(success=False, message="Not authenticated")

    # Track the event of fetching user details
    track_event("user_details_fetched", user_id=str(current_user.id))
    return AuthResponse(success=True, message="User found", user=current_user)


@auth_router.patch("/profile", response_model=AuthResponse)
def update_profile(
    request: ProfileUpdateRequest,
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
):
    """Update the current user's profile."""
    name = request.name.strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Name cannot be empty",
        )

    db_user = user_crud.get(db=db, id=current_user.id)
    if not db_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    user_crud.update(db=db, db_obj=db_user, obj_in=UserUpdate(name=name))
    db.refresh(db_user)

    is_user_active = subscription_crud.is_user_active(db, db_user)
    updated_current_user = CurrentUser(
        id=uuid.UUID(str(db_user.id)),
        email=str(db_user.email),
        name=str(db_user.name) if db_user.name else None,
        is_admin=bool(db_user.is_admin),
        picture=str(db_user.picture) if db_user.picture else None,
        is_email_verified=bool(db_user.is_email_verified),
        is_active=is_user_active,
        is_blocked=bool(db_user.is_blocked),
    )

    return AuthResponse(
        success=True,
        message="Profile updated successfully",
        user=updated_current_user,
    )


@auth_router.get("/topics")
def get_topics(
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
):
    """
    Get the list of topics for the current user.
    This can be used to fetch user-specific topics or general topics.
    """
    topics = paper_crud.get_topics(db, user=current_user)
    # randomly shuffle the topics
    random.shuffle(topics)

    return Response(
        content=json.dumps(topics),
        status_code=200,
        media_type="application/json",
    )


@auth_router.get("/logout")
def logout(
    response: Response,
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
    all_devices: bool = Query(False),
):
    """Logout the current user."""
    if all_devices and current_user:
        # Revoke all user sessions
        user_crud.revoke_all_sessions(db=db, user_id=current_user.id)
    else:
        # Get token from cookie (handled in auth dependency)
        token = response.headers.get("Set-Cookie")
        if token:
            # Revoke this specific session
            user_crud.revoke_session(db=db, token=token)

    # Clear the session cookie
    clear_session_cookie(response)

    return AuthResponse(success=True, message="Logged out successfully")


def _login_error_redirect(reason: str) -> RedirectResponse:
    """Send the user back to the login page with a nameable reason."""
    return RedirectResponse(
        url=f"{client_domain}/login?error={reason}", status_code=status.HTTP_302_FOUND
    )


def _signed_in_redirect(session: DBSession, welcome: bool) -> RedirectResponse:
    """The post-sign-in redirect, with the session cookie attached."""
    redirect_url = f"{client_domain}/auth/callback?success=true"
    if welcome:
        redirect_url += "&welcome=true"

    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)
    set_session_cookie(
        response, token=str(session.token), expires_at=session.expires_at  # type: ignore[arg-type]
    )
    # Set a header that the frontend can use to detect successful auth
    response.headers["X-Auth-Success"] = "true"
    return response


@auth_router.get("/google/login")
def google_login(db: Session = Depends(get_db)):
    """Start Google OAuth flow."""
    # This route is unauthenticated, so it is the only place state rows build
    # up. Clearing them here keeps the table bounded without a separate job.
    google_oauth_state_crud.delete_stale(db)

    # Generate a random state for security
    state = secrets.token_urlsafe(32)
    google_oauth_state_crud.create(db, state=state)

    # Get the authorization URL
    auth_url = google_auth_client.get_auth_url(state=state)

    return {"auth_url": auth_url}


@auth_router.get("/google/callback", response_class=RedirectResponse)
def google_callback(
    request: Request,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Handle Google OAuth callback.

    Every parameter is optional because we do not control who calls this. Google
    sends `error` instead of `code` when the user declines at the consent
    screen, and link scanners re-fetch the URL with a code that has already been
    spent. Requiring `code` turned both into a raw 422.
    """
    # The user declined, or Google refused before ever issuing a code.
    if error:
        logger.info(
            f"Google sign-in did not complete at the consent screen: {error}",
            extra={"google_error": error},
        )
        reason = "login_cancelled" if error == "access_denied" else "callback_failed"
        return _login_error_redirect(reason)

    if not state or not code:
        logger.warning(
            "Google callback arrived without the parameters to act on",
            extra={"has_code": bool(code), "has_state": bool(state)},
        )
        return _login_error_redirect("missing_code")

    claim = google_oauth_state_crud.claim(db, state=state)

    if claim.outcome is ClaimOutcome.UNKNOWN:
        # A state we never issued, or one we issued long enough ago that it has
        # aged out of retention. Either way there is nothing safe to exchange.
        logger.warning("Google callback carried a state we did not issue")
        return _login_error_redirect("callback_failed")

    if claim.outcome is ClaimOutcome.EXPIRED:
        logger.info("Google callback arrived after its state expired")
        return _login_error_redirect("login_expired")

    if claim.outcome is ClaimOutcome.REPLAY:
        # Somebody already exchanged this code — usually a prefetcher or link
        # scanner that followed the redirect before the browser did. Hand over
        # the session that exchange produced instead of spending the code again
        # against Google, which would only earn an invalid_grant.
        record = claim.record
        replay_session = (
            user_crud.get_session_by_id(db, session_id=record.session_id)  # type: ignore[arg-type]
            if record is not None and record.session_id is not None
            else None
        )
        if replay_session is None:
            logger.warning(
                "Replayed Google callback had no session to hand back",
                extra={"had_session_id": bool(record and record.session_id)},
            )
            return _login_error_redirect("callback_failed")

        logger.info("Serving a replayed Google callback from the existing session")
        return _signed_in_redirect(
            replay_session, welcome=bool(record.was_new_user)  # type: ignore[union-attr]
        )

    assert claim.record is not None  # CLAIMED always carries its row
    oauth_state = claim.record

    try:
        # Exchange the code for a token
        try:
            token_data = google_auth_client.get_token(code)
        except GoogleTokenError as e:
            if e.is_caller_fault:
                # Nothing is broken on our side: the code was already spent,
                # expired, or malformed. Logged at WARNING so it stops competing
                # with real faults in the error stream, with Google's own answer
                # kept verbatim so the specific cause stays recoverable.
                logger.warning(
                    f"Google refused the authorization code: {e.error}",
                    extra=e.log_fields(),
                )
            else:
                # invalid_client, unauthorized_client, a 5xx or a network
                # failure — our configuration or Google itself. The code was
                # never spent, so let a retry through.
                logger.error(
                    f"Could not exchange the Google authorization code: {e.error}",
                    extra=e.log_fields(),
                )
                google_oauth_state_crud.release(db, record=oauth_state)
            return _login_error_redirect("authentication_error")

        # Get user info from Google
        user_info = google_auth_client.get_user_info(token_data["access_token"])
        if not user_info:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Failed to get user info",
            )

        # Check if user exists with a different provider
        existing_user = user_crud.get_by_email_and_provider(
            db, email=user_info.email, provider="google"
        )
        user_with_different_provider = user_crud.get_by_email(db, email=user_info.email)

        if user_with_different_provider and not existing_user:
            # User exists but with a different provider - redirect with specific error
            return _login_error_redirect("different_provider")

        # Create or update user
        user_data = UserCreateWithProvider(
            email=user_info.email,
            name=user_info.name,
            picture=user_info.picture,
            locale=user_info.locale,
            auth_provider="google",
            provider_user_id=user_info.id,
        )

        db_user, newly_created = user_crud.upsert_with_provider(db=db, obj_in=user_data)

        if not db_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found after creation",
            )

        # Track user signup event
        if newly_created:
            add_to_default_audience(
                email=str(db_user.email), name=str(db_user.name) or None
            )
            send_onboarding_email(
                email=str(db_user.email), name=str(db_user.name) or None
            )
            track_event(
                "user_signup",
                properties={"auth_provider": "google"},
                user_id=str(db_user.id),
            )

            # Check for suspected signup abuse
            try:
                abuse_matches = check_signup_abuse(db, db_user)
                if abuse_matches:
                    send_abuse_alert(db_user, abuse_matches)
            except Exception as e:
                logger.error(f"Error during abuse check: {e}", exc_info=True)

        # Create a new session
        user_agent = request.headers.get("user-agent")
        client_host = request.client.host if request.client else None

        session = user_crud.create_session(
            db=db,
            user_id=db_user.id,  # type: ignore
            user_agent=user_agent,
            ip_address=client_host,
        )

        # Recorded before responding so a replay arriving moments from now has
        # a session to be handed rather than a signed-out page.
        google_oauth_state_crud.attach_session(
            db,
            record=oauth_state,
            session_id=session.id,  # type: ignore[arg-type]
            was_new_user=bool(newly_created),
        )

        return _signed_in_redirect(session, welcome=bool(newly_created))
    except Exception as e:
        logger.error(f"Error during Google OAuth callback: {e}", exc_info=True)
        return _login_error_redirect("authentication_error")


@auth_router.get("/zotero/connect", response_model=ZoteroConnectResponse)
def zotero_connect(
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
):
    """Start Zotero OAuth flow for an authenticated user."""
    request_token = zotero_auth_client.get_request_token()
    if not request_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to get request token from Zotero",
        )

    zotero_crud.delete_pending_for_user(db=db, user_id=current_user.id)
    zotero_crud.create_pending(
        db=db,
        user_id=current_user.id,
        oauth_token=request_token.oauth_token,
        oauth_token_secret=request_token.oauth_token_secret,
    )

    auth_url = zotero_auth_client.get_authorize_url(request_token.oauth_token)
    return ZoteroConnectResponse(auth_url=auth_url)


@auth_router.get("/zotero/callback", response_class=RedirectResponse)
def zotero_callback(
    oauth_token: str = Query(...),
    oauth_verifier: str = Query(...),
    db: Session = Depends(get_db),
):
    """Handle Zotero OAuth callback and store the API key."""
    error_redirect = f"{client_domain}/settings?zotero=error"

    pending = zotero_crud.get_pending_by_token(db=db, oauth_token=oauth_token)
    if not pending or not pending.user_id:
        return RedirectResponse(url=error_redirect, status_code=status.HTTP_302_FOUND)

    now = datetime.now(timezone.utc)
    expires_at = pending.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < now:
        zotero_crud.delete_pending(db=db, pending=pending)
        return RedirectResponse(url=error_redirect, status_code=status.HTTP_302_FOUND)

    access_token = zotero_auth_client.get_access_token(
        request_token=oauth_token,
        request_token_secret=pending.oauth_token_secret,  # type: ignore
        verifier=oauth_verifier,
    )
    if not access_token:
        return RedirectResponse(url=error_redirect, status_code=status.HTTP_302_FOUND)

    zotero_crud.upsert_connection(
        db=db,
        user_id=pending.user_id,  # type: ignore
        zotero_user_id=access_token.zotero_user_id,
        api_key=access_token.api_key,
    )
    zotero_crud.delete_pending(db=db, pending=pending)

    track_event(
        "zotero_connected",
        user_id=str(pending.user_id),
    )

    success_redirect = f"{client_domain}/settings?zotero=connected"
    return RedirectResponse(url=success_redirect, status_code=status.HTTP_302_FOUND)


@auth_router.get("/zotero/status", response_model=ZoteroStatusResponse)
def zotero_status(
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
):
    """Return whether the current user has a linked Zotero account."""
    connection = zotero_crud.get_by_user_id(db=db, user_id=current_user.id)
    if not connection:
        return ZoteroStatusResponse(connected=False)

    return ZoteroStatusResponse(
        connected=True,
        connected_at=cast(Optional[datetime], connection.created_at),
        last_synced_at=zotero_import_crud.get_max_last_synced_at(
            db, user_id=current_user.id
        ),
    )


@auth_router.delete("/zotero/disconnect", response_model=ZoteroDisconnectResponse)
def zotero_disconnect(
    current_user: CurrentUser = Depends(get_required_user),
    db: Session = Depends(get_db),
):
    """Remove the linked Zotero account for the current user."""
    deleted = zotero_crud.delete_by_user_id(db=db, user_id=current_user.id)
    if not deleted:
        return ZoteroDisconnectResponse(
            success=False,
            message="No Zotero account connected",
        )

    return ZoteroDisconnectResponse(
        success=True,
        message="Zotero account disconnected",
    )


# Email Authentication Models
class EmailSignInRequest(BaseModel):
    """Request model for email sign-in."""

    email: str
    turnstile_token: Optional[str] = None


class EmailSetNameRequest(BaseModel):
    """Request model for setting name."""

    email: str
    name: str


class BlockUserRequest(BaseModel):
    """Request model for blocking/unblocking a user."""

    user_id: UUIDStr
    blocked: bool


class EmailVerifyRequest(BaseModel):
    """Request model for email verification."""

    email: str
    code: str


DIFFERENT_PROVIDER_MESSAGE = "This email is already associated with a different sign-in method. Please use your original sign-in method."
INVALID_CODE_MESSAGE = "Invalid or expired verification code"


@auth_router.post("/email/signin", response_model=AuthResponse)
def email_signin(
    request: EmailSignInRequest,
    db: Session = Depends(get_db),
):
    """
    Initiate email sign-in by sending a 6-digit verification code. The account
    for a new address is created once the code is verified.
    """
    try:
        email = normalize_email(request.email)

        if not email:
            return AuthResponse(
                success=False,
                message="Please enter a valid email address.",
            )

        if not passes_turnstile(request.turnstile_token):
            return AuthResponse(
                success=False,
                message="We couldn't verify you're human. Please try again.",
            )

        db_user = user_crud.get_by_email(db, email=email)

        if db_user and db_user.auth_provider != "email":
            return AuthResponse(success=False, message=DIFFERENT_PROVIDER_MESSAGE)

        # This route is unauthenticated, so it is the only place pending
        # sign-ins build up. Clearing them here keeps the table bounded.
        email_signin_crud.delete_stale(db)
        code = email_signin_crud.issue_code(db, email=email)

        if code is None:
            # Throttled. A code that still works lets the user carry on to
            # entering it, say after stepping back to the email form.
            if not email_signin_crud.has_live_code(db, email=email):
                return AuthResponse(
                    success=False,
                    message="Too many sign-in codes requested. Please try again later.",
                )
            message = "We already sent a code to your email"
        elif email_auth_client.send_verification_code(email, code):
            db.commit()
            message = "Verification code sent to your email"
            track_event(
                "email_signin_initiated",
                user_id=str(db_user.id) if db_user else None,
            )
        else:
            db.rollback()
            return AuthResponse(
                success=False,
                message="Failed to send verification code. Please try again.",
            )

        return AuthResponse(
            success=True,
            message=message,
            newly_created=db_user is None,
            needs_name=bool(db_user and not db_user.name),
        )

    except Exception as e:
        logger.error(f"Error during email sign-in: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error during sign-in",
        )


@auth_router.post("/email/fullname", response_model=AuthResponse)
def email_set_name(
    request: EmailSetNameRequest,
    db: Session = Depends(get_db),
):
    """
    Hold the name for an email sign-in in progress. It is applied when the code
    is verified, to a new account or to an existing one without a name.
    """
    try:
        email = normalize_email(request.email)
        name = request.name.strip()

        if not email or not name:
            return AuthResponse(success=False, message="Please enter your name.")

        if not email_signin_crud.set_name(db, email=email, name=name):
            return AuthResponse(
                success=False,
                message="Your verification code has expired. Please request a new one.",
            )

        return AuthResponse(success=True, message="Name set successfully")

    except Exception as e:
        logger.error(f"Error during setting name: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error during setting name",
        )


@auth_router.post("/email/verify", response_model=AuthResponse)
def email_verify(
    request: EmailVerifyRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    """
    Verify email with 6-digit code and create session, and the account if the
    address is new.
    """
    try:
        email = normalize_email(request.email)
        signin = (
            email_signin_crud.redeem(db, email=email, code=request.code.strip())
            if email
            else None
        )

        if not email or not signin:
            return AuthResponse(success=False, message=INVALID_CODE_MESSAGE)

        db_user = user_crud.get_by_email(db, email=email)

        # The address signed up with Google since its code was sent.
        if db_user and db_user.auth_provider != "email":
            return AuthResponse(success=False, message=DIFFERENT_PROVIDER_MESSAGE)

        new_user = db_user is None or not db_user.is_email_verified
        if db_user is None:
            db_user = user_crud.create_email_user(db, email=email, name=signin.name)
            logger.info(f"Created new email user: {email}")

            try:
                abuse_matches = check_signup_abuse(db, db_user)
                if abuse_matches:
                    send_abuse_alert(db_user, abuse_matches)
            except Exception as e:
                logger.error(f"Error during abuse check: {e}", exc_info=True)
        else:
            if signin.name and not db_user.name:
                user_crud.update(
                    db,
                    db_obj=db_user,
                    obj_in=UserUpdate(name=signin.name),
                    user=db_user,
                )
            # Earlier sign-ins created the account before the address was
            # verified; its first verified sign-in completes it.
            if not db_user.is_email_verified:
                user_crud.verify_email(db, user=db_user)

        # Create a new session
        user_agent = http_request.headers.get("user-agent")
        client_host = http_request.client.host if http_request.client else None

        session = user_crud.create_session(
            db=db,
            user_id=getattr(db_user, "id"),
            user_agent=user_agent,
            ip_address=client_host,
        )

        # Create redirect URL
        redirect_url = f"{client_domain}/auth/callback?success=true"

        if new_user:
            redirect_url += "&welcome=true"
            name = str(db_user.name) if db_user.name else None
            add_to_default_audience(email=email, name=name)
            send_onboarding_email(email=email, name=name)

            # Check if newly created user has any pending project invitations. If so, send out the invitations.
            pending_invitations = (
                project_role_invitation_crud.get_pending_invitations_for_email(
                    db, email=email
                )
            )
            for invitation in pending_invitations:
                project: Project | None = (
                    db.query(Project)
                    .filter(Project.id == invitation.project_id)
                    .first()
                )
                if project and invitation.inviter:
                    invite_link = f"{CLIENT_DOMAIN}/project/{project.id}/accept-invite"
                    send_project_invite_email(
                        to_email=email,
                        project_title=str(project.title),
                        from_name=str(invitation.inviter.name),
                    )

        # Create JSON response with redirect info
        response_data = {
            "success": True,
            "message": "Email verified successfully",
            "redirectUrl": redirect_url,
        }

        # Create response and set the session cookie
        response = Response(
            content=json.dumps(response_data),
            status_code=200,
            media_type="application/json",
        )

        # Set the session cookie on the response
        set_session_cookie(
            response, token=session.token, expires_at=session.expires_at  # type: ignore
        )

        track_event("email_signin_completed", user_id=str(db_user.id))

        return response

    except Exception as e:
        logger.error(f"Error during email verification: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error during verification",
        )


@auth_router.post("/admin/block", response_model=AuthResponse)
def block_user(
    request: BlockUserRequest,
    admin_user: CurrentUser = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Block or unblock a user. Admin only."""
    target_user = user_crud.get(db=db, id=uuid.UUID(request.user_id))
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    user_crud.set_blocked(db, user=target_user, blocked=request.blocked)

    action = "blocked" if request.blocked else "unblocked"
    logger.info(f"User {target_user.email} {action} by admin {admin_user.email}")

    return AuthResponse(
        success=True,
        message=f"User {action} successfully",
    )
