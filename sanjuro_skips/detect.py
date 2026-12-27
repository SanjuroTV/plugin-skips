"""Finding a season's intros and credits from its episodes: audio fingerprints compared between episodes, the
dark ending as a fallback for credits, and each edge moved to the nearest cut in the picture.

Everything here works on files and numbers; nothing reads the database. `check_season` is the whole job for one
season. See Sanjuro’s docs/plans/2026-12-07-23-24-06-skip-intro-and-credits.md for how it was tuned.
"""

import re
import shutil
import statistics
import struct
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from sanjuro.plugin_api import run_tool, still_working

# Raise when the detection changes enough that every season should be checked again (`skip_marks.algorithm`).
ALGORITHM = 1

# Chromaprint's item: 4096-sample frames with 2/3 overlap at 11,025 Hz.
ITEM_S = 4096 / 3 / 11025
INTRO_WINDOW_S = 600
CREDITS_WINDOW_S = 420
WINDOW_SHARE = 0.3  # a window is at most this share of the episode
MAX_BITS = 10  # two items match when they differ in at most this many of their 32 bits
MAX_GAP = int(3 / ITEM_S)  # a run survives up to 3 s that don't match
MIN_RUN_S = 12
# A run's ends are where at least EDGE_SHARE of EDGE_ITEMS items (about 2 s) match.
EDGE_ITEMS = 16
EDGE_SHARE = 0.5
SHIFTS = 8  # alignments tried per pair, best first
AGREE_S = 5.0  # two pairs agree when their starts are this close
MIN_VOTES = 2
# A pair is compared with at most this many of its season's other episodes, nearest first.
NEIGHBOURS = 6

INTRO_MIN_S, INTRO_MAX_S = 10, 180
CREDITS_MIN_S, CREDITS_MAX_S = 10, 300
CREDITS_TO_END_S = 40  # an audio match for the credits must run to within this of the end
# ... and be at least this long: shorter, it's the production logos after the credits, the same in every episode.
CREDITS_AUDIO_MIN_S = 25
DARK_TO_END_S = 20
DARK = {"strict": (0.90, 6), "loose": (0.75, 15)}  # share of the picture that's dark, gaps merged
# Moving an edge the sound found to where the pictures of two episodes stop (intro) or start (credits) agreeing:
# tiny grey pictures, compared from REFINE_BEFORE_S before the edge to REFINE_AFTER_S after.
PICTURE = (32, 18)
PICTURE_FPS = 5
PICTURE_DIFF = 14  # mean difference per pixel (0-255) under which two pictures agree
PICTURE_FLAT = 12  # a picture whose pixels vary less than this (standard deviation) agrees with nothing
REFINE_BEFORE_S, REFINE_AFTER_S = 3.0, 6.0
REFINE_RUN_S = 1.0  # credits: agreeing this long in a row
TIMEOUT_S = 120


@lru_cache(maxsize=1)
def available():
    """Whether this server's ffmpeg can make Chromaprint fingerprints."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return False
    result = run_tool([ffmpeg, "-hide_banner", "-muxers"], text=True)
    return result is not None and result.returncode == 0 and "chromaprint" in result.stdout


def _ffmpeg(args, *, text=False):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    command = [ffmpeg, "-nostdin", *args]
    if shutil.which("nice"):
        command = ["nice", "-n", "19", *command]
    return run_tool(command, timeout=TIMEOUT_S, text=text)


# Fingerprints


@dataclass
class Prints:
    """An episode's fingerprints: its opening window, and its closing one starting at `credits_from` seconds."""

    duration: float
    intro: list = field(default_factory=list)
    credits: list = field(default_factory=list)
    credits_from: float = 0.0

    MAGIC = b"SJFP"

    def dump(self):
        head = struct.pack("<4sBddII", self.MAGIC, ALGORITHM, self.duration, self.credits_from,
                           len(self.intro), len(self.credits))  # fmt: skip
        return head + struct.pack(f"<{len(self.intro)}I", *self.intro) + struct.pack(f"<{len(self.credits)}I", *self.credits)

    @classmethod
    def load(cls, data):
        """The prints in `data`, or None when it isn't a file of this version."""
        size = struct.calcsize("<4sBddII")
        if len(data) < size:
            return None
        magic, version, duration, credits_from, n_intro, n_credits = struct.unpack_from("<4sBddII", data)
        if magic != cls.MAGIC or version != ALGORITHM or len(data) != size + 4 * (n_intro + n_credits):
            return None
        intro = list(struct.unpack_from(f"<{n_intro}I", data, size))
        credits = list(struct.unpack_from(f"<{n_credits}I", data, size + 4 * n_intro))
        return cls(duration, intro, credits, credits_from)


