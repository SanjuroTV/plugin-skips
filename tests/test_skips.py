"""Intros and credits: comparing fingerprints and voting, the marks (set by hand wins), the queue of seasons and
what moves it, the backfill, the worker's writes, watching (Skip intro, credits count as watched), the API, the
Library pages, its part of a backup, and that every read is keyed. `tests` is Sanjuro's own (README.md): what's here is only
this plugin's."""

import json
import random
import shutil
import zipfile

import pytest
from sqlalchemy import select, text

from sanjuro.db import get_db, write_transaction
from sanjuro.models import MediaFile, Series, Video, WatchProgress
from sanjuro.plugin_host import lifecycle, state
from sanjuro.queues import Done, registry, store, walks

from sanjuro_skips import QUEUE, config as sc, detect, marks, queue, signals
from sanjuro_skips.models import SkipMarks, SkipSeries
from tests.conftest import PASSWORD, grant_to_role, profile_id
from tests.library_helpers import add_video
from tests.queue_helpers import job_of, run_once
from tests.test_backup import FILES, chips, make_backup, restore, source, target  # noqa: F401  (the fixtures)
from tests.test_library_web import library, ref  # noqa: F401  (the fixture)

KEY = "skips.seasons"


def jobs(db):
    return store.page(db, KEY)


def job(db, series_id, number=1):
    return job_of(db, KEY, series_id, "season", number)


@pytest.fixture
def ctx(app):
    with app.app_context():
        lifecycle.install("skips")
        yield app


@pytest.fixture
def installed(library):  # noqa: F811
    with library.app_context():
        lifecycle.install("skips")


def turn_on(db):
    """On is the plugin's state: installing it (the fixtures) turns it on."""


def season(db, n=4, series="Kitchen Table", number=1):
    return [
        add_video(db, f"s/{series}{number}x{i}.mp4", f"Episode {i}", kind="episode", series=series, season=number, episode=i)
        for i in range(1, n + 1)
    ]


# Fingerprints and votes


def noise(rng, n):
    return [rng.getrandbits(32) for _ in range(n)]


def flip(rng, items):
    """The same sound heard again: a few low bits differ."""
    return [v ^ (1 << rng.randrange(8)) if rng.random() < 0.3 else v for v in items]


def test_compare_finds_the_shared_stretch_wherever_it_is():
    rng = random.Random(1)
    theme = noise(rng, 250)  # about 31 seconds
    a = noise(rng, 400) + theme + noise(rng, 300)
    b = noise(rng, 100) + flip(rng, theme) + noise(rng, 500)
    found = detect.compare(a, b)
    assert found is not None
    (a0, a1), (b0, b1) = found
    # Within a second at each end.
    assert abs(a0 - 400) <= 8 and abs(a1 - 650) <= 8
    assert abs(b0 - 100) <= 8 and abs(b1 - 350) <= 8


def test_compare_finds_nothing_in_unrelated_sound():
    rng = random.Random(2)
    assert detect.compare(noise(rng, 800), noise(rng, 800)) is None


def test_the_vote_needs_two_that_agree():
    assert detect.vote([(10.0, 40.0)]) is None
    assert detect.vote([(10.0, 40.0), (100.0, 130.0)]) is None
    start, end, votes = detect.vote([(10.0, 40.0), (11.0, 41.0), (300.0, 320.0)])
    assert (start, end, votes) == (10.5, 40.5, 2)


def test_prints_survive_a_round_trip():
    prints = detect.Prints(1320.0, [1, 2, 3], [4, 5], 900.0)
    back = detect.Prints.load(prints.dump())
    assert (back.duration, back.intro, back.credits, back.credits_from) == (1320.0, [1, 2, 3], [4, 5], 900.0)
    assert detect.Prints.load(b"junk") is None


def test_a_season_votes_on_each_episode(monkeypatch):
    rng = random.Random(3)
    theme, end_theme = noise(rng, 250), noise(rng, 270)
    episodes = []
    for i, lead in enumerate((0, 120, 0, 40)):
        intro = noise(rng, lead) + flip(rng, theme) + noise(rng, 4000 - lead)
        credits = noise(rng, 3000) + flip(rng, end_theme) + noise(rng, 10)
        prints = detect.Prints(1320.0, intro, credits, 1320.0 - len(credits) * detect.ITEM_S)
        episodes.append(detect.Episode(f"e{i}", f"/nowhere/{i}.mp4", 1320.0, prints))
    episodes.append(detect.Episode("missing", "/nowhere/x.mp4", 1320.0, None))
    monkeypatch.setattr(detect, "dark_tail", lambda *a: None)
    found = detect.check_season(episodes, refine=False)
    assert "missing" not in found
    second = found["e1"]
    assert second.intro_votes == 3
    assert abs(second.intro_start - 120 * detect.ITEM_S) < 0.5
    assert abs((second.intro_end - second.intro_start) - 250 * detect.ITEM_S) < 1.1
    assert second.credits_source == "audio"
    assert abs(second.credits_start - (1320.0 - 280 * detect.ITEM_S)) < 0.5


