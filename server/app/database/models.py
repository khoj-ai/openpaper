import uuid
from enum import Enum
from types import NoneType
from typing import Any, List, Optional

from sqlalchemy import (  # type: ignore
    ARRAY,
    UUID,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (  # type: ignore
    DeclarativeBase,
    foreign,
    relationship,
    sessionmaker,
)
from sqlalchemy.sql import func

# Special notes:
# - All models inherit from the `Base` class, which provides common fields and methods.
# - The `last_accessed_at` field is automatically updated to the current timestamp
#   whenever the record is accessed. It is only present in selected models
#   (e.g., `Paper` to track when a user last interacted with a paper.)
# - This can be useful for tracking user activity and engagement with papers.
# - The `created_at` and `updated_at` fields are automatically managed by SQLAlchemy
#   to record when the record was created and last updated, respectively.
# - The `to_dict` method converts the model instance to a dictionary, making it easier
#   to serialize the model for APIs or other uses.


class Base(DeclarativeBase):
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self):
        return f"<{self.__class__.__name__} id={self.id}>"

    def to_dict(self):
        """
        Convert the SQLAlchemy model instance to a dictionary.
        """

        def _to_json_friendly(value):
            if isinstance(value, list):
                return [_to_json_friendly(item) for item in value]
            elif isinstance(value, dict):
                return {key: _to_json_friendly(val) for key, val in value.items()}
            elif isinstance(value, (int, float, bool)):
                return value
            elif isinstance(value, NoneType):
                return None
            return str(value)

        return {
            column.name: _to_json_friendly(getattr(self, column.name))
            for column in self.__table__.columns
        }


class AuthProvider(str, Enum):
    GOOGLE = "google"
    EMAIL = "email"  # For email-based authentication with passcode
    # Add more providers as needed
    # GITHUB = "github"
    # MICROSOFT = "microsoft"


# BASIC plans are not considered active subscriptions.
# They are used for users who have not yet subscribed.
# TEAM is only ever held by an Organization, never by a personal Subscription.
class SubscriptionPlan(str, Enum):
    BASIC = "basic"
    RESEARCHER = "researcher"
    TEAM = "team"


# When a user has a RESEARCHER (or more advanced) subscription,
# they can have one of the following statuses.
class SubscriptionStatus(str, Enum):
    ACTIVE = "active"
    CANCELED = "canceled"
    PAST_DUE = "past_due"
    INCOMPLETE = "incomplete"
    TRIALING = "trialing"
    UNPAID = "unpaid"


class ProjectRoles(str, Enum):
    ADMIN = "admin"
    EDITOR = "editor"
    VIEWER = "viewer"


class OrganizationRoles(str, Enum):
    ADMIN = "admin"
    MEMBER = "member"


class ReferralStatus(str, Enum):
    ATTRIBUTED = "attributed"
    CREDIT_PENDING = "credit_pending"
    CREDIT_AVAILABLE = "credit_available"
    REJECTED_FRAUD = "rejected_fraud"
    CLAWED_BACK = "clawed_back"