def fingerprint(path, start, length):
    """Chromaprint items for `length` seconds of the first audio track from `start`, or None."""
    result = _ffmpeg(["-v", "error", "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", str(path),
                      "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1",
                      "-f", "chromaprint", "-fp_format", "raw", "-"])  # fmt: skip
    if result is None or result.returncode != 0 or not result.stdout or len(result.stdout) % 4:
        return None
    return list(struct.unpack(f"<{len(result.stdout) // 4}I", result.stdout))


def episode_prints(path, duration):
    """Both windows of one episode, or None when its audio couldn't be read."""
    intro_len = min(INTRO_WINDOW_S, duration * WINDOW_SHARE)
    credits_len = min(CREDITS_WINDOW_S, duration * WINDOW_SHARE)
    intro = fingerprint(path, 0, intro_len)
    credits = fingerprint(path, duration - credits_len, credits_len)
    if intro is None or credits is None:
        return None
    return Prints(duration, intro, credits, duration - credits_len)


# Comparing two episodes


def _longest_run(diffs):
    """The longest stretch of matching items, bridging gaps up to `MAX_GAP`: `(start, end)` or None. Its ends are
    trimmed to where matches are dense, so an odd chance match just before or after doesn't stretch it."""
    best = None
    start = last = None
    for i, d in enumerate(diffs):
        if d > MAX_BITS:
            continue
        if start is None or i - last > MAX_GAP:
            start = i
        last = i
        if best is None or last - start > best[1] - best[0]:
            best = (start, last + 1)
    if best is None:
        return None
    matched = [d <= MAX_BITS for d in diffs]
    start, end = best

    def dense(i, j):
        window = matched[i:j]
        return len(window) == EDGE_ITEMS and sum(window) >= EDGE_ITEMS * EDGE_SHARE

    while start < end - EDGE_ITEMS and not dense(start, start + EDGE_ITEMS):
        start += 1
    while end > start + EDGE_ITEMS and not dense(end - EDGE_ITEMS, end):
        end -= 1
    return start, end


def compare(a, b):
    """The longest stretch two fingerprints share, `((a_start, a_end), (b_start, b_end))` in items, or None.

    Candidate alignments come from items whose top 24 bits are equal (a few flipped low bits still vote); each of
    the best is scored by bit differences along the overlap."""
    if not a or not b:
        return None
    where = {}
    for j, v in enumerate(b):
        where.setdefault(v >> 8, []).append(j)
    shifts = Counter()
    for i, v in enumerate(a):
        for j in where.get(v >> 8, ()):
            shifts[i - j] += 1
    found = None
    min_items = MIN_RUN_S / ITEM_S
    for shift, _ in shifts.most_common(SHIFTS):
        i0, i1 = max(0, shift), min(len(a), len(b) + shift)
        if i1 - i0 < min_items:
            continue
        run = _longest_run([(a[i] ^ b[i - shift]).bit_count() for i in range(i0, i1)])
        if run and (found is None or run[1] - run[0] > found[0][1] - found[0][0]):
            found = ((i0 + run[0], i0 + run[1]), (i0 + run[0] - shift, i0 + run[1] - shift))
    if found and found[0][1] - found[0][0] >= min_items:
        return found
    return None


def vote(hits):
    """The largest group of `(start, end)` hits whose starts agree: `(start, end, votes)` by the median, or None
    with fewer than `MIN_VOTES`."""
    best = []
    for start, _ in hits:
        group = [h for h in hits if abs(h[0] - start) <= AGREE_S]
        if len(group) > len(best):
            best = group
    if len(best) < MIN_VOTES:
        return None
    return statistics.median(h[0] for h in best), statistics.median(h[1] for h in best), len(best)


# The picture


def dark_tail(path, duration, setting):
    """The dark stretch that runs to the end, from keyframes only: `(start, end)` or None."""
    pic_th, gap = DARK[setting]
    start = max(0.0, duration - CREDITS_WINDOW_S)
    result = _ffmpeg(["-hide_banner", "-skip_frame", "nokey", "-ss", f"{start:.2f}", "-i", str(path),
                      "-map", "0:v:0", "-an", "-sn", "-dn",
                      "-vf", f"scale=320:-2,blackdetect=d=0.5:pix_th=0.12:pic_th={pic_th}", "-f", "null", "-"],
                     text=True)  # fmt: skip
    if result is None or result.returncode != 0:
        return None
    merged = []
    for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", result.stderr or ""):
        a, b = start + float(a), start + float(b)
        if merged and a - merged[-1][1] < gap:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    if merged and duration - merged[-1][1] < DARK_TO_END_S:
        return merged[-1]
    return None


