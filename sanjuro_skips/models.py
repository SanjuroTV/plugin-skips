"""Intros & credits' tables. Its migrations (`migrations/`) make them; uninstalling drops them."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from sanjuro.plugin_api.models import Base


class SkipMarks(Base):
    """Where a file's intro and credits are, by the file's fingerprint: a replaced file is checked again, and the marks don't follow it. A row means the file was checked; NULL times mean none was found. A mark
    set by hand (source `hand`) is never overwritten by detection."""

    __tablename__ = "skip_marks"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    intro_start_s: Mapped[float | None] = mapped_column(Float)
    intro_end_s: Mapped[float | None] = mapped_column(Float)
    credits_start_s: Mapped[float | None] = mapped_column(Float)
    # audio, dark (credits only) or hand; NULL when nothing was found
    intro_source: Mapped[str | None] = mapped_column(String(16))
    credits_source: Mapped[str | None] = mapped_column(String(16))
    # How many of the season's other episodes agreed on the intro.
    intro_votes: Mapped[int] = mapped_column(Integer, default=0)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # `skips.detect.ALGORITHM` when it was checked.
    algorithm: Mapped[int] = mapped_column(Integer, default=0)
    edited_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime)


class SkipSeries(Base):
    """A series whose intros and credits aren't looked for (Library → its edit page): one row each, by id."""

    __tablename__ = "skip_series"

    series_id: Mapped[int] = mapped_column(ForeignKey("series.id", ondelete="CASCADE"), primary_key=True)
    off: Mapped[bool] = mapped_column(Boolean, default=True)