class ReferralAttributionMethod(str, Enum):
    LINK = "link"
    MANUAL_CODE = "manual_code"


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=True)
    picture = Column(String, nullable=True)
    is_active = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)
    is_blocked = Column(Boolean, default=False, nullable=False)

    # OAuth related fields
    auth_provider = Column(String, nullable=False)
    provider_user_id = Column(String, nullable=False, index=True)

    # Email authentication fields
    is_email_verified = Column(
        Boolean, default=False, nullable=False
    )  # Track if email is verified

    # Optional profile information
    locale = Column(String, nullable=True)

    # One-shot timestamp for the in-app "refer a friend" milestone toast.
    referral_toast_seen_at = Column(DateTime(timezone=True), nullable=True)

    papers = relationship("Paper", back_populates="user", cascade="all, delete-orphan")
    sessions = relationship(
        "Session", back_populates="user", cascade="all, delete-orphan"
    )
    messages = relationship(
        "Message", back_populates="user", cascade="all, delete-orphan"
    )
    conversations = relationship(
        "Conversation", back_populates="user", cascade="all, delete-orphan"
    )
    paper_notes = relationship(
        "PaperNote", back_populates="user", cascade="all, delete-orphan"
    )
    highlights = relationship(
        "Highlight", back_populates="user", cascade="all, delete-orphan"
    )
    annotations = relationship(
        "Annotation", back_populates="user", cascade="all, delete-orphan"
    )
    audio_overview_jobs = relationship(
        "AudioOverviewJob", back_populates="user", cascade="all, delete-orphan"
    )
    paper_upload_jobs = relationship(
        "PaperUploadJob", back_populates="user", cascade="all, delete-orphan"
    )

    # The associated subscription for the user.
    subscription = relationship(
        "Subscription",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    onboarding = relationship(
        "Onboarding",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    project_roles = relationship("ProjectRole", back_populates="user")
    organization_memberships = relationship(
        "OrganizationMembership", back_populates="user", cascade="all, delete-orphan"
    )
    paper_tags = relationship(
        "PaperTag", back_populates="user", cascade="all, delete-orphan"
    )
    invitations = relationship(
        "ProjectRoleInvitation", back_populates="inviter", cascade="all, delete-orphan"
    )

    referral_code = relationship(
        "ReferralCode",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    referrals_made = relationship(
        "Referral",
        foreign_keys="Referral.referrer_user_id",
        back_populates="referrer",
        cascade="all, delete-orphan",
    )
    referral_received = relationship(
        "Referral",
        foreign_keys="Referral.referee_user_id",
        back_populates="referee",
        uselist=False,
        cascade="all, delete-orphan",
    )
    zotero_oauth_pending = relationship(
        "ZoteroOAuthPending",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    zotero_connection = relationship(
        "ZoteroConnection",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    zotero_imported_items = relationship(
        "ZoteroImportedItem",
        back_populates="user",
        cascade="all, delete-orphan",
    )


class ZoteroImportSource(str, Enum):
    PDF_ATTACHMENT = "pdf_attachment"
    URL = "url"


class ZoteroImportStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class Session(Base):
    __tablename__ = "sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token = Column(String, unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    user_agent = Column(String, nullable=True)
    ip_address = Column(String, nullable=True)

    user = relationship("User", back_populates="sessions")


class GoogleOAuthState(Base):
    """One in-flight Google sign-in, from /google/login to its callback.

    Two jobs. It is the CSRF check — a callback whose state we never issued is
    not a login we started. And it makes the callback replay-safe: Google's
    authorization codes are single-use, but the callback URL is a GET that gets
    re-fetched by link scanners, prefetchers and the back button, so the second
    arrival would otherwise burn a spent code against Google and show the user
    a failure page. Consuming the state under a conditional UPDATE lets exactly
    one request do the exchange; the rest are recognised as replays and handed
    the session the winner created.
    """

    __tablename__ = "google_oauth_state"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state = Column(String, unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)

    # Set the moment a request claims this state, before the token exchange is
    # attempted. A losing request sees it non-null and stops.
    consumed_at = Column(DateTime(timezone=True), nullable=True)

    # Filled in once the exchange succeeds, so a replay can be handed the same
    # session rather than being left signed out. Null between claim and success.
    session_id = Column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    was_new_user = Column(Boolean, nullable=False, default=False)

    session = relationship("Session")


class EmailSignIn(Base):
    """An email sign-in waiting on its code, one per address.

    Holds what the account needs until the address is proven: the code, and
    the name a new user gives before verifying. The account itself is only
    created once the code checks out, so an address nobody can read never
    becomes a user.
    """

    __tablename__ = "email_signins"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, nullable=False, index=True)
    code = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    name = Column(String, nullable=True)

    # Throttles, kept on the row so every server worker enforces the same ones.
    verify_attempts = Column(Integer, nullable=False, server_default="0")
    sent_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    window_started_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sends_in_window = Column(Integer, nullable=False, server_default="1")


class ZoteroOAuthPending(Base):
    __tablename__ = "zotero_oauth_pending"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    oauth_token = Column(String, nullable=False, index=True)
    oauth_token_secret = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)

    user = relationship("User", back_populates="zotero_oauth_pending")


class ZoteroConnection(Base):
    __tablename__ = "zotero_connections"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    zotero_user_id = Column(String, nullable=False)
    api_key = Column(String, nullable=False)

    user = relationship("User", back_populates="zotero_connection")


class ZoteroImportedItem(Base):
    __tablename__ = "zotero_imported_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    zotero_item_key = Column(String, nullable=False)
    zotero_attachment_key = Column(String, nullable=True)
    import_source = Column(String, nullable=False)
    source_url = Column(String, nullable=True)
    paper_id = Column(
        UUID(as_uuid=True), ForeignKey("papers.id", ondelete="SET NULL"), nullable=True
    )
    upload_job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("paper_upload_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    status = Column(String, nullable=False, default=ZoteroImportStatus.PROCESSING)
    annotations_payload = Column(JSONB, nullable=True)
    error_message = Column(String, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "user_id", "zotero_item_key", name="uq_zotero_import_user_item"
        ),
    )

    user = relationship("User", back_populates="zotero_imported_items")


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RoleType(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"


class PaperUploadJob(Base):
    __tablename__ = "paper_upload_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status = Column(String, nullable=False, default=JobStatus.PENDING)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    task_id = Column(String, nullable=True)  # For tracking task in Celery
    # Why the upload failed, shown to the user. Unset when the reason is an
    # internal one the user can't act on.
    error_message = Column(String, nullable=True)

    user = relationship("User", back_populates="paper_upload_jobs")


class PaperStatus(str, Enum):
    todo = "todo"
    reading = "reading"
    completed = "completed"


class Message(Base):
    __tablename__ = "messages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    role = Column(String, nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)

    # References from the paper. Key 'citations' maps to list of ResponseCitation dicts
    references = Column(JSONB, nullable=True)

    # Agent trajectory (tool calls / thinking / subagent steps) for this turn,
    # so the user can inspect what the model did. See schemas for shape.
    trace = Column(JSONB, nullable=True)
    # @-mention context the user attached to this (user) turn: a denormalized
    # snapshot list of [{kind, id, title}] so it renders faithfully even if the
    # mentioned paper/project is later renamed or deleted.
    scope = Column(JSONB, nullable=True)
    sequence = Column(Integer, nullable=False)  # To maintain message order
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)

    user = relationship("User", back_populates="messages")
    conversation = relationship("Conversation", back_populates="messages")
    artifacts = relationship(
        "Artifact",
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="Artifact.created_at",
    )
    # Artifacts this turn asked for that are still being built. A chart takes
    # minutes, so the turn is answered long before its chart exists; these are
    # what let a reloaded conversation show the pending card rather than a gap.
    chart_jobs = relationship(
        "ChartGenerationJob",
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="ChartGenerationJob.created_at",
    )


class ConversableType(str, Enum):
    PAPER = "paper"
    PROJECT = "project"
    EVERYTHING = (
        "everything"  # For conversations that are across the user's entire library
    )


def generic_relationship(type_col_name, id_col_name):
    """Returns a property that emulates a generic relationship."""

    def getter(self):
        """Get the related object."""
        # Get the type and ID from the instance
        type_name = getattr(self, type_col_name)
        id_val = getattr(self, id_col_name)
        if type_name is None or id_val is None:
            return None

        # Get the session and find the object
        session = sessionmaker.object_session(self)
        if not session:
            # Cannot function without a session
            return None

        # Dynamically get the parent class from the Base's registry
        parent_class = self.registry.class_mapper(type_name).class_
        return session.get(parent_class, id_val)

    def setter(self, value):
        """Set the related object."""
        # Get the type and ID from the object being assigned
        type_name = value.__tablename__ if value else None
        id_val = value.id if value else None

        setattr(self, type_col_name, type_name)
        setattr(self, id_col_name, id_val)

    return property(getter, setter)


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title = Column(String, nullable=True)  # Optional conversation title
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)

    # Polymorphic Columns
    conversable_id = Column(UUID(as_uuid=True), nullable=True)
    conversable_type = Column(String, nullable=False, default=ConversableType.PAPER)
    conversable = generic_relationship("conversable_type", "conversable_id")

    # Specific relationship for papers
    paper = relationship(
        "Paper",
        primaryjoin=lambda: and_(
            foreign(Conversation.conversable_id) == Paper.id,
            Conversation.conversable_type == ConversableType.PAPER.value,
        ),
        viewonly=True,
    )

    user = relationship("User", back_populates="conversations")

    messages = relationship(
        "Message",
        back_populates="conversation",
        order_by=Message.sequence,
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "(conversable_type = 'paper' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'project' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'everything' AND conversable_id IS NULL)",
            name="check_conversable_consistency",
        ),
    )


def _rows(value: Any) -> list:
    """A list column or relationship as a plain list, empty where it is null.

    Also the seam where the ORM's own types stop: everything below reads its
    columns to build a payload, and SQLAlchemy's declarative attributes are not
    the Python types they hold until an instance is loaded.
    """
    return list(value or [])


class ArtifactKind(str, Enum):
    """First-party artifacts produced by chat (or other agentic flows).

    The DB stores the value as a plain string; this enum is the canonical set
    used at write time and for CRUD typing.
    """

    CITATION = "citation"
    CHART = "chart"


class Artifact(Base):
    """What every first-party artifact has in common, whatever its kind.

    This is the parent of a joined-table hierarchy: the columns here are the
    ones that mean the same thing for a citation as for a chart — who owns it,
    where it surfaces, which message produced it — and each kind carries its own
    columns in its own table. There is deliberately no JSON payload: a blob
    means the shape lives in whichever code last wrote it, and readers are left
    to guess.

    Scope mirrors `ConversableType` so the same primitive that targets a
    conversation also targets an artifact's surfacing — a project panel filters
    `scope_type='project' AND scope_id=<project_id>`, a paper view filters
    `scope_type='paper' AND scope_id=<paper_id>`, and `everything` artifacts
    leave `scope_id NULL`.
    """

    __tablename__ = "artifacts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    kind = Column(String, nullable=False)  # ArtifactKind value; the discriminator

    # Provenance: which assistant message produced this artifact. It lives here
    # rather than on a child because both kinds can come from chat. What differs
    # by kind is whether it is REQUIRED, and that is the CHECK below: a citation
    # is only ever a reply to something a user asked, while a chart can equally
    # be raised by a background job that has no conversation at all.
    message_id = Column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=True,
    )

    # Scope — denormalized from the originating conversation so panel queries
    # are a single indexed lookup, no joins through messages → conversations.
    scope_type = Column(String, nullable=False)  # ConversableType value
    scope_id = Column(UUID(as_uuid=True), nullable=True)

    message = relationship("Message", back_populates="artifacts")

    __mapper_args__ = {
        "polymorphic_on": kind,
        "polymorphic_identity": "artifact",
    }

    __table_args__ = (
        Index(
            "ix_artifacts_scope",
            "scope_type",
            "scope_id",
            "kind",
            "created_at",
        ),
        Index("ix_artifacts_message_id", "message_id"),
        CheckConstraint(
            "kind <> 'citation' OR message_id IS NOT NULL",
            name="ck_artifacts_citation_has_message",
        ),
    )

    def to_payload(self) -> dict:
        """The artifact as the API and the client have always seen it.

        Storage is normalized; the wire shape is not, and it does not need to
        change for storage to. Each kind reassembles its own.
        """
        raise NotImplementedError