def frames(path, start, length):
    """Tiny grey pictures (`PICTURE` pixels) at `PICTURE_FPS` from `start` for `length` seconds, as bytes each."""
    w, h = PICTURE
    result = _ffmpeg(["-v", "error", "-ss", f"{max(0.0, start):.2f}", "-t", f"{length:.2f}", "-i", str(path),
                      "-map", "0:v:0", "-an", "-sn", "-dn",
                      "-vf", f"fps={PICTURE_FPS},scale={w}:{h},format=gray", "-f", "rawvideo", "-"])  # fmt: skip
    if result is None or result.returncode != 0 or not result.stdout:
        return []
    size = w * h
    return [result.stdout[i : i + size] for i in range(0, len(result.stdout) - size + 1, size)]


def _flat(picture):
    """A picture with almost nothing in it (black, a fade): it would look like any other flat one."""
    mean = sum(picture) / len(picture)
    return (sum((x - mean) ** 2 for x in picture) / len(picture)) ** 0.5 < PICTURE_FLAT


def _alike(a, b):
    if _flat(a) or _flat(b):
        return False
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a) <= PICTURE_DIFF


def agreement(a_path, a_from, b_path, b_from, length):
    """For each tiny picture from `a_from` in one episode, whether it looks like the one at `b_from` in another."""
    a, b = frames(a_path, a_from, length), frames(b_path, b_from, length)
    return [_alike(x, y) for x, y in zip(a, b)]


def picture_end(a_path, a_at, b_path, b_at):
    """Where the pictures of two episodes stop agreeing after an intro whose sound ends at `a_at` (`b_at` in the
    other), up to `REFINE_AFTER_S` later; `a_at` when they don't agree before it, or agree to the end."""
    alike = agreement(a_path, a_at - REFINE_BEFORE_S, b_path, b_at - REFINE_BEFORE_S, REFINE_BEFORE_S + REFINE_AFTER_S)
    step = 1 / PICTURE_FPS
    lead = int(REFINE_BEFORE_S * PICTURE_FPS)
    if len(alike) <= lead or not any(alike[:lead]):
        return a_at
    for i in range(lead, len(alike) - 1):
        if not alike[i] and not alike[i + 1]:
            return a_at + (i - lead) * step
    return a_at


def picture_start(a_path, a_at, b_path, b_at):
    """Where the pictures of two episodes start agreeing for good, around credits whose sound starts at `a_at`
    (`b_at` in the other): from `REFINE_BEFORE_S` before to `REFINE_AFTER_S` after. `a_at` when they never do."""
    alike = agreement(a_path, a_at - REFINE_BEFORE_S, b_path, b_at - REFINE_BEFORE_S, REFINE_BEFORE_S + REFINE_AFTER_S)
    step = 1 / PICTURE_FPS
    run = int(REFINE_RUN_S * PICTURE_FPS)
    for i in range(len(alike) - run + 1):
        if all(alike[i : i + run]):
            return max(a_at - REFINE_BEFORE_S + i * step, 0.0)
    return a_at


# A season


@dataclass
class Episode:
    key: object  # the caller's: a fingerprint or a video id
    path: Path
    duration: float
    prints: Prints | None = None


@dataclass
class Marks:
    intro_start: float | None = None
    intro_end: float | None = None
    intro_votes: int = 0
    credits_start: float | None = None
    credits_source: str | None = None  # "audio" or "dark"
    # Where the sound alone put the edges, before the pictures moved them.
    intro_end_heard: float | None = None
    credits_start_heard: float | None = None


def _intro_ok(start, end, duration):
    return INTRO_MIN_S <= end - start <= INTRO_MAX_S and start <= duration * WINDOW_SHARE


def _credits_ok(start, duration):
    return CREDITS_MIN_S <= duration - start <= CREDITS_MAX_S and duration - start <= CREDITS_WINDOW_S


def _neighbours(episodes, i):
    order = sorted(range(len(episodes)), key=lambda j: (abs(j - i), j))
    return [j for j in order if j != i][:NEIGHBOURS]


