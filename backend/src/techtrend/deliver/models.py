"""DELIVER layer tables."""

from __future__ import annotations

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from techtrend.platform.db import Base


class SlackPost(Base):
    """The durable record that a story has been announced.

    The jobs table dedups in-flight work, but `purge_done` eventually deletes
    those rows -- so the job queue cannot be the memory of what was posted.
    This table is. Without it, a queue purge re-announces the whole corpus.
    """

    __tablename__ = "slack_posts"
    __table_args__ = (PrimaryKeyConstraint("story_id", "channel"),)

    story_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("stories.id", ondelete="CASCADE"), nullable=False
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    # Slack's message id, and the parent for follow-up replies in-thread.
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    # Source count as of the last message sent about this story; a later merge
    # raising it above this is what earns a threaded follow-up.
    source_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    # The threaded summary reply, when one was posted. NULL means a guard
    # declined it (thin extraction, no body, model returned SKIP) -- which is a
    # normal outcome, not a failure. Recorded so a future reformat can address
    # the message directly instead of scanning the thread for it.
    summary_ts: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DailyDigest(Base):
    """One row per local day that has been reported, per channel.

    `day` is a DATE in the digest timezone, not a UTC instant: the thing that
    must happen exactly once is "the 1st of September in Sao Paulo", and the
    UTC instant that corresponds to changes with the offset.
    """

    __tablename__ = "daily_digests"
    __table_args__ = (PrimaryKeyConstraint("day", "channel"),)

    day: Mapped[date] = mapped_column(Date, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    story_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BriefFact(Base):
    """One event the briefs know about, and when the reader was told.

    Dates are local days in `brief_timezone`: "already told on Tuesday" is a
    statement about the reader's day, not a UTC instant.
    """

    __tablename__ = "brief_facts"
    __table_args__ = (Index("ix_brief_facts_last_seen", "last_seen"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    entity: Mapped[str] = mapped_column(Text, nullable=False)
    event: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    event_date: Mapped[date | None] = mapped_column(Date)
    deadline: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    embedding: Mapped[list[float]] = mapped_column(Vector(384), nullable=False)
    first_seen: Mapped[date] = mapped_column(Date, nullable=False)
    last_seen: Mapped[date] = mapped_column(Date, nullable=False)
    posted_on: Mapped[date | None] = mapped_column(Date)
    reminded_on: Mapped[date | None] = mapped_column(Date)
