"""The backfill: queue every season that has an episode not checked by the current detection, once for each
version of the detection (`detect.ALGORITHM`). Approved by the maintainer
(Sanjuro’s docs/plans/2026-12-07-23-24-06-skip-intro-and-credits.md, "Table scans and approvals"): the core walks `series` by
primary key in batches of `BATCH`, a few batches per turn of the queue, off the request path
(`plugin_api.queue.Walk`, `every="once"`, its cursor the core's). Each batch reads its series' switches by primary
key `IN (...)`, their visible episodes (a range of `ix_videos_series` per series), the episodes' files and marks by
primary key `IN (...)`, and queues the seasons that need it. After that, signals keep the queue current.
"""

from collections import defaultdict

from sqlalchemy import select

from sanjuro.plugin_api.models import MediaFile, Video
from . import detect, marks, queue
from .models import SkipSeries

BATCH = 200
TURN = 4


def version():
    return str(detect.ALGORITHM)


def rows(ctx, read, ids):
    """The seasons one batch of series needs checked, as the queue's items."""
    off = set(read.scalars(select(SkipSeries.series_id).where(SkipSeries.series_id.in_(ids), SkipSeries.off.is_(True))))
    sizes = defaultdict(int)
    episodes = []
    for series_id in ids:
        if series_id in off:
            continue
        for video in read.scalars(
            select(Video).where(Video.series_id == series_id, Video.visible.is_(True)).order_by(
                Video.season_no, Video.episode_no, Video.id
            )
        ):
            sizes[(series_id, video.season_no)] += 1
            episodes.append(video)
    files = {}
    for start in range(0, len(episodes), 500):
        file_ids = [v.file_id for v in episodes[start : start + 500]]
        files.update(read.execute(select(MediaFile.id, MediaFile.fingerprint).where(MediaFile.id.in_(file_ids))).all())
    found = {}
    prints = list(files.values())
    for start in range(0, len(prints), 500):
        found.update(marks.for_fingerprints(read, prints[start : start + 500]))
    wanted = []
    for video in episodes:
        m = found.get(files.get(video.file_id))
        if m is None or m.algorithm != detect.ALGORITHM:
            key = (video.series_id, video.season_no)
            if key not in wanted:
                wanted.append(key)
    if not wanted:
        return []
    jobs = queue.rows_for(read, wanted)
    # A season already waiting stays where it is; a finished one is checked again for the new detection.
    return [
        queue.Item(s, "library", kind=queue.KIND, part=n, weight=sizes[(s, n)])
        for s, n in wanted
        if (s, n) not in jobs or jobs[(s, n)].state == "finished"
    ]