def _partner(hits, start):
    """Of the hits that voted for `start`, the longest: `(partner index, offset into the partner)`."""
    group = [h for h in hits if abs(h[0] - start) <= AGREE_S]
    best = max(group, key=lambda h: h[1] - h[0])
    return best[2], best[3] - best[0]


def check_season(episodes, *, refine=True, should_stop=lambda: False):
    """Marks for each episode with prints, by `key`. `episodes` are in episode order; ones without prints are
    left out. Refining reads a few seconds of picture around each edge the sound found, in this episode and the
    one that agreed with it best. None when `should_stop()` said to stop."""
    usable = [e for e in episodes if e.prints is not None]
    pairs = {}

    def pair(i, j):
        if (i, j) not in pairs:
            a, b = usable[i].prints, usable[j].prints
            pairs[(i, j)] = (compare(a.intro, b.intro), compare(a.credits, b.credits))
            hit_i, hit_c = pairs[(i, j)]
            pairs[(j, i)] = (hit_i and (hit_i[1], hit_i[0]), hit_c and (hit_c[1], hit_c[0]))
        return pairs[(i, j)]

    marks = {}
    partners = {}
    dark = {}
    for i, episode in enumerate(usable):
        if should_stop():
            return None
        p = episode.prints
        intro_hits, credit_hits = [], []
        # Each hit: (start, end, the other episode, where it starts there), in seconds into each episode.
        for j in _neighbours(usable, i):
            hit_i, hit_c = pair(i, j)
            if hit_i:
                intro_hits.append((hit_i[0][0] * ITEM_S, hit_i[0][1] * ITEM_S, j, hit_i[1][0] * ITEM_S))
            if hit_c:
                other = usable[j].prints.credits_from
                credit_hits.append((p.credits_from + hit_c[0][0] * ITEM_S, p.credits_from + hit_c[0][1] * ITEM_S, j,
                                    other + hit_c[1][0] * ITEM_S))  # fmt: skip
        m = Marks()
        intro = vote([h[:2] for h in intro_hits])
        if intro and _intro_ok(intro[0], intro[1], p.duration):
            m.intro_start, m.intro_end, m.intro_votes = intro[0], intro[1], intro[2]
            partners[(episode.key, "intro")] = _partner(intro_hits, intro[0])
        audio = vote([h[:2] for h in credit_hits])
        if (
            audio
            and audio[1] >= p.duration - CREDITS_TO_END_S
            and audio[1] - audio[0] >= CREDITS_AUDIO_MIN_S
            and _credits_ok(audio[0], p.duration)
        ):
            m.credits_start, m.credits_source = audio[0], "audio"
            partners[(episode.key, "credits")] = _partner(credit_hits, audio[0])
        else:
            dark[episode.key] = {name: dark_tail(episode.path, p.duration, name) for name in DARK}
        marks[episode.key] = m
        still_working(("compared", episode.key))

    # The dark ending: of the two settings, the length nearest the season's usual.
    lengths = [s[1] - s[0] for found in dark.values() if (s := found["strict"]) and s[1] - s[0] >= 20]
    usual = statistics.median(lengths) if lengths else None
    for key, found in dark.items():
        options = [v for v in (found["strict"], found["loose"]) if v]
        if not options:
            continue
        chosen = min(options, key=lambda v: abs((v[1] - v[0]) - usual)) if usual else options[0]
        duration = next(e.duration for e in usable if e.key == key)
        if _credits_ok(chosen[0], duration):
            marks[key].credits_start, marks[key].credits_source = chosen[0], "dark"

    if refine:
        for episode in usable:
            if should_stop():
                return None
            m = marks[episode.key]
            m.intro_end_heard, m.credits_start_heard = m.intro_end, m.credits_start
            if (found := partners.get((episode.key, "intro"))) is not None:
                other, offset = usable[found[0]], found[1]
                m.intro_end = picture_end(episode.path, m.intro_end, other.path, m.intro_end + offset)
            if (found := partners.get((episode.key, "credits"))) is not None:
                other, offset = usable[found[0]], found[1]
                m.credits_start = picture_start(episode.path, m.credits_start, other.path, m.credits_start + offset)
            still_working(("refined", episode.key))
    for m in marks.values():
        for name in ("intro_start", "intro_end", "credits_start"):
            if getattr(m, name) is not None:
                setattr(m, name, round(getattr(m, name), 2))
    return marks
