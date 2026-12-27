"""The queue of seasons to check: the core's (`ctx.queue("seasons")`, `plugin_api.queue`), declared in the manifest.
What's here is Intros & credits' own: its reasons, and which seasons may be queued. A job is a season: subject kind
"season", the series' id and the season's number (`part`); its weight is the season's visible episodes.

Reads are bounded: the series' switches by primary key `IN (...)`, a count per season new to the queue (a range of
`ix_videos_series`), and the queue's jobs by subject (the core's, keyed).
"""

from sqlalchemy import func, select

from sanjuro.plugin_api import Reason
from sanjuro.plugin_api.models import Video
from sanjuro.plugin_api.queue import Item
from . import ctx
from .models import SkipSeries

NAME = "seasons"
KIND = "season"
REASONS = (
    Reason("watching", "Someone’s watching", "watching"),
    Reason("my_list", "In My List", "saved"),
    Reason("new", "New", "new"),
    Reason("library", "Library"),
)


def handle():
    return ctx().queue(NAME)


def season_sizes(db, keys):
    """`{(series_id, season_no): visible episodes}`: one range of `ix_videos_series` per season."""
    sizes = {}
    for series_id, season_no in keys:
        sizes[(series_id, season_no)] = db.scalar(
            select(func.count())
            .select_from(Video)
            .where(Video.series_id == series_id, Video.visible.is_(True), Video.season_no == season_no)
        )
    return sizes


def rows_for(db, keys):
    """`{(series_id, season_no): Job}` for these seasons."""
    series = {s for s, _n in keys}
    found = handle().jobs_for(db, series)
    return {k: found[k] for k in keys if k in found}


def enqueue(db, entries, now=None, sizes=None, user_id=None):
    """Queue seasons, or move them up: `entries` is `[(series_id, season_no, reason)]`, in the order they should
    run when their bands are equal. A queued season keeps the better rank; a running one is left alone; a finished
    one is queued again. Seasons of a series that's turned off, or with no visible episodes, aren't queued. `sizes`
    (from the caller's own reads) saves counting. Returns how many were queued or moved up."""
    if not entries:
        return 0
    keys = list(dict.fromkeys((s, n) for s, n, _reason in entries))
    series_ids = {s for s, _n in keys}
    off = set(db.scalars(select(SkipSeries.series_id).where(SkipSeries.series_id.in_(series_ids), SkipSeries.off.is_(True))))
    rows = rows_for(db, keys)
    fresh = [k for k in keys if (k not in rows or rows[k].state == "finished") and k[0] not in off]
    sizes = dict(sizes or {})
    sizes.update(season_sizes(db, [k for k in fresh if k not in sizes]))
    items = []
    for series_id, season_no, reason in entries:
        key = (series_id, season_no)
        if key in fresh and not sizes.get(key):
            continue
        if key not in rows and key not in fresh:
            continue
        items.append(Item(series_id, reason, kind=KIND, part=season_no, weight=sizes.get(key) or (rows[key].weight if key in rows else 0)))
    return handle().enqueue(db, items, again=True, now=now, user_id=user_id)
