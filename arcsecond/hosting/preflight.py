"""What `arcsecond update` checks with the new images before it restarts anything.

The release that reset the migration history starts by comparing the database
with what release 7.4 built, and refuses to start on anything else: nothing is
changed, but the backend stays down until someone looks. Running that same
comparison here, from the image just downloaded and before `docker compose up`,
turns that into an update that stops with the running installation untouched,
and a report to send.

Images from before that release do not have the command: there is nothing to
check, and the update goes on as it always has. An installation still behind
release 7.4 is no one's problem to look at: it is told to go through 7.4.1
first, step by step.

Stopped, the update has already downloaded the new images, and the next
`docker compose up` (`arcsecond start`, a later restart) would run them. So it
also pins the release before the reset in .env, unless the operator already
chose their own images there.
"""

from __future__ import annotations

import time
from datetime import datetime

import click

from arcsecond.errors import ArcsecondError

from . import stack
from .utils import _read_env_value, _set_env_value

API_SERVICE = "backend"
DB_SERVICE = "db"
CHECK_COMMAND = ("python3", "manage.py", "rebaseline_migrations", "--check")
CHECK_TIMEOUT = (
    600.0  # seconds; reading the catalog is quick, a cold image start is not
)
DB_READY_TIMEOUT = 60.0
DB_POLL_INTERVAL = 2.0

UNKNOWN_COMMAND = "Unknown command: 'rebaseline_migrations'"
# How the check says the installation is simply behind: no one needs to look at
# anything, it goes through the previous release first.
BEHIND = "has not reached release 7.4"

# The last release before the reset, which every database the check refuses can run.
PREVIOUS_RELEASE = "7.4.1"
PINS = {
    "ARCSECOND_API_IMAGE": f"ghcr.io/arcsecond-io/arcsecond-api:{PREVIOUS_RELEASE}",
    "ARCSECOND_WEB_IMAGE": f"ghcr.io/arcsecond-io/arcsecond-web:{PREVIOUS_RELEASE}",
}

STOPPED = """The update stopped before restarting anything. Arcsecond keeps running as it
was, on the same database, and nothing in it was changed.

The new release found that this database is not exactly what it expects, and
would not have started on it. Everything it found is in:

    {report}

Please send that file to Arcsecond.

{pinned}"""

PINNED = """So that Arcsecond keeps starting on release {release} meanwhile, these lines
were added to {env}:

{lines}

Remove them, then run `arcsecond update` again, once Arcsecond tells you to."""

KEPT = """{env} already chooses the images Arcsecond runs ({keys}); they were left
as they are. Make sure they are not the new release before the next
`arcsecond start`."""

BEHIND_STOPPED = """The update stopped before restarting anything. Arcsecond keeps running as it
was, and nothing in its database was changed.

This installation must go through release {release} before this one.

{steps}

(What the new release found is in {report}; there is no need to send it.)"""

BEHIND_PINNED = """These lines were added to {env} for that:

{lines}

1. Run `arcsecond update` now: it moves Arcsecond to release {release}.
2. Once it says Arcsecond is up, remove these two lines from {env}.
3. Run `arcsecond update` again."""

BEHIND_KEPT = """{env} already chooses the images Arcsecond runs ({keys}), so it was
left as it is.

1. Note what they say, and set them to:

{lines}

2. Run `arcsecond update`: it moves Arcsecond to release {release}.
3. Once it says Arcsecond is up, put your own images back in {env}.
4. Run `arcsecond update` again."""


def _report_path(install):
    return install.path / f"update-check-{datetime.now():%Y%m%d-%H%M%S}.txt"


def _pin_previous_release(install, behind=False) -> str:
    """Pin the release before the reset in .env, unless an image is already chosen
    there; say what to do next, which is up to the operator when `behind`."""
    lines = "\n".join(f"    {key}={image}" for key, image in PINS.items())
    fields = dict(release=PREVIOUS_RELEASE, env=install.env_path, lines=lines)
    chosen = sorted(key for key in PINS if _read_env_value(key, install.env_path))
    if chosen:
        kept = BEHIND_KEPT if behind else KEPT
        return kept.format(keys=", ".join(chosen), **fields)
    for key, image in PINS.items():
        _set_env_value(install.env_path, key, image)
    return (BEHIND_PINNED if behind else PINNED).format(**fields)


def _wait_for_database(install) -> None:
    deadline = time.monotonic() + DB_READY_TIMEOUT
    while True:
        ready = stack.compose(
            install, "exec", "-T", DB_SERVICE, "pg_isready", "-q", timeout=30
        )
        if ready.returncode == 0:
            return
        if time.monotonic() >= deadline:
            raise ArcsecondError(
                "The database did not answer, so the new release could not be checked "
                "against it. Nothing was restarted. See `arcsecond logs db`.\n\n"
                + _pin_previous_release(install)
            )
        time.sleep(DB_POLL_INTERVAL)


def _database_running(install) -> bool:
    listed = stack.compose(
        install, "ps", "-q", "--status", "running", DB_SERVICE, timeout=30
    )
    return listed.returncode == 0 and bool(listed.stdout.strip())


def check_migration_history(install) -> None:
    """Run the new image's `rebaseline_migrations --check`; stop the update if it refuses."""
    click.echo("\nChecking the database against the new release:")
    # The database alone, in case the installation was stopped: nothing else
    # moves, and a stopped update leaves it stopped again.
    was_running = _database_running(install)
    started = stack.compose(install, "up", "-d", DB_SERVICE, timeout=120)
    if started.returncode != 0:
        stack.raise_compose_failure("start the database", started)
    try:
        _run_check(install)
    except ArcsecondError:
        if not was_running:
            stack.compose(install, "stop", DB_SERVICE, timeout=120)
        raise


def _run_check(install) -> None:
    _wait_for_database(install)
    result = stack.compose(
        install,
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        CHECK_COMMAND[0],
        API_SERVICE,
        *CHECK_COMMAND[1:],
        timeout=CHECK_TIMEOUT,
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    if result.returncode == 0:
        # The verdict is the command's own last line; compose narrates on stderr.
        said = (result.stdout or "").strip().splitlines()
        last = said[-1] if said else "nothing to do."
        click.echo(f"  {last}")
        return
    if UNKNOWN_COMMAND in output:
        click.echo("  Nothing to check with this release.")
        return

    report = _report_path(install)
    report.write_text(
        f"arcsecond update, {datetime.now():%Y-%m-%d %H:%M:%S}\n"
        f"$ docker compose run {API_SERVICE} {' '.join(CHECK_COMMAND)}\n"
        f"exit {result.returncode}\n\n{output}\n"
    )
    if BEHIND in output:
        steps = _pin_previous_release(install, behind=True)
        raise ArcsecondError(
            BEHIND_STOPPED.format(release=PREVIOUS_RELEASE, steps=steps, report=report)
        )
    raise ArcsecondError(
        STOPPED.format(report=report, pinned=_pin_previous_release(install))
    )


__all__ = ["check_migration_history"]