def test_short_matching_endings_are_logos_not_credits(monkeypatch):
    rng = random.Random(4)
    logo = noise(rng, 120)  # 15 seconds: the production companies after the credits
    episodes = []
    for i in range(3):
        credits = noise(rng, 3000) + flip(rng, logo)
        prints = detect.Prints(2900.0, noise(rng, 4000), credits, 2900.0 - len(credits) * detect.ITEM_S)
        episodes.append(detect.Episode(f"e{i}", f"/nowhere/{i}.mp4", 2900.0, prints))
    monkeypatch.setattr(detect, "dark_tail", lambda path, duration, setting: (2850.0, 2899.0) if setting == "strict" else None)
    found = detect.check_season(episodes, refine=False)
    assert all(m.credits_source == "dark" and m.credits_start == 2850.0 for m in found.values())


@pytest.mark.skipif(not (shutil.which("ffmpeg") and detect.available()), reason="needs ffmpeg with Chromaprint")
def test_fingerprints_from_real_files(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    import subprocess

    path = tmp_path / "tone.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=20", "-f", "lavfi",
                    "-i", "color=c=black:s=64x36:d=20", "-shortest", str(path)], check=True)  # fmt: skip
    prints = detect.episode_prints(path, 20.0)
    assert prints is not None and prints.intro and prints.credits


# Marks


def test_found_marks_never_replace_hand_ones(ctx):
    with write_transaction() as w:
        marks.set_by_hand(w, "fp", None, credits=1250.0)
        found = detect.Marks(intro_start=0.0, intro_end=30.0, intro_votes=3, credits_start=1270.0, credits_source="audio")
        row = marks.store_found(w, "fp", found)
        assert (row.intro_start_s, row.intro_end_s, row.intro_source) == (0.0, 30.0, "audio")
        assert (row.credits_start_s, row.credits_source) == (1250.0, "hand")
        assert row.algorithm == detect.ALGORITHM
        marks.forget_found(w, ["fp"])
        assert (row.intro_start_s, row.credits_start_s, row.algorithm) == (None, 1250.0, 0)
        marks.store_found(w, "other", None)
        marks.forget_found(w, ["other"])
        assert w.get(SkipMarks, "other") is None


def test_marks_for_players(ctx):
    assert marks.as_data(None) == {"intro": None, "credits": None}
    row = SkipMarks(fingerprint="x", intro_start_s=95.6, intro_end_s=124.64, credits_start_s=None)
    assert marks.as_data(row) == {"intro": {"start": 95.6, "end": 124.64}, "credits": None}


# The queue


def test_a_season_that_fails_is_tried_again():
    assert (QUEUE.attempts, QUEUE.backoff_s, QUEUE.retry_failed_days) == (3, (3600, 86400), 14)


def test_the_queue_orders_by_why_and_counts_episodes(ctx):
    with write_transaction() as w:
        season(w, 3, "A")
        season(w, 2, "B")
        a, b = (w.scalar(select(Series.id).where(Series.title == t)) for t in ("A", "B"))
        queue.enqueue(w, [(a, 1, "library")])
        queue.enqueue(w, [(b, 1, "watching")])
        assert [(r.subject, r.part, r.reason) for r in jobs(w)] == [(b, 1, "watching"), (a, 1, "library")]
        s = store.status(w, KEY)
        assert (s.queued, s.queued_weight) == (2, 5)
        # A signal moves a season up, never down.
        queue.enqueue(w, [(a, 1, "my_list")])
        queue.enqueue(w, [(b, 1, "library")])
        assert job(w, b).reason == "watching"
        assert store.to_front(w, KEY, job(w, a).id)
        assert [r.subject for r in jobs(w)] == [a, b]
        store.finish(w, KEY, job(w, a).id, "done", result={"episodes": 3, "found_intro": 3, "found_credits": 2})
        assert store.status(w, KEY).queued == 1
        # A finished season is queued again when asked.
        queue.enqueue(w, [(a, 1, "new")])
        assert job(w, a).state == "queued" and store.status(w, KEY).queued == 2


