"""Intros & credits' pages: its Settings, Find again, the marks set by hand on a video's edit page, the switch and
marks on a series' edit page (both slots), and the "Skip intros" preference (the player saves it through the
core's `POST /preferences`; the API's shorthand is here). Its
queue's page, its line on Plugins › Manage and the worker are the core's (`plugin_api.queue`); this describes its
jobs for them.

Setting marks by hand needs `library.edit`; Find again `library.scan`; Settings are admins'. Reads: the settings by
primary key; a season's job by subject; the series shown by primary key `IN (...)`.
"""

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, request, url_for
from sqlalchemy import select

from sanjuro.plugin_api.models import MediaFile, Series, Video
from sanjuro.plugin_api.queue import Shown
from sanjuro.plugin_api.web import (
    edit_url, editor_required, render_template, safe_next, scanner_required, series_still, superuser_required, window_text,
)  # fmt: skip
from . import config as skips_config, ctx, marks as skip_marks, queue, signals, worker
from .models import SkipSeries

bp = Blueprint("skips", __name__, template_folder="templates")
# The profile's "Skip intros" preference (`ctx.prefs`; declared in the manifest, `skips.intros`).
INTROS = "intros"


def describe(ctx_, db, jobs):
    """How the queue page shows each season: its series and number, the series' picture, its episodes."""
    ids = {j.subject for j in jobs}
    series = {s.id: s for s in db.scalars(select(Series).where(Series.id.in_(ids)))} if ids else {}
    shown = {}
    for job in jobs:
        show = series.get(job.subject)
        if show is None:
            continue
        episodes = int(job.weight or (job.result or {}).get("episodes") or 0)
        shown[job.id] = Shown(
            f"{show.title} · Season {job.part}", image=series_still(show),
            note=f"{episodes} episode{'' if episodes == 1 else 's'}" if episodes else "",
            link=edit_url("series", show.id, "skips"),
        )  # fmt: skip
    return shown


def outcome_text(ctx_, job):
    """What a finished season found, and whether it's a problem."""
    found = job.result or {}
    if job.outcome == "done":
        episodes, intro, credits = found.get("episodes", 0), found.get("found_intro", 0), found.get("found_credits", 0)
        if not intro and not credits:
            return "nothing found", True
        first = f"Intro in {intro} of {episodes}" if intro else "No shared intro found"
        return f"{first} · Credits in {credits} of {episodes}", False
    if job.outcome == "off":
        return "skipped: turned off for this series", False
    return None


def _back():
    return safe_next(request.form.get("next")) or url_for("skips.queue")


@bp.post("/<series:series_id>/<int:season_no>/again")
@scanner_required
def again(series_id, season_no):
    """Find again: drop the season's found marks (not hand-set ones) and check it first."""
    ctx().db().rollback()
    with ctx().write() as db:
        if db.get(Series, series_id) is None:
            abort(404)
        queued = signals.find_again(db, series_id, season_no, ctx().user_id)
    if queued:
        queue.handle().wake()
    flash("Season {} goes first in the queue.".format(season_no) if queued else "That season has no episodes to check.")
    return redirect(_back())


# A video's intro and credits, set by hand