class CitationArtifact(Artifact):
    """A resolved citation for one paper, in the user's preferred style.

    The application never formats the citation string — it stores the fields a
    style needs and the client renders them — so those fields are the columns.
    """

    __tablename__ = "citation_artifacts"

    id = Column(
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="CASCADE"),
        primary_key=True,
    )

    paper_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    preferred_style = Column(String, nullable=False)  # canonical key, e.g. "APA"
    style_display = Column(String, nullable=False)  # e.g. "APA 7th Edition"
    method = Column(String, nullable=False)  # CitationMethod value
    # How sure the resolver is, when it said. Absent for the paths that do not
    # estimate one (a cached or deterministic hit is not a guess).
    confidence = Column(Float, nullable=True)
    # Which of the fields below the resolver could not fill, named so the card
    # can say what is missing rather than silently printing a gap.
    missing_fields = Column(ARRAY(Text), nullable=False, default=list)

    # The citation's own metadata.
    title = Column(String, nullable=True)
    authors = Column(ARRAY(Text), nullable=False, default=list)
    # Text, not Date: papers report partial dates ("2024", "2024-12") and a
    # date column would force a precision the source never had.
    publish_date = Column(String, nullable=True)
    journal = Column(String, nullable=True)
    publisher = Column(String, nullable=True)
    doi = Column(String, nullable=True)

    __mapper_args__ = {"polymorphic_identity": ArtifactKind.CITATION.value}

    def to_payload(self) -> dict:
        return {
            "kind": ArtifactKind.CITATION.value,
            "paper_id": str(self.paper_id),
            "preferred_style": self.preferred_style,
            "style_display": self.style_display,
            "method": self.method,
            "confidence": self.confidence,
            "missing_fields": _rows(self.missing_fields),
            "data": {
                # The paper id is repeated inside `data` because that is the
                # object the client renders from; one column, written twice.
                "paper_id": str(self.paper_id),
                "title": self.title,
                "authors": _rows(self.authors),
                "publish_date": self.publish_date,
                "journal": self.journal,
                "publisher": self.publisher,
                "doi": self.doi,
            },
        }