def test_a_series_turned_off_isnt_queued(ctx):
    with write_transaction() as w:
        season(w, 2, "Quiz Night")
        show = w.scalar(select(Series).where(Series.title == "Quiz Night"))
        w.add(SkipSeries(series_id=show.id, off=True))
        assert queue.enqueue(w, [(show.id, 1, "library")]) == 0


def test_watching_queues_a_season_once(ctx):
    with write_transaction() as w:
        episodes = season(w, 3)
        series_id = episodes[0].series_id
        signals.on_progress(w, episodes[0], first=False)
        assert jobs(w) == []  # only the first save
        signals.on_progress(w, episodes[0], first=True)
        row = job(w, series_id)
        assert (row.reason, row.weight) == ("watching", 3)
        # Checked: watching again doesn't queue it.
        store.finish(w, KEY, row.id, "done")
        for v in episodes:
            marks.store_found(w, v.file.fingerprint, None)
        signals.on_progress(w, episodes[1], first=True)
        assert job(w, series_id).state == "finished"
        # A new episode the season hasn't seen does.
        new = add_video(w, "s/new.mp4", "Episode 4", kind="episode", series="Kitchen Table", season=1, episode=4)
        signals.on_new_videos(w, [new.id])
        assert job(w, series_id).state == "queued"


def test_the_backfill_queues_each_season_with_something_to_check(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w)
        season(w, 2, "A", 1)
        season(w, 2, "A", 2)
        done = season(w, 2, "B", 1)
        for v in done:
            marks.store_found(w, v.file.fingerprint, None)
        add_video(w, "movie.mp4", "A Movie")
    bound = registry.get(KEY)
    walks.turn(bound, None)
    with write_transaction() as w:
        rows = sorted((w.get(Series, r.subject).title, r.part) for r in jobs(w))
        assert rows == [("A", 1), ("A", 2)]
        assert not walks.state(w, KEY, bound.spec.walks[0])[0]
    walks.turn(bound, None)  # done: nothing again
    # A new detection walks again, and checks finished seasons again.
    with write_transaction() as w:
        for r in jobs(w):
            store.finish(w, KEY, r.id, "done")
    monkeypatch.setattr(detect, "ALGORITHM", detect.ALGORITHM + 1)
    walks.turn(bound, None)
    with write_transaction() as w:
        assert len(jobs(w)) == 3


# The worker


def test_the_worker_writes_marks_and_keeps_prints(ctx, monkeypatch, tmp_path):
    ctx.config["CONTENT_DIR"] = str(tmp_path)
    with write_transaction() as w:
        turn_on(w)
        episodes = season(w, 3)
        for v in episodes:
            (tmp_path / v.file.path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / v.file.path).write_bytes(b"x")
        marks.set_by_hand(w, episodes[2].file.fingerprint, None, intro=None)
        series_id = episodes[0].series_id
        queue.enqueue(w, [(series_id, 1, "new")])
    made = []

    def prints(path, duration):
        made.append(path)
        return detect.Prints(duration, [1, 2], [3], duration - 1)

    def check(episodes, **_kw):
        return {e.key: detect.Marks(10.0, 40.0, 2, 580.0, "audio") for e in episodes if e.prints}

    monkeypatch.setattr(detect, "episode_prints", prints)
    monkeypatch.setattr(detect, "check_season", check)
    assert run_once(KEY)[1] == Done(result={"episodes": 3, "found_intro": 2, "found_credits": 3})
    with write_transaction() as w:
        found = {v.title: w.get(SkipMarks, v.file.fingerprint) for v in w.scalars(select(Video))}
        assert (found["Episode 1"].intro_end_s, found["Episode 1"].credits_start_s) == (40.0, 580.0)
        assert found["Episode 3"].intro_start_s is None and found["Episode 3"].intro_source == "hand"
        assert job(w, series_id).state == "finished"
    assert len(made) == 3
    # The prints are kept: checking again reads none of the files' sound.
    with write_transaction() as w:
        queue.enqueue(w, [(series_id, 1, "moved")])
    run_once(KEY)
    assert len(made) == 3


# Watching


def wire(app):
    with app.app_context():
        db = get_db()
        first = db.scalar(select(Video).join(MediaFile, MediaFile.id == Video.file_id).where(MediaFile.path == "Wire/Season 1/S01E01.mp4"))
        return ref(app, "video", first.id), first.file.fingerprint, first.duration_s


