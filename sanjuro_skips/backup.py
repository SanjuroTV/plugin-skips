"""Intros & credits' part of a backup: the marks by fingerprint, and the series it doesn't look in, by title (on or
off is the plugin's state, which the backup keeps; a pause is this server's). Section version 1."""

from sqlalchemy import select

from sanjuro.plugin_api import library
from sanjuro.plugin_api.models import Series, utcnow
from . import ctx
from .models import SkipMarks, SkipSeries

CHUNK = 1000


def export(db, out):
    """Its files; `skip_marks` and `skip_series` walked by primary key, a chunk at a time."""
    marks, last = [], ""
    while True:
        rows = list(db.scalars(select(SkipMarks).where(SkipMarks.fingerprint > last).order_by(SkipMarks.fingerprint).limit(CHUNK)))
        if not rows:
            break
        for m in rows:
            marks.append(
                {
                    "fingerprint": m.fingerprint,
                    "intro": [m.intro_start_s, m.intro_end_s] if m.intro_start_s is not None else None,
                    "credits": m.credits_start_s,
                    "intro_source": m.intro_source,
                    "credits_source": m.credits_source,
                    "intro_votes": m.intro_votes,
                    "algorithm": m.algorithm,
                }
            )
        last = rows[-1].fingerprint
    out.json("marks.json", marks)
    titles, after = [], 0
    while True:
        ids = list(
            db.scalars(
                select(SkipSeries.series_id)
                .where(SkipSeries.series_id > after, SkipSeries.off.is_(True))
                .order_by(SkipSeries.series_id)
                .limit(CHUNK)
            )
        )
        if not ids:
            break
        titles += db.scalars(select(Series.title).where(Series.id.in_(ids)))
        after = ids[-1]
    out.json("series.json", sorted(titles))
    return {"marks": len(marks), "series_off": len(titles)}


def replace(db, section):
    """Load a backup's section into the library being restored (`db`, a write transaction). Returns its counts."""
    readable = {}
    for entry in section.json("marks.json", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("fingerprint"), str) or len(entry["fingerprint"]) > 64:
            continue
        intro = entry.get("intro")
        if intro is not None and not (
            isinstance(intro, list) and len(intro) == 2 and all(isinstance(t, (int, float)) for t in intro) and intro[0] < intro[1]
        ):
            continue
        credits = entry.get("credits")
        if credits is not None and not isinstance(credits, (int, float)):
            continue
        readable[entry["fingerprint"]] = (entry, intro, credits)
    for entry, intro, credits in readable.values():
        db.add(
            SkipMarks(
                fingerprint=entry["fingerprint"],
                checked_at=utcnow(),
                algorithm=entry["algorithm"] if isinstance(entry.get("algorithm"), int) else 0,
                intro_start_s=intro[0] if intro else None,
                intro_end_s=intro[1] if intro else None,
                intro_source=entry.get("intro_source") if entry.get("intro_source") in ("audio", "hand") else None,
                intro_votes=entry["intro_votes"] if isinstance(entry.get("intro_votes"), int) else 0,
                credits_start_s=credits,
                credits_source=entry.get("credits_source") if entry.get("credits_source") in ("audio", "dark", "hand") else None,
            )
        )
    off = 0
    for title in dict.fromkeys(t for t in section.json("series.json", []) if isinstance(t, str)):
        series = library.series_by_title(db, title)
        if series is not None and db.get(SkipSeries, series.id) is None:
            db.add(SkipSeries(series_id=series.id, off=True))
            off += 1
    ctx().log.info("Restored %d marks and %d series switches", len(readable), off)
    return {"marks": len(readable), "series_off": off}