class ChartArtifact(Artifact):
    """A chart drawn from values quoted out of papers.

    The plan, the points and the quotes behind them are rows in the tables
    below. What stays JSON is only what a RUN emitted — the sandbox harness and
    its output, the investigation trace — because those are documents whose
    shape belongs to the harness that produced them, and giving them columns
    would invent a structure this application does not own.
    """

    __tablename__ = "chart_artifacts"

    id = Column(
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="CASCADE"),
        primary_key=True,
    )

    title = Column(String, nullable=False)
    chart_type = Column(String, nullable=False)  # ChartType value
    # Draw the paper as the series: set when several papers report the same x.
    series_by_paper = Column(Boolean, nullable=False, default=False)

    # A derived y, computed from cited primitives after extraction. Null label
    # means the plan plots a quoted value directly.
    calculation_label = Column(String, nullable=True)
    calculation_spec = Column(Text, nullable=True)
    calculation_inputs = Column(ARRAY(Text), nullable=False, default=list)

    # Coverage: which papers were searched, and which supplied a point. Plain
    # id arrays — they are read as a set to report "3 of 18 papers", never
    # joined against.
    searched_paper_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list)
    included_paper_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list)

    warnings = Column(ARRAY(Text), nullable=False, default=list)
    extraction_steps = Column(ARRAY(Text), nullable=False, default=list)

    computation = Column(JSONB, nullable=True)
    conversions = Column(JSONB, nullable=True)
    investigation_trace = Column(JSONB, nullable=True)

    fields = relationship(
        "ChartField",
        back_populates="chart",
        cascade="all, delete-orphan",
        order_by="ChartField.position",
    )
    records = relationship(
        "ChartRecord",
        back_populates="chart",
        cascade="all, delete-orphan",
        order_by="ChartRecord.position",
    )
    excluded_papers = relationship(
        "ChartExcludedPaper",
        back_populates="chart",
        cascade="all, delete-orphan",
        order_by="ChartExcludedPaper.position",
    )

    __mapper_args__ = {"polymorphic_identity": ArtifactKind.CHART.value}

    def to_payload(self) -> dict:
        by_role = {str(field.role): field for field in _rows(self.fields)}
        return {
            "kind": ArtifactKind.CHART.value,
            "plan": {
                "title": self.title,
                "chart_type": self.chart_type,
                "x": _chart_field_payload(by_role.get(ChartFieldRole.X.value)),
                "y": _chart_field_payload(by_role.get(ChartFieldRole.Y.value)),
                "series": _chart_field_payload(
                    by_role.get(ChartFieldRole.SERIES.value)
                ),
                "fields": [
                    _chart_field_payload(field)
                    for field in _rows(self.fields)
                    if field.role == ChartFieldRole.PRIMITIVE.value
                ],
                "calculation": (
                    {
                        "label": self.calculation_label,
                        "spec": self.calculation_spec,
                        "inputs": _rows(self.calculation_inputs),
                    }
                    if self.calculation_label
                    else None
                ),
            },
            "records": [record.to_payload() for record in _rows(self.records)],
            "coverage": {
                "searched_paper_ids": [
                    str(pid) for pid in _rows(self.searched_paper_ids)
                ],
                "included_paper_ids": [
                    str(pid) for pid in _rows(self.included_paper_ids)
                ],
                "excluded": {
                    str(row.paper_id): row.reason for row in _rows(self.excluded_papers)
                },
            },
            "series_by_paper": self.series_by_paper,
            "computation": self.computation,
            "conversions": self.conversions,
            "warnings": _rows(self.warnings),
            "extraction_steps": _rows(self.extraction_steps),
            "investigation_trace": self.investigation_trace,
        }


class ChartFieldRole(str, Enum):
    """What a plan field is FOR, which is what tells x from y from a primitive.

    A plan names the same shape (key, label, unit) in four positions; the role
    is the position, so one table holds them all without four nullable
    columns.
    """

    X = "x"
    Y = "y"
    SERIES = "series"
    PRIMITIVE = "primitive"