def test_skip_intro_on_the_watch_page_and_in_the_api(library, installed):  # noqa: F811
    video, fingerprint, length = wire(library)
    page = library.bob.get(f"/watch/{video}").data.decode()
    assert 'data-skips="' not in page and 'data-vp="skip-intro"' not in page
    with library.app_context(), write_transaction() as w:
        marks.set_by_hand(w, fingerprint, None, intro=(1.0, 3.0), credits=(length or 10) - 1)
    page = library.bob.get(f"/watch/{video}").data.decode()
    assert "data-skips=" in page and 'data-vp="skip-intro"' in page and "vp-stretch" in page
    assert 'data-vp="skip-intros"' in page  # an episode: the switch in the menu
    token = library.test_client().post("/api/v1/session", json={"identifier": "bob@example.com", "password": PASSWORD}).json["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    api = library.test_client().get(f"/api/v1/videos/{video}", headers=bearer).get_json()
    assert api["segments"][0] == {"kind": "intro", "start": 1.0, "end": 3.0} and api["skip_intros"] is False
    turned = library.test_client().put("/api/v1/me/skip-intros", json={"on": True}, headers=bearer)
    assert turned.get_json() == {"skip_intros": True}
    assert library.test_client().get(f"/api/v1/videos/{video}", headers=bearer).get_json()["skip_intros"] is True
    # The player's switch saves through the core's one route for preferences.
    response = library.bob.post("/preferences", data={"key": "skips.intros", "value": "0"}, headers={"X-Fragment": "1"})
    assert response.get_json() == {"values": {"skips.intros": False}, "errors": {}}
    assert library.test_client().get(f"/api/v1/videos/{video}", headers=bearer).get_json()["skip_intros"] is False
    listed = library.test_client().get("/api/v1/me/preferences", headers=bearer).get_json()["preferences"]
    assert {"key": "skips.intros", "plugin": "skips", "page": False}.items() <= next(p for p in listed if p["key"] == "skips.intros").items()
    # Turned off, the plugin's player parts, segments and routes are gone.
    with library.app_context():
        lifecycle.disable("skips")
    page = library.bob.get(f"/watch/{video}").data.decode()
    assert "data-skips=" not in page and 'data-vp="skip-intros"' not in page
    api = library.test_client().get(f"/api/v1/videos/{video}", headers=bearer).get_json()
    assert api["segments"] == [] and "skip_intros" not in api
    assert library.test_client().put("/api/v1/me/skip-intros", json={"on": True}, headers=bearer).status_code == 404
    gone = library.bob.post("/preferences", data={"key": "skips.intros", "value": "1"}, headers={"X-Fragment": "1"})
    assert gone.status_code == 400  # a disabled plugin's preference can't be changed


def test_an_episode_counts_as_watched_from_its_credits(library, installed):  # noqa: F811
    video, fingerprint, length = wire(library)
    with library.app_context(), write_transaction() as w:
        w.get(Video, int(video)).duration_s = 1000.0
        marks.set_by_hand(w, fingerprint, None, credits=900.0)
    library.bob.post(f"/watch/{video}/progress", data={"position": "850"})
    library.bob.post(f"/watch/{video}/progress", data={"position": "905"})
    with library.app_context():
        row = get_db().get(WatchProgress, (profile_id(library, "bob"), int(video)))
        assert row.completed


# Library


def test_library_pages(library, installed):  # noqa: F811
    video, fingerprint, _length = wire(library)
    assert library.alice.get("/plugins/skips/queue").status_code == 200
    assert library.alice.get("/plugins/skips/queue/seasons/live").status_code == 200
    assert library.alice.get("/plugins/skips/settings").status_code == 200
    assert library.carol.get("/plugins/skips/queue").status_code == 403
    settings = library.alice.get("/plugins/skips/settings").data.decode()
    assert "uninstall-skips" not in settings  # uninstalled from Plugins › Manage
    with library.app_context():
        assert sc.load(get_db()).enabled
        series_id = get_db().scalar(select(Series.id).where(Series.title == "Wire"))
    page = library.alice.get(f"/library/videos/{video}").data.decode()
    assert 'id="skips"' in page and "Not checked yet" in page
    library.alice.post(f"/plugins/skips/videos/{video}", data={"action": "save", "intro_start": "0:05", "intro_end": "0:35", "credits_start": ""})
    with library.app_context():
        row = get_db().get(SkipMarks, fingerprint)
        assert (row.intro_start_s, row.intro_end_s, row.intro_source) == (5.0, 35.0, "hand")
        assert row.credits_source is None
    library.alice.post(f"/plugins/skips/videos/{video}", data={"action": "save", "intro_start": "0:50", "intro_end": "0:10"})
    with library.app_context():
        assert get_db().get(SkipMarks, fingerprint).intro_start_s == 5.0  # refused: ends before it starts
    series = ref(library, "series", series_id)
    page = library.alice.get(f"/series/{series}/edit").data.decode()
    assert 'id="se-skips"' in page and "0:05 – 0:35" in page and "Set by hand" in page
    library.alice.post(f"/plugins/skips/{series}/1/again", data={})
    with library.app_context():
        assert job(get_db(), series_id).reason == "moved"
        assert get_db().get(SkipMarks, fingerprint).intro_source == "hand"
    assert "Wire · Season 1" in library.alice.get("/plugins/skips/queue").data.decode()
    library.alice.post(f"/plugins/skips/series/{series}", data={"skips": "0"})
    with library.app_context():
        assert get_db().get(SkipSeries, series_id).off


def test_scanners_see_the_queue_but_editors_set_marks(library, installed):  # noqa: F811
    grant_to_role(library, "user", "library.scan")
    video, _fingerprint, _length = wire(library)
    assert library.bob.get("/plugins/skips/queue").status_code == 200
    assert library.bob.post(f"/plugins/skips/videos/{video}", data={"action": "no_intro"}).status_code == 403


# Backups


def test_intros_and_credits_travel(source, target, tmp_path):  # noqa: F811
    with source.app_context():
        lifecycle.install("skips")
        with write_transaction() as db:
            wire = db.scalar(select(Series).where(Series.title == "The Wire"))
            db.add(SkipSeries(series_id=wire.id, off=True))
            found = detect.Marks(intro_start=0.0, intro_end=30.0, intro_votes=3, credits_start=500.0, credits_source="audio")
            marks.store_found(db, FILES[1], found)
            marks.set_by_hand(db, FILES[2], None, intro=(5.0, 40.0))
    with target.app_context():
        lifecycle.install("skips")
        with write_transaction() as db:
            marks.store_found(db, FILES[3], detect.Marks(intro_start=2.0, intro_end=22.0, intro_votes=2))
    path = make_backup(source, tmp_path)
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["plugins"]["skips"]["state"] == "enabled"
    assert manifest["plugins"]["skips"]["section"]["counts"] == {"marks": 2, "series_off": 1}
    done = restore(target, path)
    assert chips(done["plugin:skips"])["marks"] == 2
    with target.app_context():
        db = get_db()
        state.refresh(db)
        assert state.enabled("skips")
        wire = db.scalar(select(Series.id).where(Series.title == "The Wire"))
        assert db.get(SkipSeries, wire).off
        hand = db.get(SkipMarks, FILES[2])
        assert (hand.intro_start_s, hand.intro_end_s, hand.intro_source) == (5.0, 40.0, "hand")
        assert db.get(SkipMarks, FILES[1]).intro_start_s == 0.0
        assert db.get(SkipMarks, FILES[3]) is None  # replaced: the backup has none for it


# Reads


def test_reads_are_keyed(ctx):
    db = get_db()
    statements = {
        "season": (
            "SELECT id FROM videos WHERE series_id = 1 AND visible = 1 AND season_no = 1"
            " ORDER BY season_no, episode_no, id",
            {},
        ),
        "season size": (
            "SELECT count(*) FROM videos WHERE series_id = 1 AND visible = 1 AND season_no = 1",
            {},
        ),
        "marks": ("SELECT * FROM skip_marks WHERE fingerprint = 'x'", {}),
        "files": ("SELECT id, fingerprint FROM media_files WHERE id IN (1, 2)", {}),
        "segments": ("SELECT * FROM skip_marks WHERE fingerprint IN ('x', 'y')", {}),
        "switch": ("SELECT * FROM skip_series WHERE series_id = 1", {}),
    }
    for name, (sql, params) in statements.items():
        steps = [row[3] for row in db.execute(text("EXPLAIN QUERY PLAN " + sql), params)]
        assert not any(s.startswith("SCAN") or "TEMP B-TREE" in s for s in steps), (name, steps)


def test_rows_go_with_their_series(ctx):
    with write_transaction() as w:
        episodes = season(w, 2, "Gone")
        series_id = episodes[0].series_id
        queue.enqueue(w, [(series_id, 1, "new")])
    with write_transaction() as w:
        for v in w.scalars(select(Video).where(Video.series_id == series_id)):
            w.delete(v)
        w.flush()
        w.delete(w.get(Series, series_id))
    with write_transaction() as w:
        assert jobs(w) == [] and store.status(w, KEY).queued == 0
        assert w.scalar(select(MediaFile.id)) is not None
