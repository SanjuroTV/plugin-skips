"""What moves seasons up the intros-and-credits queue, on the core's events (inside the write transaction of what
happened). Each does nothing while the feature is off. Reads are bounded: the settings by primary key, the videos, files and marks
concerned by primary key, and a few rows of `ix_videos_series`."""

from sqlalchemy import select

from sanjuro.plugin_api.models import MediaFile, Video
from . import config as skips_config, detect, marks, queue

# Seasons queued from one add to a collection (an editor can add hundreds at once; the backfill has the rest).
ADDED_MAX = 50


def _enabled(db):
    return skips_config.load(db).enabled


def _unchecked(db, videos):
    """The episodes among `videos` whose file has no marks from the current detection."""
    files = {
        f.id: f.fingerprint
        for f in db.scalars(select(MediaFile).where(MediaFile.id.in_({v.file_id for v in videos})))
    }
    found = marks.for_fingerprints(db, files.values())
    return [
        v for v in videos
        if (m := found.get(files.get(v.file_id))) is None or m.algorithm != detect.ALGORITHM
    ]  # fmt: skip


def _seasons(db, videos, reason):
    """Queue (or move up) the seasons of these episodes that still have something to check."""
    episodes = [v for v in videos if v.series_id is not None and v.kind == "episode" and v.visible]
    if not episodes:
        return
    keys = {(v.series_id, v.season_no) for v in episodes}
    rows = queue.rows_for(db, keys)
    # A season already queued just moves up; any other is queued only for an episode not checked yet.
    waiting = {k for k, row in rows.items() if row.state != "finished"}
    others = [v for v in episodes if (v.series_id, v.season_no) not in waiting]
    unchecked = {(v.series_id, v.season_no) for v in _unchecked(db, others)} if others else set()
    wanted = waiting | unchecked
    queue.enqueue(db, [(s, n, reason) for s, n in sorted(wanted)])


def on_progress(db, video, *, first, completed=False):
    """The first progress save of an episode: its season, if it still has something to check."""
    if not first or getattr(video, "series_id", None) is None or not _enabled(db):
        return
    row = db.get(Video, video.id)
    if row is not None:
        _seasons(db, [row], "watching")


def on_my_list(db, video_id=None, series_id=None, video_ids=()):
    """Added to My List or a collection: an episode's season, or a series' first season."""
    if not _enabled(db):
        return
    ids = [video_id] if video_id else list(video_ids)[:ADDED_MAX]
    videos = list(db.scalars(select(Video).where(Video.id.in_(ids)))) if ids else []
    if series_id is not None:
        first = db.scalars(
            select(Video)
            .where(Video.series_id == series_id, Video.visible.is_(True))
            .order_by(Video.season_no, Video.episode_no, Video.id)
            .limit(1)
        ).first()
        if first is not None:
            videos.append(first)
    _seasons(db, videos, "my_list")


def on_new_videos(db, video_ids):
    """Videos a scan created, or whose file it found changed: their seasons."""
    if not video_ids or not _enabled(db):
        return
    videos = list(db.scalars(select(Video).where(Video.id.in_(list(video_ids)))))
    _seasons(db, videos, "new")


def find_again(db, series_id, season_no, user_id):
    """Find again (Library): drop the season's found marks and put it at the front."""
    fingerprints = db.scalars(
        select(MediaFile.fingerprint)
        .join(Video, Video.file_id == MediaFile.id)
        .where(Video.series_id == series_id, Video.visible.is_(True), Video.season_no == season_no)
    ).all()
    marks.forget_found(db, fingerprints)
    row = queue.rows_for(db, [(series_id, season_no)]).get((series_id, season_no))
    if row is not None and row.state == "running":
        return True
    queue.enqueue(db, [(series_id, season_no, "moved")], user_id=user_id)
    row = queue.rows_for(db, [(series_id, season_no)]).get((series_id, season_no))
    return row is not None and row.state == "queued"
