"""Intros & credits: where each episode's opening titles and end credits are, so players can skip them. A plugin
(Sanjuro’s docs/plans/2026-12-08-19-25-00-plugins.md); the feature's own plan is
Sanjuro’s docs/plans/2026-12-07-23-24-06-skip-intro-and-credits.md.

- `detect`: finding them, by comparing a season's episodes (audio fingerprints, the dark ending).
- `config`: on or off, and the server's window, for its settings page.
- `marks`: the marks per file (`skip_marks`): read for the player, set by hand in Library.
- `queue`: its queue's reasons and which seasons it queues; the queue itself is the core's (`QUEUE`).
- `signals`: what moves a season up the queue, on the core's events.
- `walk`: the backfill that queues every season once for each version of the detection.
- `worker`: the queue's `process`, checking one season.
- `web`, `backup`: its pages and how its jobs are shown, its part of a backup.
"""

from sanjuro.plugin_api import BackupSection, Event, NavItem, Plugin, Pref, Queue, Read, Scan, Slot, Walk, Weight

from . import models  # noqa: F401  (its tables, for the metadata)

NAME = "skips"
# The release: `v` and this is its tag.
VERSION = "1.0.0"


def ctx():
    from sanjuro.plugin_api import context

    return context(NAME)


def _signal(name):
    def run(ctx, db, **data):
        from . import signals

        return getattr(signals, name)(db, **data)

    return run


def _blueprint():
    from .web import bp

    return bp


def _api():
    from .web import api_blueprint

    return api_blueprint()


def _slot(name):
    def run(ctx, db, **page):
        from . import web

        return getattr(web, name)(db, **page)

    return run


def _watch(ctx, db, video):
    from . import web

    return web.watch_data(db, video)


def _segments(ctx, db, videos):
    from . import marks

    return marks.segments(db, videos)


def _export(ctx, db, out):
    from . import backup

    return backup.export(db, out)


def _replace(ctx, db, section):
    from . import backup

    return backup.replace(db, section)


def _lazy(module, name):
    """One of its functions, imported when it's first called (the manifest loads with the server)."""

    def run(*args, **kwargs):
        import importlib

        return getattr(importlib.import_module(f"{__name__}.{module}"), name)(*args, **kwargs)

    return run


def _available():
    from .worker import available

    return available()


def _reasons():
    from .queue import REASONS

    return REASONS


QUEUE = Queue(
    name="seasons",
    label="Intros & credits",
    verb="Checking",
    description="Finds each episode’s opening titles and end credits by comparing the episodes of a season, so players can skip them.",
    subjects=("season",),
    process=_lazy("worker", "process"),
    describe=_lazy("web", "describe"),
    outcome=_lazy("web", "outcome_text"),
    reasons=_reasons(),
    when="nightly",
    heavy=True,
    weight=Weight("count", "episodes", per_s=1 / 25),
    noun=("season", "seasons"),
    can_run=_available,
    unavailable="This server’s ffmpeg can’t make audio fingerprints (Chromaprint)",
    walks=(Walk("backfill", "series", "backfill", _lazy("walk", "rows"), batch=200, per_turn=4, every="once",
                version=_lazy("walk", "version"), again=True),),  # fmt: skip
    who="scan",
    caught_up="Every season has been checked",
    next_hint="In the order they’ll run. Seasons someone is watching go first.",
)


PLUGIN = Plugin(
    name=NAME,
    label="Intros & credits",
    version=VERSION,
    description="Finds where each episode's opening titles and end credits are, so players can skip them.",
    in_short={"files": "Listens to each episode’s sound, to find the opening titles and credits.", "programs": "ffmpeg."},
    api="1.1",
    license="Apache-2.0",
    package=__name__,
    tables=("skip_marks", "skip_series"),
    reads=(
        Read("videos", "the episodes of each season, in order"),
        Read("media_files", "each episode's file and fingerprint"),
        Read("series", "the series it looks in"),
    ),
    scans=(
        Scan(
            "backfill", "series",
            "turning it on walks every series once, in keyset batches of 200, to queue each season", "2026-12-07",
        ),
    ),  # fmt: skip
    events=(
        Event("videos.added", _signal("on_new_videos"), "a scan found new episodes, to check their seasons"),
        Event("progress.saved", _signal("on_progress"), "someone started an episode, to check its season sooner"),
        Event("my_list.added", _signal("on_my_list"), "an episode or series was saved, to check it sooner"),
    ),
    queues=(QUEUE,),
    programs=("ffmpeg",),
    media="it listens to each episode's audio",
    nav=(NavItem("skips", "Intros & credits", "skips.queue", "scan", ("skips.settings",)),),
    settings_page="skips.settings",
    stylesheet="css/skips.css",
    slots=(
        Slot("video_edit", "skips/_video.html", _slot("video_section"), "A panel on an episode's edit page"),
        Slot("series_edit", "skips/_series.html", _slot("series_section"), "A panel on a series' edit page"),
    ),
    page_data={"watch": _watch},
    provides={"segments": _segments},
    backup=BackupSection(1, _export, _replace, "the marks found or set by hand, and the series it skips"),
    blueprint=_blueprint,
    api_blueprint=_api,
    prefs=(Pref("intros", "switch", False, "Skip intros", "Jump past an episode's opening titles by itself."),),
)
