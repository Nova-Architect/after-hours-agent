"""Database models and session handling."""
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
)

import config

engine = create_engine(config.DATABASE_URL, pool_pre_ping=True)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    """One after-hours enquiry thread with a single caller."""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    caller_number: Mapped[str] = mapped_column(String(20), index=True)
    # open -> collecting info | complete -> we have what we need
    # opted_out -> caller sent STOP, do not message again
    # closed -> was opted_out, caller sent START later
    status: Mapped[str] = mapped_column(String(20), default="open")
    # How many times we have asked for each optional field. The handler is
    # stateless between messages, so "ask twice then stop" needs a counter
    # stored in the row rather than held in memory.
    name_asks: Mapped[int] = mapped_column(Integer, default=0)
    time_asks: Mapped[int] = mapped_column(Integer, default=0)
    inbound_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation",
        order_by="Message.created_at",
        cascade="all, delete-orphan",
    )


class Message(Base):
    """A single SMS in either direction."""

    __tablename__ = "messages"
    # Twilio retries webhooks on non-2xx responses and on timeouts, so the
    # same inbound SMS can hit /sms more than once. MessageSid is stable
    # across retries -- this constraint is what makes the handler idempotent.
    __table_args__ = (UniqueConstraint("twilio_sid", name="uq_messages_twilio_sid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    direction: Mapped[str] = mapped_column(String(10))  # "inbound" | "outbound"
    body: Mapped[str] = mapped_column(Text)
    twilio_sid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Enquiry(Base):
    """Structured result extracted from a conversation.

    Filled in turn by turn, so partial progress survives between messages.
    """

    __tablename__ = "enquiries"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), unique=True
    )
    caller_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    preferred_time: Mapped[str | None] = mapped_column(String(200), nullable=True)
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # True when we closed without a clear reason -- owner should eyeball these.
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    digest_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def init_db() -> None:
    """Create tables. Switch to Alembic once the schema settles."""
    Base.metadata.create_all(engine)


def get_session() -> Session:
    return Session(engine)


def is_opted_out(session: Session, caller_number: str) -> bool:
    return (
        session.query(Conversation)
        .filter(
            Conversation.caller_number == caller_number,
            Conversation.status == "opted_out",
        )
        .first()
        is not None
    )


def clear_opt_out(session: Session, caller_number: str) -> None:
    session.query(Conversation).filter(
        Conversation.caller_number == caller_number,
        Conversation.status == "opted_out",
    ).update({"status": "closed"})


def get_or_create_open_conversation(session: Session, caller_number: str) -> Conversation:
    """Find this caller's open thread, or start a new one."""
    convo = (
        session.query(Conversation)
        .filter(
            Conversation.caller_number == caller_number,
            Conversation.status == "open",
        )
        .order_by(Conversation.started_at.desc())
        .first()
    )
    if convo is None:
        convo = Conversation(caller_number=caller_number)
        session.add(convo)
        session.flush()
    return convo