def clock(seconds):
    """`m:ss` (`h:mm:ss` past an hour), 0 included."""
    total = int(round(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


bp.add_app_template_filter(clock, "clock")


def parse_clock(text):
    """Seconds from `m:ss`, `h:mm:ss` or plain seconds; None for blank. Raises ValueError otherwise."""
    text = (text or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3 or any(not p.strip().replace(".", "", 1).isdigit() for p in parts):
        raise ValueError(text)
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds


@bp.post("/videos/<video:video_id>")
@editor_required
def video(video_id):
    db = ctx().db()
    video = db.get(Video, video_id)
    if video is None or video.kind != "episode":
        abort(404)
    action = request.form.get("action")
    back = url_for("manage.video_edit", video_id=video_id) + "#skips"
    fingerprint = video.file.fingerprint
    length = video.duration_s or 0
    if action == "again":
        if video.series_id is None:
            abort(400)
        series_id, season_no = video.series_id, video.season_no
        db.rollback()
        with ctx().write() as writing:
            signals.find_again(writing, series_id, season_no, ctx().user_id)
        flash(f"Season {season_no} goes first in the queue.")
        return redirect(back)
    if action == "no_intro" or action == "no_credits":
        db.rollback()
        with ctx().write() as writing:
            if action == "no_intro":
                skip_marks.set_by_hand(writing, fingerprint, ctx().user_id, intro=None)
            else:
                skip_marks.set_by_hand(writing, fingerprint, ctx().user_id, credits=None)
        flash("Saved: no intro." if action == "no_intro" else "Saved: no credits.")
        return redirect(back)
    if action != "save":
        abort(400)
    try:
        start = parse_clock(request.form.get("intro_start"))
        end = parse_clock(request.form.get("intro_end"))
        credits = parse_clock(request.form.get("credits_start"))
    except ValueError:
        flash("Times are minutes and seconds, like 1:35.")
        return redirect(back)
    if (start is None) != (end is None) or (start is not None and not 0 <= start < end <= length):
        flash("The intro needs a start before its end, inside the video.")
        return redirect(back)
    if credits is not None and not 0 < credits < length:
        flash("The credits need to start inside the video.")
        return redirect(back)
    before = skip_marks.for_fingerprint(db, fingerprint)
    intro = (start, end) if start is not None else None
    # Only what was changed becomes set by hand: a field left as it was (or left blank, as it was) keeps its source.
    was_intro = (before.intro_start_s, before.intro_end_s) if before is not None else (None, None)
    changed_intro = was_intro != (intro or (None, None))
    changed_credits = (before.credits_start_s if before is not None else None) != credits
    if not changed_intro and not changed_credits:
        flash("Nothing changed.")
        return redirect(back)
    db.rollback()
    with ctx().write() as writing:
        skip_marks.set_by_hand(
            writing, fingerprint, ctx().user_id,
            intro=intro if changed_intro else False, credits=credits if changed_credits else False,
        )  # fmt: skip
    flash("Saved. These times are kept when the season is checked again.")
    return redirect(back)


# A series' edit page: its switch, and the season shown


def video_section(db, video):
    """The `video_edit` slot: an episode's marks (one primary-key read by its file's fingerprint), or nothing."""
    if video.kind != "episode" or video.file is None:
        return None
    return {"skips": skip_marks.for_fingerprint(db, video.file.fingerprint)}


def _is_on(db, series_id):
    switch = db.get(SkipSeries, series_id)
    return switch is None or not switch.off


def series_section(db, series, season, episodes, **_page):
    """The `series_edit` slot, for the season on screen: the switch, each episode with its marks, and the season's
    place in the queue. Reads: the switch, the episodes' files and marks by primary key `IN (...)`, and the
    season's queue row by primary key."""
    file_ids = [v.file_id for v in episodes]
    fingerprints = dict(db.execute(select(MediaFile.id, MediaFile.fingerprint).where(MediaFile.id.in_(file_ids))).all()) if file_ids else {}
    found = skip_marks.for_fingerprints(db, fingerprints.values())
    job = queue.rows_for(db, [(series.id, season)]).get((series.id, season))
    rows = [(v, found.get(fingerprints.get(v.file_id))) for v in episodes if v.kind == "episode"]
    return {"skips": {
        "on": _is_on(db, series.id),
        "rows": rows,
        "job": job,
        "job_text": (outcome_text(ctx, job) or (job.outcome, False))[0] if job is not None and job.state == "finished" else None,
        "intro": sum(1 for _v, m in rows if m is not None and m.intro_start_s is not None),
        "credits": sum(1 for _v, m in rows if m is not None and m.credits_start_s is not None),
    }}  # fmt: skip


@bp.post("/series/<series:series_id>")
@editor_required
def series_switch(series_id):
    """The series' switch: look in it or not. Turning it on queues what it hasn't checked."""
    ctx().db().rollback()
    on = request.form.get("skips") == "1"
    with ctx().write() as db:
        if db.get(Series, series_id) is None:
            abort(404)
        switch = db.get(SkipSeries, series_id)
        if on:
            if switch is not None:
                db.delete(switch)
            first = db.scalars(
                select(Video).where(Video.series_id == series_id, Video.visible.is_(True)).order_by(
                    Video.season_no, Video.episode_no, Video.id
                )
            ).first()
            if first is not None:
                signals.on_new_videos(db, [first.id])
        elif switch is None:
            db.add(SkipSeries(series_id=series_id, off=True))
        else:
            switch.off = True
    flash("Intros and credits are looked for in this series." if on else "Intros and credits aren’t looked for in this series.")
    return redirect(safe_next(request.form.get("next")) or url_for("manage.series_edit", series_id=series_id))


# Settings (admins)


@bp.get("/settings")
@superuser_required
def settings():
    config = skips_config.load(ctx().db())
    return render_template(
        "skips/settings.html",
        config=config,
        window=window_text(config),
        available=worker.available(),
        nightly=bool(current_app.config.get("NIGHTLY")),
    )


# The watch page, and the profile's "Skip intros"


def skip_intros(db, profile_id):
    return bool(ctx().prefs.get(db, profile_id, INTROS, False))


def set_skip_intros(profile_id, on):
    with ctx().write() as db:
        ctx().prefs.set(db, profile_id, INTROS, bool(on))


def watch_data(db, video):
    """What the watch page's data gets: whether this profile skips intros by itself. The player saves it as it
    saves every preference (`POST /preferences`, the key `skips.intros`)."""
    profile_id = ctx().profile_id
    return {"skip_intros": skip_intros(db, profile_id) if profile_id is not None else False}


def api_blueprint():
    """`PUT /api/v1/me/skip-intros`, under the API (its token sign-in and JSON errors)."""
    from sanjuro.plugin_api.web import api_error as error, api_viewer_required as viewer_required

    api = Blueprint("skips", __name__)

    @api.put("/me/skip-intros")
    @viewer_required
    def skip_intros_api():
        """`{"on": true | false}` → `{"skip_intros"}`: skip an episode's intro by itself, on every device, for the
        profile watching. Shorthand for `PATCH /me/preferences` with `skips.intros`."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
            return error(400, "bad_request", "on is true or false.")
        set_skip_intros(ctx().profile_id, body["on"])
        return jsonify(skip_intros=body["on"])

    return api