class ChartField(Base):
    """One field of a chart's plan: what to look for, and what it is called."""

    __tablename__ = "chart_fields"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chart_id = Column(
        UUID(as_uuid=True),
        ForeignKey("chart_artifacts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String, nullable=False)  # ChartFieldRole value
    key = Column(String, nullable=False)
    label = Column(String, nullable=False)
    # The unit every paper's number is converted INTO for this field. Empty for
    # a measure that has none: a count, an index, a dimensionless score.
    unit = Column(String, nullable=True)
    position = Column(Integer, nullable=False, default=0)

    chart = relationship("ChartArtifact", back_populates="fields")

    __table_args__ = (
        # x, y and series are one field each; only primitives repeat.
        UniqueConstraint("chart_id", "role", "key", name="uq_chart_fields_role_key"),
    )


class ChartRecord(Base):
    """One plotted point: a paper, and the values it supplied for the plan.

    A paper reporting several benchmarks contributes several records, so the
    point — not the paper — is the unit of identity.
    """

    __tablename__ = "chart_records"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chart_id = Column(
        UUID(as_uuid=True),
        ForeignKey("chart_artifacts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The extractor's own id for this point, which the client keys rows on.
    record_key = Column(String, nullable=False)
    # No foreign key to papers on purpose: a chart cites what it read, and
    # removing the paper from a project must not silently delete a bar or
    # rewrite what the chart claims. The title is denormalized for the same
    # reason — the chart has to keep naming its source either way.
    paper_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    paper_title = Column(String, nullable=False)
    # Why this point is listed but not drawn — a bound instead of a value, a
    # unit that could not reach the plan's. Null means it plots.
    exclusion_reason = Column(Text, nullable=True)
    position = Column(Integer, nullable=False, default=0)

    chart = relationship("ChartArtifact", back_populates="records")
    values = relationship(
        "ChartValue",
        back_populates="record",
        cascade="all, delete-orphan",
        order_by="ChartValue.position",
    )

    __table_args__ = (
        UniqueConstraint("chart_id", "record_key", name="uq_chart_records_key"),
    )

    def to_payload(self) -> dict:
        return {
            "record_id": self.record_key,
            "paper_id": str(self.paper_id),
            "paper_title": self.paper_title,
            "values": {
                str(value.key): value.to_payload() for value in _rows(self.values)
            },
            "exclusion_reason": self.exclusion_reason,
        }


class ChartValue(Base):
    """One quoted number behind a point, and the sentence it came from."""

    __tablename__ = "chart_values"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    record_id = Column(
        UUID(as_uuid=True),
        ForeignKey("chart_records.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key = Column(String, nullable=False)  # matches a ChartField.key

    # Exactly as the paper prints it, so the quote still matches.
    value = Column(Text, nullable=False)
    quote = Column(Text, nullable=False)
    line_number = Column(String, nullable=True)
    # The unit the PAPER stated, before conversion.
    unit = Column(String, nullable=True)
    # The lambda that carried `value` onto the plan's unit, run in the sandbox.
    # Empty when the number never moved, so a stored conversion always means the
    # plotted number is not the printed one.
    conversion = Column(Text, nullable=False, default="")
    # Why no conversion was possible, when that is why the point was excluded.
    conversion_note = Column(Text, nullable=True)
    # What is actually plotted: `value` parsed, then put through `conversion`.
    number = Column(Float, nullable=True)
    position = Column(Integer, nullable=False, default=0)

    record = relationship("ChartRecord", back_populates="values")

    __table_args__ = (UniqueConstraint("record_id", "key", name="uq_chart_values_key"),)

    def to_payload(self) -> dict:
        return {
            "value": self.value,
            "quote": self.quote,
            "line_number": self.line_number,
            "unit": self.unit,
            "conversion": self.conversion,
            "conversion_note": self.conversion_note,
            "number": self.number,
        }


class ChartExcludedPaper(Base):
    """A searched paper that supplied no point, and the reason it did not.

    Distinct from a record's exclusion: this is a paper that never produced a
    point at all, which is what lets the chart account for every paper it read.
    """

    __tablename__ = "chart_excluded_papers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chart_id = Column(
        UUID(as_uuid=True),
        ForeignKey("chart_artifacts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    paper_id = Column(UUID(as_uuid=True), nullable=False)
    reason = Column(Text, nullable=False)
    position = Column(Integer, nullable=False, default=0)

    chart = relationship("ChartArtifact", back_populates="excluded_papers")

    __table_args__ = (
        UniqueConstraint("chart_id", "paper_id", name="uq_chart_excluded_paper"),
    )


def _chart_field_payload(field) -> Optional[dict]:
    """A plan field on the wire, or nothing where the plan named none."""
    if field is None:
        return None
    return {"key": field.key, "label": field.label, "unit": field.unit}


class ChartGenerationJob(Base):
    """A pollable chart-generation request, from the composer or from chat.

    Charts take minutes, so nothing waits for one. The request is recorded
    here, the work runs in the background, and whoever asked watches this row.
    """

    __tablename__ = "chart_generation_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    # The assistant turn that asked for this chart, when one did. The composer
    # raises jobs from a dialog and has no message; a job from chat has one, and
    # it is how the finished chart finds its way back into the conversation.
    message_id = Column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    prompt = Column(Text, nullable=False)
    paper_ids = Column(JSONB, nullable=False, default=list)
    # The composer confirms a plan with the user before queueing, so its jobs
    # arrive with one. Chat cannot: planning needs the corpus investigated, and
    # that is minutes of work which is exactly what this row exists to defer.
    # A null plan means the job plans for itself.
    plan = Column(JSONB, nullable=True)
    status = Column(String, nullable=False, default=JobStatus.PENDING)
    status_message = Column(String, nullable=True)
    error_message = Column(Text, nullable=True)
    trace = Column(JSONB, nullable=True)
    artifact_id = Column(
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="SET NULL"),
        nullable=True,
    )
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")
    project = relationship("Project")
    artifact = relationship("Artifact", foreign_keys=[artifact_id])
    message = relationship("Message", back_populates="chart_jobs")

    __table_args__ = (
        Index("ix_chart_generation_jobs_project_created", "project_id", "created_at"),
    )


class PaperTag(Base):
    __tablename__ = "paper_tags"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    color = Column(String, nullable=True)  # Optional color for the tag
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    user = relationship("User", back_populates="paper_tags")
    papers = relationship(
        "Paper",
        secondary="paper_tag_association",
        back_populates="tags",
    )


class PaperTagAssociation(Base):
    __tablename__ = "paper_tag_association"

    paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_id = Column(
        UUID(as_uuid=True),
        ForeignKey("paper_tags.id", ondelete="CASCADE"),
        primary_key=True,
    )


class Paper(Base):
    __tablename__ = "papers"

    # Define the GIN index for full-text search
    __table_args__ = (
        Index("ix_papers_ts_vector", "ts_vector", postgresql_using="gin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # we can change the default to TODO once we have some kind of bulk paper upload? for now, every upload automatically converts to reading
    status = Column(String, nullable=False, default=PaperStatus.reading)
    file_url = Column(String, nullable=False)
    preview_url = Column(String, nullable=True)
    s3_object_key = Column(String, nullable=True)
    authors = Column(ARRAY(String), nullable=True)
    title = Column(Text, nullable=True)
    abstract = Column(Text, nullable=True)
    institutions = Column(ARRAY(String), nullable=True)
    summary = Column(Text, nullable=True)
    summary_citations = Column(JSONB, nullable=True)
    publish_date = Column(DateTime, nullable=True)
    starter_questions = Column(ARRAY(String), nullable=True)
    raw_content = Column(Text, nullable=True)
    ts_vector = Column(TSVECTOR, nullable=True)
    page_offset_map = Column(
        JSONB, nullable=True
    )  # Maps page numbers to text offsets. Useful for re-annotation.
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    last_accessed_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    upload_job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("paper_upload_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Cached presigned URL fields
    cached_presigned_url = Column(String, nullable=True)
    presigned_url_expires_at = Column(DateTime(timezone=True), nullable=True)

    # Optional fields for sharing
    is_public = Column(Boolean, default=False)
    share_id = Column(String, unique=True, nullable=True, index=True)

    # Additional metadata
    doi = Column(String, nullable=True)  # Digital Object Identifier
    journal = Column(String, nullable=True)
    publisher = Column(String, nullable=True)
    attempted_metadata_at = Column(DateTime(timezone=True), nullable=True)
    # Per-field provenance for agent-filled metadata:
    # {field: {source_url, filled_by, confidence, filled_at}}
    field_provenance = Column(JSONB, nullable=True)

    size_in_kb = Column(Integer, nullable=True)  # Size of the paper file in KB

    # Some papers can be forked/duplicated from other papers (across users). To handle this, we store the parent paper ID of the original paper.
    parent_paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="SET NULL"),
        nullable=True,
    )

    user = relationship("User", back_populates="papers")
    conversations = relationship(
        "Conversation",
        back_populates="paper",
        cascade="all, delete-orphan",
        primaryjoin=lambda: and_(
            Paper.id == foreign(Conversation.conversable_id),
            Conversation.conversable_type == ConversableType.PAPER.value,
        ),
    )
    paper_notes = relationship(
        "PaperNote", back_populates="paper", cascade="all, delete-orphan"
    )

    audio_overviews = relationship(
        "AudioOverview",
        cascade="all, delete-orphan",
        primaryjoin=lambda: and_(
            Paper.id == foreign(AudioOverview.conversable_id),
            AudioOverview.conversable_type == ConversableType.PAPER.value,
        ),
        overlaps="audio_overviews",
    )

    audio_overview_jobs = relationship(
        "AudioOverviewJob",
        cascade="all, delete-orphan",
        primaryjoin=lambda: and_(
            Paper.id == foreign(AudioOverviewJob.conversable_id),
            AudioOverviewJob.conversable_type == ConversableType.PAPER.value,
        ),
        overlaps="audio_overview_jobs",
    )

    paper_images = relationship(
        "PaperImage", back_populates="paper", cascade="all, delete-orphan"
    )

    project_papers = relationship("ProjectPaper", back_populates="paper")

    tags = relationship(
        "PaperTag",
        secondary="paper_tag_association",
        back_populates="papers",
    )


class PaperPassage(Base):
    __tablename__ = "paper_passages"

    __table_args__ = (
        UniqueConstraint("paper_id", "start_line"),
        Index("ix_paper_passages_ts_vector", "ts_vector", postgresql_using="gin"),
    )

    id = Column(BigInteger, Identity(always=True), primary_key=True)
    paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    start_line = Column(Integer, nullable=False)
    end_line = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    ts_vector = Column(TSVECTOR, nullable=True)

    paper = relationship("Paper")


class Project(Base):
    __tablename__ = "project"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    admin_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    project_roles = relationship("ProjectRole", back_populates="project")
    project_papers = relationship("ProjectPaper", back_populates="project")

    audio_overviews = relationship(
        "AudioOverview",
        cascade="all, delete-orphan",
        primaryjoin=lambda: and_(
            Project.id == foreign(AudioOverview.conversable_id),
            AudioOverview.conversable_type == ConversableType.PROJECT.value,
        ),
        overlaps="audio_overviews",
    )

    audio_overview_jobs = relationship(
        "AudioOverviewJob",
        cascade="all, delete-orphan",
        primaryjoin=lambda: and_(
            Project.id == foreign(AudioOverviewJob.conversable_id),
            AudioOverviewJob.conversable_type == ConversableType.PROJECT.value,
        ),
        overlaps="audio_overview_jobs",
    )
    invitations = relationship(
        "ProjectRoleInvitation", back_populates="project", cascade="all, delete-orphan"
    )


class ProjectRoleInvitation(Base):
    __tablename__ = "project_role_invitations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    email = Column(String, nullable=False)
    invited_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    role = Column(String, nullable=False)
    invited_at = Column(DateTime(timezone=True), server_default=func.now())
    accepted_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    inviter = relationship(
        "User", foreign_keys=[invited_by], back_populates="invitations"
    )
    project = relationship(
        "Project", back_populates="invitations", foreign_keys=[project_id]
    )


class ProjectRole(Base):
    __tablename__ = "project_role"

    __table_args__ = (
        Index("ix_project_role_project_id_user_id", "project_id", "user_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    role = Column(String, nullable=False, default=ProjectRoles.ADMIN)

    project = relationship("Project", back_populates="project_roles")
    user = relationship("User", back_populates="project_roles")


class Organization(Base):
    """
    A team (e.g., a lab group) whose admin pays for seats on behalf of its members.
    Members get the org's plan limits; papers, projects, etc. stay user-owned.
    """

    __tablename__ = "organizations"

    __table_args__ = (CheckConstraint("plan = 'team'", name="check_organization_plan"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)

    # Billing: one seat-based Stripe subscription per org, paid by an admin.
    # `status` is only meaningful once a Stripe subscription exists.
    plan = Column(
        String,
        nullable=False,
        default=SubscriptionPlan.TEAM.value,
        server_default=SubscriptionPlan.TEAM.value,
    )
    status = Column(String, nullable=False, default=SubscriptionStatus.INCOMPLETE)
    seats = Column(Integer, nullable=False, default=1)
    current_period_start = Column(DateTime(timezone=True), nullable=True)
    current_period_end = Column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end = Column(Boolean, default=False)
    canceled_at = Column(DateTime(timezone=True), nullable=True)
    stripe_customer_id = Column(String, nullable=True)
    stripe_subscription_id = Column(String, nullable=True, unique=True)
    stripe_price_id = Column(String, nullable=True)

    memberships = relationship(
        "OrganizationMembership",
        back_populates="organization",
        cascade="all, delete-orphan",
    )
    invitations = relationship(
        "OrganizationInvitation",
        back_populates="organization",
        cascade="all, delete-orphan",
    )


class OrganizationMembership(Base):
    __tablename__ = "organization_membership"

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "user_id", name="uq_organization_membership_org_user"
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id = Column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String, nullable=False, default=OrganizationRoles.MEMBER)

    organization = relationship("Organization", back_populates="memberships")
    user = relationship("User", back_populates="organization_memberships")


class OrganizationInvitation(Base):
    """
    A pending seat in an organization. Only the account whose email exactly
    matches `email` can accept it, so a forwarded invite can't hand out a paid seat.
    """

    __tablename__ = "organization_invitations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id = Column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    email = Column(String, nullable=False, index=True)
    invited_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role = Column(String, nullable=False, default=OrganizationRoles.MEMBER)
    invited_at = Column(DateTime(timezone=True), server_default=func.now())
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    # Invitations can be added while setting up a team, before it's paid for.
    # The email goes out once the team is paid; until then this stays NULL.
    email_sent_at = Column(DateTime(timezone=True), nullable=True)

    organization = relationship("Organization", back_populates="invitations")
    inviter = relationship("User", foreign_keys=[invited_by])


class ProjectPaper(Base):
    """
    Association table for linking papers and projects. This is because projects can have many papers and papers can belong to many projects.
    """

    __tablename__ = "project_paper"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("project.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    project = relationship("Project", back_populates="project_papers")
    paper = relationship("Paper", back_populates="project_papers")


class ProjectAudioOverview(Base):
    __tablename__ = "project_audio_overview"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    audio_overview_id = Column(
        UUID(as_uuid=True),
        ForeignKey("audio_overviews.id", ondelete="CASCADE"),
        nullable=False,
    )


class PaperImage(Base):
    __tablename__ = "paper_images"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    paper_id = Column(
        UUID(as_uuid=True), ForeignKey("papers.id", ondelete="CASCADE"), nullable=False
    )
    s3_object_key = Column(String, nullable=False)
    image_url = Column(String, nullable=False)
    format = Column(String, nullable=False)  # e.g., 'png', 'jpg'

    size_bytes = Column(Integer, nullable=False)  # Size of the image in bytes
    width = Column(Integer, nullable=False)  # Width of the image in pixels
    height = Column(Integer, nullable=False)  # Height of the image in pixels

    page_number = Column(
        Integer, nullable=False
    )  # Page number where the image is located
    image_index = Column(Integer, nullable=False)  # Index of the image in the paper

    caption = Column(Text, nullable=True)  # Optional caption for the image

    placeholder_id = Column(String, nullable=True)  # Placeholder ID for the image

    paper = relationship("Paper", back_populates="paper_images")


class PaperNote(Base):
    __tablename__ = "paper_notes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Ensure each document has only one associated paper note
    paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)

    user = relationship("User", back_populates="paper_notes")

    paper = relationship("Paper", back_populates="paper_notes")


class HighlightType(str, Enum):
    TOPIC = "topic"
    MOTIVATION = "motivation"
    METHOD = "method"
    EVIDENCE = "evidence"
    RESULT = "result"
    IMPACT = "impact"
    GENERAL = "general"


class Highlight(Base):
    __tablename__ = "highlights"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    paper_id = Column(
        UUID(as_uuid=True), ForeignKey("papers.id", ondelete="CASCADE"), nullable=False
    )
    raw_text = Column(Text, nullable=False)
    type = Column(String, nullable=True)  # HighlightType enum value)

    # Position (exact for user, hints for AI)
    start_offset = Column(Integer, nullable=True)
    end_offset = Column(Integer, nullable=True)
    page_number = Column(Integer, nullable=True)

    position = Column(JSONB, nullable=True)

    # Role
    # This can be user for user-created highlights or assistant for AI-generated highlights
    role = Column(String, nullable=False, default="user")  # 'user' or 'assistant'
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    color = Column(String, nullable=True, default="blue")
    zotero_annotation_key = Column(String, nullable=True)

    __table_args__ = (
        Index(
            "uq_highlight_paper_zotero_annotation_key",
            "paper_id",
            "zotero_annotation_key",
            unique=True,
            postgresql_where=(zotero_annotation_key.isnot(None)),
        ),
    )

    # Relationships
    user = relationship("User", back_populates="highlights")
    annotations = relationship(
        "Annotation", back_populates="highlight", cascade="all, delete-orphan"
    )


class Annotation(Base):
    __tablename__ = "annotations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # The associated highlight
    highlight_id = Column(
        UUID(as_uuid=True), ForeignKey("highlights.id"), nullable=False
    )

    # The associated paper
    paper_id = Column(
        UUID(as_uuid=True), ForeignKey("papers.id", ondelete="CASCADE"), nullable=False
    )
    content = Column(Text, nullable=False)

    # Role tracking
    role = Column(String, nullable=False, default="user")  # 'user' or 'assistant'
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    # Relationships
    user = relationship("User", back_populates="annotations")
    highlight = relationship("Highlight", back_populates="annotations")


class AudioOverviewJob(Base):
    __tablename__ = "audio_overview_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    conversable_id = Column(UUID(as_uuid=True), nullable=False)
    conversable_type = Column(String, nullable=False, default=ConversableType.PAPER)
    conversable = generic_relationship("conversable_type", "conversable_id")

    status = Column(String, nullable=False, default=JobStatus.PENDING)
    status_message = Column(String, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="audio_overview_jobs")

    # Specific relationship for papers (viewonly)
    paper = relationship(
        "Paper",
        primaryjoin=lambda: and_(
            foreign(AudioOverviewJob.conversable_id) == Paper.id,
            AudioOverviewJob.conversable_type == ConversableType.PAPER.value,
        ),
        viewonly=True,
    )

    __table_args__ = (
        CheckConstraint(
            "(conversable_type = 'paper' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'project' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'everything' AND conversable_id IS NULL)",
            name="check_audio_overview_job_conversable_consistency",
        ),
    )


class AudioOverview(Base):
    __tablename__ = "audio_overviews"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    s3_object_key = Column(
        String, nullable=False
    )  # Store the S3 object key of the wav file

    transcript = Column(Text, nullable=True)

    citations = Column(
        JSONB, nullable=True
    )  # Store citations in a JSONB format for flexibility. Typically, it would be a list of dicts with keys like `index` and `text`.

    title = Column(String, nullable=True)

    conversable_id = Column(UUID(as_uuid=True), nullable=False)
    conversable_type = Column(String, nullable=False, default=ConversableType.PAPER)
    conversable = generic_relationship("conversable_type", "conversable_id")

    # Specific relationship for papers (viewonly)
    paper = relationship(
        "Paper",
        primaryjoin=lambda: and_(
            foreign(AudioOverview.conversable_id) == Paper.id,
            AudioOverview.conversable_type == ConversableType.PAPER.value,
        ),
        viewonly=True,
    )

    __table_args__ = (
        CheckConstraint(
            "(conversable_type = 'paper' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'project' AND conversable_id IS NOT NULL) OR "
            "(conversable_type = 'everything' AND conversable_id IS NULL)",
            name="check_audio_overview_conversable_consistency",
        ),
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    __table_args__ = (
        CheckConstraint(
            "plan IN ('basic', 'researcher')", name="check_subscription_plan"
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )

    # Subscription details
    plan = Column(String, nullable=False, default=SubscriptionPlan.BASIC)
    status = Column(String, nullable=False, default=SubscriptionStatus.ACTIVE)

    # Billing period
    current_period_start = Column(DateTime(timezone=True), nullable=True)
    current_period_end = Column(DateTime(timezone=True), nullable=True)

    # Stripe integration fields
    stripe_customer_id = Column(String, nullable=True)
    stripe_subscription_id = Column(String, nullable=True)
    stripe_price_id = Column(String, nullable=True)

    # Cancel at period end flag
    cancel_at_period_end = Column(Boolean, default=False)

    # Stripe Subscription Schedule ID (for deferred interval changes)
    stripe_schedule_id = Column(String, nullable=True)

    # When the subscription was canceled, if it was
    canceled_at = Column(DateTime(timezone=True), nullable=True)

    # Relationship with User
    user = relationship("User", back_populates="subscription")


class Onboarding(Base):
    __tablename__ = "onboarding"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Basic user information
    name = Column(String, nullable=True)
    email = Column(String, nullable=True)
    company = Column(String, nullable=True)

    # Research fields (stored as comma-separated string)
    research_fields = Column(String, nullable=True)
    research_fields_other = Column(String, nullable=True)

    # Job titles (stored as comma-separated string)
    job_titles = Column(String, nullable=True)
    job_titles_other = Column(String, nullable=True)

    # Reading frequency
    reading_frequency = Column(String, nullable=True)

    # Referral source
    referral_source = Column(String, nullable=True)
    referral_source_other = Column(String, nullable=True)

    user = relationship("User", back_populates="onboarding")


class DiscoverSearch(Base):
    __tablename__ = "discover_searches"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    question = Column(Text, nullable=False)
    subqueries = Column(JSONB, nullable=True)
    results = Column(JSONB, nullable=True)

    user = relationship("User")


class DataTableExtractionJob(Base):
    __tablename__ = "data_table_extraction_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    project_id = Column(
        UUID(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=True
    )

    columns = Column(ARRAY(String), nullable=True)  # Columns to extract
    # Sparse subset of `columns` by label — only columns needing special
    # handling get an entry; plain primitive columns appear in `columns` alone:
    #   {"label", "kind": "computed", "spec", "inputs": [column labels]}
    #     — produced by the compute agent after extraction
    #   {"label", "kind": "list"} — list-valued extraction column
    column_plan = Column(JSONB, nullable=True)

    task_id = Column(String, nullable=True)  # For tracking task in Celery

    status = Column(String, nullable=False, default=JobStatus.PENDING)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    error_message = Column(Text, nullable=True)

    user = relationship("User")
    project = relationship("Project")

    # Relationship to results
    result = relationship(
        "DataTableExtractionResult",
        back_populates="job",
        uselist=False,
        cascade="all, delete-orphan",
    )


class DataTableExtractionResult(Base):
    """
    Stores the result of a data table extraction job.
    Contains the columns extracted and links to individual row results.
    """

    __tablename__ = "data_table_extraction_results"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title = Column(String, nullable=True)
    job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("data_table_extraction_jobs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    success = Column(Boolean, nullable=False, default=True)
    columns = Column(ARRAY(String), nullable=False)  # List of column names
    row_failures = Column(
        ARRAY(UUID(as_uuid=True)), nullable=True, default=[]
    )  # List of paper IDs that failed
    # Compute-agent provenance for computed columns — everything needed to
    # review or re-run the computation without re-extraction:
    #   {
    #     "version": 1,
    #     "specs": [{"label", "spec", "inputs": [column labels]}],
    #     "inputs_snapshot": {"rows": [{"paper_id", "paper_title",
    #         "cells": {column: {"value", "entries"?: [{"key", "value"}]}}}]},
    #         # the exact JSON the script read — input columns only, no citations
    #     "script": "...",   # final Python source that ran in the sandbox
    #     "stdout": "...",   # its captured output, shown in the "view code" UI
    #     "warnings": [...], # script-reported + server-side (e.g. unknown ids)
    #     "attempts": 1,     # generation attempts incl. error-repair rounds
    #   }
    # Null for tables without computed columns.
    compute_provenance = Column(JSONB, nullable=True)

    job = relationship("DataTableExtractionJob", back_populates="result")
    rows = relationship(
        "DataTableRow",
        back_populates="data_table",
        cascade="all, delete-orphan",
    )


class ReferralCode(Base):
    __tablename__ = "referral_codes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    code = Column(String(16), nullable=False, unique=True, index=True)

    user = relationship("User", back_populates="referral_code")


class Referral(Base):
    __tablename__ = "referrals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    referrer_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    referee_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )

    code_used = Column(String(16), nullable=False)
    attribution_method = Column(
        String, nullable=False, default=ReferralAttributionMethod.LINK
    )
    status = Column(
        String, nullable=False, default=ReferralStatus.ATTRIBUTED, index=True
    )

    converted_at = Column(DateTime(timezone=True), nullable=True)
    credit_available_at = Column(DateTime(timezone=True), nullable=True)

    referrer_credit_cents = Column(Integer, nullable=False, default=600)

    # Stripe coupon issued to the referee for 50% off their first month.
    referee_coupon_id = Column(String, nullable=True)
    # Stripe Customer balance transaction created when credit becomes spendable.
    stripe_balance_transaction_id = Column(String, nullable=True)

    fraud_reason = Column(Text, nullable=True)

    referrer = relationship(
        "User", foreign_keys=[referrer_user_id], back_populates="referrals_made"
    )
    referee = relationship(
        "User", foreign_keys=[referee_user_id], back_populates="referral_received"
    )

    __table_args__ = (
        CheckConstraint(
            "referrer_user_id <> referee_user_id",
            name="check_referral_no_self_referral",
        ),
    )


class DataTableRow(Base):
    """
    Stores a single row of extracted data for a paper.
    The 'values' field is JSONB containing: {column_name: {value: str, citations: [{text, index}]}}
    """

    __tablename__ = "data_table_rows"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    data_table_id = Column(
        UUID(as_uuid=True),
        ForeignKey("data_table_extraction_results.id", ondelete="CASCADE"),
        nullable=False,
    )
    paper_id = Column(
        UUID(as_uuid=True),
        ForeignKey("papers.id", ondelete="CASCADE"),
        nullable=False,
    )
    values = Column(JSONB, nullable=False, default={})
    # values schema: {
    #   "column_name": {
    #     "value": "extracted value",
    #     "citations": [{"text": "citation text", "index": 1}, ...]
    #   }
    # }

    data_table = relationship("DataTableExtractionResult", back_populates="rows")
    paper = relationship("Paper")

    # Index for efficient lookups by paper
    __table_args__ = (
        Index("ix_data_table_rows_paper_id", "paper_id"),
        Index("ix_data_table_rows_data_table_id", "data_table_id"),
    )
