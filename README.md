# Intros & credits for Sanjuro

Finds where each episode's opening titles and end credits are. The player then offers **Skip intro**, or skips it by itself for
anyone who turns that on, and the next episode is offered when the credits start.

It compares the sound of a season's episodes: what they share near the start is the intro, and near the end the credits. When
episodes share no end theme, it looks for the dark ending instead. It works at night, or while nobody's watching, and only reads
your files. You can set or correct the times yourself on an episode's edit page, and turn it off for a series.

## Installing it

In Sanjuro, an admin installs it from **Library → Plugins → Browse**. It needs an ffmpeg with Chromaprint, which Sanjuro's
container has.

## What's here

| Path | What it is |
|---|---|
| `sanjuro_skips/__init__.py` | Its manifest (`PLUGIN`): everything it does and uses. |
| `sanjuro_skips/detect.py` | Finding them: fingerprints of the sound, compared between episodes, and the dark ending. |
| `sanjuro_skips/marks.py` | Where each file's intro and credits are: found, or set by hand. |
| `sanjuro_skips/queue.py`, `signals.py`, `walk.py` | Which seasons wait to be checked, and what moves one up. |
| `sanjuro_skips/worker.py` | Checking one season. |
| `sanjuro_skips/web.py` | Its settings, and its panels on the edit pages. |
| `sanjuro_skips/backup.py` | Its part of a backup. |
| `tests/` | Its tests, which run on Sanjuro's own test server. |

## Working on it

With a checkout of Sanjuro beside this one:

```
cd path/to/sanjuro
SANJURO_PLUGIN_PATH=path/to/plugin-skips bin/dev run
bin/dev test-plugin path/to/plugin-skips
```

## Releasing

1. Change `VERSION` in `sanjuro_skips/__init__.py`, and commit.
2. Tag the commit `v` and the version (`v1.0.1`), and push the tag.

The release's notes are the titles of the pull requests since the one before that changed the plugin itself. People read
them when they're offered the update, so write those titles for them.

The **Release** workflow makes `skips-<version>.zip` and publishes the release with it attached. Sanjuro's list of plugins
has it within about an hour.

## Licence

Apache License 2.0: see `LICENSE`.
