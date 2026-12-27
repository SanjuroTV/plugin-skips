"""Checking one season for its intros and credits: the queue's `process` (the core runs the queue, one season at a
time, in the server's nightly window or "while nobody's watching", taking turns with other heavy work). Someone
pressing play stops it between episodes; the season goes back to its place, and the fingerprints made so far are
kept for next time.

`flask plugins run skips` takes one turn of the queue, as the server would.
"""

from pathlib import Path

from flask import current_app
from sqlalchemy import select

from sanjuro.plugin_api.models import MediaFile, Series, Video
from sanjuro.plugin_api.queue import Done, Failed, Gone, Stopped
from . import ctx, detect, marks
from .models import SkipSeries

PRINTS = "prints"
# Where the fingerprints were kept before this was a plugin: moved into its folder when it first runs.
OLD_PRINTS = "skips"
UNAVAILABLE = "This server’s ffmpeg can’t make audio fingerprints (Chromaprint)"


def available():
    return detect.available()


def prints_path(folder, fingerprint):
    """Where a file's audio fingerprints are kept: under the plugin's own folder."""
    return Path(folder) / PRINTS / fingerprint[:2] / f"{fingerprint}.fp"


def load_prints(data_dir, fingerprint):
    try:
        return detect.Prints.load(prints_path(data_dir, fingerprint).read_bytes())
    except OSError:
        return None


def save_prints(data_dir, fingerprint, prints):
    path = prints_path(data_dir, fingerprint)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(prints.dump())
    tmp.replace(path)


def season_episodes(db, series_id, season_no):
    """The season's visible episodes in order, with their files: a range of `ix_videos_series`, then the files by
    primary key `IN (...)`. `[(video, file)]`."""
    videos = list(
        db.scalars(
            select(Video)
            .where(Video.series_id == series_id, Video.visible.is_(True), Video.season_no == season_no)
            .order_by(Video.season_no, Video.episode_no, Video.id)
        )
    )
    files = {f.id: f for f in db.scalars(select(MediaFile).where(MediaFile.id.in_([v.file_id for v in videos])))}
    return [(v, files[v.file_id]) for v in videos if v.file_id in files]


def check(series_id, season_no, should_stop=lambda: False, progress=lambda done, of: None):
    """Check one season: fingerprint what has none, compare, and write the marks. Returns
    `(outcome, episodes, found_intro, found_credits)`; outcome "stopped" when it was stopped partway."""
    data_dir = ctx().files
    root = ctx().media
    with ctx().read() as read:
        series = read.get(Series, series_id)
        if series is None:
            return "gone", 0, 0, 0
        switch = read.get(SkipSeries, series_id)
        if switch is not None and switch.off:
            return "off", 0, 0, 0
        rows = season_episodes(read, series_id, season_no)
        read.expunge_all()
    episodes = []
    for done, (video, media_file) in enumerate(rows):
        if should_stop():
            return "stopped", len(rows), 0, 0
        progress(done, len(rows))
        duration = video.duration_s or (media_file.probe or {}).get("duration") or 0
        episode = detect.Episode(media_file.fingerprint, root / media_file.path, duration)
        if duration > 0 and episode.path.is_file():
            episode.prints = load_prints(data_dir, media_file.fingerprint)
            if episode.prints is None:
                episode.prints = detect.episode_prints(episode.path, duration)
                if episode.prints is not None:
                    save_prints(data_dir, media_file.fingerprint, episode.prints)
        episodes.append(episode)
    progress(len(rows), len(rows))
    found = detect.check_season(episodes, should_stop=should_stop)
    if found is None:
        return "stopped", len(rows), 0, 0
    intro = credits = 0
    with ctx().write() as db:
        for episode in episodes:
            row = marks.store_found(db, episode.key, found.get(episode.key))
            intro += row.intro_start_s is not None
            credits += row.credits_start_s is not None
    return "done", len(rows), intro, credits


def _move_prints():
    old = Path(current_app.config["DATA_DIR"]) / OLD_PRINTS
    new = ctx().files / PRINTS
    if old.is_dir() and not new.exists():
        old.rename(new)


def process(ctx_, job, run):
    """Check one season: `Done` with what it found, `Stopped` when it was stopped partway, or why not."""
    _move_prints()
    try:
        outcome, episodes, intro, credits = check(job.subject, job.part, should_stop=run.should_stop, progress=run.progress)
    except (OSError, RuntimeError) as error:
        return Failed(str(error))
    if outcome == "stopped":
        return Stopped()
    if outcome == "gone":
        return Gone("the series is gone")
    if outcome == "off":
        return Done("off")
    return Done(result={"episodes": episodes, "found_intro": intro, "found_credits": credits})
