"""Where a file's intro and credits are (`skip_marks`, by fingerprint): read for the player and the API, written by
the worker and by hand in Library. Every read is by primary key, one file or `IN (...)` a page's."""

from sqlalchemy import select

from sanjuro.plugin_api.models import MediaFile, utcnow
from . import detect
from .models import SkipMarks

HAND = "hand"
# The Skip intro button goes away this long before the intro's end.
INTRO_TAIL_S = 1.0


def for_fingerprint(db, fingerprint):
    return db.get(SkipMarks, fingerprint) if fingerprint else None


def for_fingerprints(db, fingerprints):
    fingerprints = [f for f in set(fingerprints) if f]
    if not fingerprints:
        return {}
    return {m.fingerprint: m for m in db.scalars(select(SkipMarks).where(SkipMarks.fingerprint.in_(fingerprints)))}


def as_data(marks):
    """`{"intro": {"start", "end"} or None, "credits": {"start"} or None}` for the player and the API."""
    if marks is None:
        return {"intro": None, "credits": None}
    intro = None
    if marks.intro_start_s is not None and marks.intro_end_s is not None and marks.intro_end_s > marks.intro_start_s:
        intro = {"start": round(marks.intro_start_s, 2), "end": round(marks.intro_end_s, 2)}
    credits = {"start": round(marks.credits_start_s, 2)} if marks.credits_start_s is not None else None
    return {"intro": intro, "credits": credits}


def segments(db, videos):
    """`{video_id: [{"kind": "intro" | "credits", "start", "end"}]}` for the core's player and the API: episodes
    only. Reads: the files by primary key `IN (...)`, then their marks likewise."""
    episodes = [v for v in videos if getattr(v, "kind", None) == "episode" and v.file_id is not None]
    if not episodes:
        return {}
    files = dict(db.execute(select(MediaFile.id, MediaFile.fingerprint).where(MediaFile.id.in_({v.file_id for v in episodes}))).all())
    found = for_fingerprints(db, files.values())
    result = {}
    for video in episodes:
        data = as_data(found.get(files.get(video.file_id)))
        parts = []
        if data["intro"]:
            parts.append({"kind": "intro", "start": data["intro"]["start"], "end": data["intro"]["end"]})
        if data["credits"]:
            parts.append({"kind": "credits", "start": data["credits"]["start"], "end": None})
        if parts:
            result[video.id] = parts
    return result


def store_found(db, fingerprint, found, now=None):
    """Write what detection found for one file (a `detect.Marks`, or None for nothing), keeping marks set by hand."""
    row = db.get(SkipMarks, fingerprint)
    if row is None:
        row = SkipMarks(fingerprint=fingerprint, intro_votes=0, algorithm=detect.ALGORITHM)
        db.add(row)
    found = found or detect.Marks()
    if row.intro_source != HAND:
        row.intro_start_s, row.intro_end_s = found.intro_start, found.intro_end
        row.intro_source = "audio" if found.intro_start is not None else None
        row.intro_votes = found.intro_votes
    if row.credits_source != HAND:
        row.credits_start_s = found.credits_start
        row.credits_source = found.credits_source
    row.checked_at = now or utcnow()
    row.algorithm = detect.ALGORITHM
    return row


def set_by_hand(db, fingerprint, user_id, *, intro=False, credits=False, now=None):
    """Set marks by hand: `intro` is `(start, end)` or None for "no intro", `credits` a start or None for "no
    credits"; False leaves that one as it is."""
    row = db.get(SkipMarks, fingerprint)
    if row is None:
        row = SkipMarks(fingerprint=fingerprint, intro_votes=0, algorithm=0)
        db.add(row)
    if intro is not False:
        row.intro_start_s, row.intro_end_s = intro if intro else (None, None)
        row.intro_source, row.intro_votes = HAND, 0
    if credits is not False:
        row.credits_start_s, row.credits_source = credits, HAND
    row.edited_at = now or utcnow()
    row.edited_by = user_id
    return row


def forget_found(db, fingerprints):
    """Drop what detection found for these files (Find again), keeping what was set by hand."""
    for row in for_fingerprints(db, fingerprints).values():
        if row.intro_source == HAND or row.credits_source == HAND:
            if row.intro_source != HAND:
                row.intro_start_s = row.intro_end_s = row.intro_source = None
                row.intro_votes = 0
            if row.credits_source != HAND:
                row.credits_start_s = row.credits_source = None
            row.algorithm = 0
        else:
            db.delete(row)
    db.flush()
