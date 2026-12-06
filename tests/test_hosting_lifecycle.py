"""`arcsecond start/stop/restart/status/logs/update`, with compose stubbed."""

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from arcsecond.api.config import API_NAME_ENV_VAR, ArcsecondConfig
from arcsecond.hosting import lifecycle, local, preflight, stack
from arcsecond.imagesources import autostart
from arcsecond.imagesources import commands as cameras


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A fake installation in cwd, a docker that answers, a compose that
    records what it was asked, and a backend that is healthy at once."""
    monkeypatch.delenv(API_NAME_ENV_VAR, raising=False)
    ArcsecondConfig.write_cli_setting("api", None)
    packaged_version = local._compose_version(local.packaged_compose_text())
    (tmp_path / "docker-compose.yml").write_text(
        f"# Version {packaged_version}\nservices: {{}}\n"
    )
    (tmp_path / ".env").write_text("HOSTED_FRONTEND_HOST=\n")
    monkeypatch.chdir(tmp_path)

    calls = []

    def compose_streaming(install, *args, echo=None):
        calls.append(tuple(args))
        if echo:
            echo("progress line")
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    captured = []

    def compose(install, *args, timeout=None):
        # The update's check of the new release: a database the release accepts.
        captured.append(tuple(args))
        out = (
            "At release 7.4, with the expected schema: 357 rows would be replaced by 50.\n"
            if "run" in args
            else ""
        )
        return subprocess.CompletedProcess(list(args), 0, stdout=out, stderr="")

    monkeypatch.setattr(stack, "ensure_docker", lambda: "2.29.1")
    monkeypatch.setattr(stack, "compose_streaming", compose_streaming)
    monkeypatch.setattr(stack, "compose", compose)
    monkeypatch.setattr(stack, "wait_for_backend", lambda **k: None)
    monkeypatch.setattr(stack, "services_status", lambda install: [])
    monkeypatch.setattr(cameras, "_running_proxy_port", lambda: None)
    monkeypatch.setattr(autostart, "is_enabled", lambda: False)
    return {"path": tmp_path, "calls": calls, "captured": captured}


def _run(command, *args, **kwargs):
    return CliRunner().invoke(command, list(args), **kwargs)


# --- start -------------------------------------------------------------------


def test_start_brings_the_stack_up_and_says_where_it_is(install):
    result = _run(lifecycle.start)
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("up", "-d", "--remove-orphans")]
    assert "Arcsecond.local is up." in result.output
    assert "http://localhost:5555" in result.output
    assert "only works on this machine" in result.output


def test_start_pull_and_recreate_map_onto_compose(install):
    result = _run(lifecycle.start, "--pull", "--recreate")
    assert result.exit_code == 0, result.output
    assert install["calls"] == [
        ("pull",),
        ("up", "-d", "--remove-orphans", "--force-recreate"),
    ]


def test_start_no_wait_does_not_poll_the_backend(install, monkeypatch):
    def never(**kwargs):
        raise AssertionError("waited")

    monkeypatch.setattr(stack, "wait_for_backend", never)
    result = _run(lifecycle.start, "--no-wait")
    assert result.exit_code == 0, result.output
    assert "is up" not in result.output


def test_start_explains_a_known_compose_failure(install, monkeypatch):
    def failing(install, *args, echo=None):
        return subprocess.CompletedProcess(
            list(args),
            1,
            stdout="",
            stderr="Error: ports are not available: 0.0.0.0:5555",
        )

    monkeypatch.setattr(stack, "compose_streaming", failing)
    result = _run(lifecycle.start)
    assert result.exit_code != 0
    assert "docker compose up" in result.output
    assert "5555" in result.output
    assert "netstat" in result.output


def test_start_points_at_the_local_api_once_it_is_registered(install):
    ArcsecondConfig(api_name=local.LOCAL_API_NAME).api_server = local.LOCAL_API_ADDRESS
    result = _run(lifecycle.start)
    assert "arcsecond api use local" in result.output

    ArcsecondConfig.set_current_api_name(local.LOCAL_API_NAME)
    result = _run(lifecycle.start)
    assert "arcsecond api use local" not in result.output
    ArcsecondConfig.write_cli_setting("api", None)


def test_start_shows_the_lan_address_when_one_is_declared(install):
    (install["path"] / ".env").write_text("HOSTED_FRONTEND_HOST=10.0.0.77:5555\n")
    result = _run(lifecycle.start)
    assert "http://10.0.0.77:5555" in result.output
    assert "only works on this machine" not in result.output


@pytest.mark.parametrize(
    "reason, fragment",
    [
        ("missing", "arcsecond status"),
        ("unhealthy", "logs backend"),
        ("timeout", "still be working"),
    ],
)
def test_start_says_why_the_backend_is_not_ready(
    install, monkeypatch, reason, fragment
):
    monkeypatch.setattr(stack, "wait_for_backend", lambda **k: reason)
    result = _run(lifecycle.start)
    assert result.exit_code != 0
    assert fragment in result.output


def test_start_without_an_installation_says_where_it_looked(
    install, monkeypatch, tmp_path
):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    stack.remember_install_dir(tmp_path / "nowhere")
    result = _run(lifecycle.start)
    assert result.exit_code != 0
    assert "Could not find an Arcsecond.local installation" in result.output
    assert str(empty) in result.output


def test_dir_points_at_another_installation(install, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    (other / "docker-compose.yml").write_text("services: {}\n")
    (other / ".env").write_text("")
    monkeypatch.chdir(tmp_path.parent)
    result = _run(lifecycle.start, "--dir", str(other))
    assert result.exit_code == 0, result.output
    assert str(other) in result.output


# --- stop / restart ----------------------------------------------------------


def test_stop_stops_and_never_removes_volumes(install):
    result = _run(lifecycle.stop)
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("stop",)]

    install["calls"].clear()
    result = _run(lifecycle.stop, "--down")
    assert install["calls"] == [("down",)]
    assert not any("-v" in call or "--volumes" in call for call in install["calls"])


def test_restart_recreates_the_named_services(install):
    result = _run(lifecycle.restart, "backend", "worker")
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("up", "-d", "--force-recreate", "backend", "worker")]
    assert "is up" in result.output  # backend was among them: waited for it


def test_restart_of_a_side_service_does_not_wait_for_the_backend(install, monkeypatch):
    monkeypatch.setattr(stack, "wait_for_backend", lambda **k: pytest.fail("waited"))
    result = _run(lifecycle.restart, "alerts")
    assert result.exit_code == 0, result.output
    assert "Done." in result.output


def test_restart_without_names_recreates_everything(install):
    result = _run(lifecycle.restart)
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("up", "-d", "--force-recreate")]


# --- status ------------------------------------------------------------------


def test_status_lists_containers_and_says_the_template_is_current(install, monkeypatch):
    monkeypatch.setattr(
        stack,
        "services_status",
        lambda install: [
            {
                "Service": "web",
                "State": "running",
                "Health": "",
                "Image": "ghcr.io/x/web:1",
            },
            {
                "Service": "backend",
                "State": "running",
                "Health": "healthy",
                "Image": "ghcr.io/x/api:1",
            },
            {
                "Service": "worker",
                "State": "exited",
                "Health": "",
                "Image": "ghcr.io/x/api:1",
            },
        ],
    )
    result = _run(lifecycle.status)
    assert result.exit_code == 0, result.output
    assert "(current)" in result.output
    assert (
        result.output.index("backend")
        < result.output.index("web")
        < result.output.index("worker")
    )
    assert "exited" in result.output
    assert "Live-image proxy: not running" in result.output
    assert "http://localhost:5555" in result.output


def test_status_flags_an_outdated_compose_file(install):
    (install["path"] / "docker-compose.yml").write_text("# Version 1.0\nservices: {}\n")
    result = _run(lifecycle.status)
    assert "arcsecond update" in result.output


def test_status_without_docker_still_describes_the_installation(install, monkeypatch):
    def unavailable():
        raise lifecycle.ArcsecondError(stack.DOCKER_NOT_RUNNING)

    monkeypatch.setattr(stack, "ensure_docker", unavailable)
    result = _run(lifecycle.status)
    assert result.exit_code == 0, result.output
    assert "unavailable" in result.output
    assert "Docker Desktop" in result.output
    assert str(install["path"]) in result.output


def test_status_mentions_the_proxy_and_its_autostart(install, monkeypatch):
    monkeypatch.setattr(cameras, "_running_proxy_port", lambda: 8765)
    monkeypatch.setattr(autostart, "is_enabled", lambda: True)
    result = _run(lifecycle.status)
    assert "running on port 8765" in result.output
    assert "when you log in" in result.output


# --- logs --------------------------------------------------------------------


def test_logs_passes_service_tail_and_follow_through(install, monkeypatch):
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(lifecycle.subprocess, "run", run)
    result = _run(lifecycle.logs, "backend", "-f", "--tail", "50")
    assert result.exit_code == 0, result.output
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tail") + 1] == "50"
    assert "--follow" in cmd
    assert cmd[-1] == "backend"


def test_logs_default_shows_recent_lines_of_everything(install, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        lifecycle.subprocess,
        "run",
        lambda cmd, **k: seen.setdefault("cmd", cmd)
        and subprocess.CompletedProcess(cmd, 0),
    )
    _run(lifecycle.logs)
    assert seen["cmd"][-2:] == ["--tail", "200"]


# --- update ------------------------------------------------------------------


def test_update_refreshes_the_files_then_pulls_and_restarts(install, monkeypatch):
    written = {}
    monkeypatch.setattr(
        lifecycle,
        "write_env_file",
        lambda directory=None: written.setdefault("env", directory),
    )
    monkeypatch.setattr(
        lifecycle,
        "write_docker_compose_file",
        lambda enabled_services, directory=None: written.setdefault(
            "compose", directory
        ),
    )
    monkeypatch.setattr(
        lifecycle,
        "_resolve_optional_services",
        lambda env_path, flags, compose_path=None: (set(), []),
    )

    result = _run(lifecycle.update)
    assert result.exit_code == 0, result.output
    assert written == {"env": Path(install["path"]), "compose": Path(install["path"])}
    assert install["calls"] == [("pull",), ("up", "-d", "--remove-orphans")]
    assert "is up" in result.output


def test_update_remembers_an_installation_setup_never_recorded(install, monkeypatch):
    """Installations from before 4.0 were never recorded in config.ini; after
    one update the other commands find them from any folder."""
    monkeypatch.setattr(lifecycle, "write_env_file", lambda directory=None: None)
    monkeypatch.setattr(
        lifecycle,
        "write_docker_compose_file",
        lambda enabled_services, directory=None: None,
    )
    monkeypatch.setattr(
        lifecycle,
        "_resolve_optional_services",
        lambda env_path, flags, compose_path=None: (set(), []),
    )
    stack.ArcsecondConfig.write_cli_setting(stack.CLI_KEY_INSTALL_DIR, None)
    assert stack.remembered_install_dir() is None

    result = _run(lifecycle.update)
    assert result.exit_code == 0, result.output
    assert stack.remembered_install_dir() == Path(install["path"]).resolve()


def test_update_brings_a_3_20_installation_to_the_packaged_compose_file(
    install, monkeypatch
):
    """End to end on the files: the 6.4 template 3.20 wrote, alerts included
    and no decision in .env, comes out as the packaged file with alerts kept."""
    path = Path(install["path"])
    # Every key 3.19 and 3.20 wrote: nothing is generated, nothing prompts.
    (path / ".env").write_text(
        "SECRET_KEY=s\nAUTH_JWT_SIGNING_KEY=a\nAGENT_JWT_SIGNING_KEY=g\n"
        'FIELD_ENCRYPTION_KEY=f\nSHARED_DATA_PATH="/data"\n'
        "POSTGRES_USER=arcsecond_docker\nPOSTGRES_PASSWORD=p\n"
        "POSTGRES_DB=arcsecond_docker\nGCN_CONSUMER_CLIENT_ID=\n"
        "GCN_CONSUMER_CLIENT_SECRET=\n",
        encoding="utf-8",
    )
    fixtures = Path(__file__).parent / "fixtures"
    (path / "docker-compose.yml").write_text(
        (fixtures / "docker-compose-6.4.yml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: False)

    result = _run(lifecycle.update)
    assert result.exit_code == 0, result.output
    assert (path / "docker-compose.yml").read_text(
        encoding="utf-8"
    ) == local.packaged_compose_text()
    env = (path / ".env").read_text(encoding="utf-8")
    assert "alerts:yes" in env
    # Retired, not removed: an older release's key stays put.
    assert "AGENT_JWT_SIGNING_KEY=g" in env
    assert list(path.glob("docker-compose.backup-*.yml"))


# --- the surface ------------------------------------------------------------


def test_the_lifecycle_commands_are_mounted():
    from arcsecond import cli

    listing = CliRunner().invoke(cli.main, ["--help"]).output
    for command in ("start", "stop", "restart", "status", "logs", "update"):
        assert f"  {command} " in listing, command
    assert "netcam" not in cli.main.commands


# --- update: the new release checks the database first ----------------------


REFUSAL = """CommandError: This database is at release 7.4, but its schema is not the one that release builds.
Nothing was changed, and nothing was guessed. Every difference:
    datasets_dataset.archive_id: unexpected column (integer)"""


@pytest.fixture
def quiet_update(monkeypatch):
    monkeypatch.setattr(lifecycle, "write_env_file", lambda directory=None: None)
    monkeypatch.setattr(
        lifecycle,
        "write_docker_compose_file",
        lambda enabled_services, directory=None: None,
    )
    monkeypatch.setattr(
        lifecycle,
        "_resolve_optional_services",
        lambda env_path, flags, compose_path=None: (set(), []),
    )
    monkeypatch.setattr(lifecycle, "offer_disks", lambda install: None)
    monkeypatch.setattr(preflight.time, "sleep", lambda seconds: None)


def _answers(monkeypatch, install, check, ready=(0,), db_running=True):
    """compose answering the database probe with `ready` in turn, and the check with `check`."""
    probes = list(ready)

    def compose(_, *args, timeout=None):
        install["captured"].append(tuple(args))
        if args[0] == "ps":
            return subprocess.CompletedProcess(
                list(args), 0, "f00d\n" if db_running else "", ""
            )
        if args[0] == "exec":
            return subprocess.CompletedProcess(
                list(args), probes.pop(0) if len(probes) > 1 else probes[0], "", ""
            )
        if args[0] == "run":
            return check
        return subprocess.CompletedProcess(list(args), 0, "", "")

    monkeypatch.setattr(stack, "compose", compose)


def test_an_accepted_database_is_checked_after_the_pull_and_before_the_restart(
    install, quiet_update
):
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("pull",), ("up", "-d", "--remove-orphans")]
    run = next(args for args in install["captured"] if args[0] == "run")
    assert run == (
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "python3",
        "backend",
        "manage.py",
        "rebaseline_migrations",
        "--check",
    )
    assert "357 rows would be replaced by 50" in result.output


def test_a_refusal_stops_the_update_before_anything_restarts(
    install, quiet_update, monkeypatch
):
    _answers(monkeypatch, install, subprocess.CompletedProcess([], 1, "", REFUSAL))
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert install["calls"] == [("pull",)]
    assert "Arcsecond keeps running as" in result.output
    reports = list(install["path"].glob("update-check-*.txt"))
    assert len(reports) == 1
    assert "archive_id: unexpected column" in reports[0].read_text()
    assert str(reports[0]) in result.output
    # The downloaded images must not start at the next `arcsecond start`.
    env = (install["path"] / ".env").read_text()
    assert "ARCSECOND_API_IMAGE=ghcr.io/arcsecond-io/arcsecond-api:7.4.1" in env
    assert "ARCSECOND_WEB_IMAGE=ghcr.io/arcsecond-io/arcsecond-web:7.4.1" in env
    assert "HOSTED_FRONTEND_HOST=" in env
    assert "Remove them" in result.output


def test_a_refusal_leaves_images_the_operator_chose(install, quiet_update, monkeypatch):
    (install["path"] / ".env").write_text(
        "ARCSECOND_API_IMAGE=arcsecond-api:latest\nARCSECOND_WEB_IMAGE=\n"
    )
    _answers(monkeypatch, install, subprocess.CompletedProcess([], 1, "", REFUSAL))
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert (
        install["path"] / ".env"
    ).read_text() == "ARCSECOND_API_IMAGE=arcsecond-api:latest\nARCSECOND_WEB_IMAGE=\n"
    assert "left" in result.output and "ARCSECOND_API_IMAGE" in result.output


def test_an_empty_pin_is_filled_in_place(install, quiet_update, monkeypatch):
    (install["path"] / ".env").write_text(
        "ARCSECOND_API_IMAGE=\nARCSECOND_WEB_IMAGE=\nOTHER=1\n"
    )
    _answers(monkeypatch, install, subprocess.CompletedProcess([], 1, "", REFUSAL))
    CliRunner().invoke(lifecycle.update, [])
    assert (install["path"] / ".env").read_text() == (
        "ARCSECOND_API_IMAGE=ghcr.io/arcsecond-io/arcsecond-api:7.4.1\n"
        "ARCSECOND_WEB_IMAGE=ghcr.io/arcsecond-io/arcsecond-web:7.4.1\nOTHER=1\n"
    )


BEHIND_REFUSAL = """CommandError: This database has not reached release 7.4, which must come first.
Nothing was changed. On a self-hosted install, add these lines to .env:

Migrations not applied:
    targets.0012_one_target_per_owner_and_name"""


def test_an_install_behind_is_told_to_go_through_the_previous_release(
    install, quiet_update, monkeypatch
):
    _answers(
        monkeypatch, install, subprocess.CompletedProcess([], 1, "", BEHIND_REFUSAL)
    )
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert install["calls"] == [("pull",)]
    env = (install["path"] / ".env").read_text()
    assert "ARCSECOND_API_IMAGE=ghcr.io/arcsecond-io/arcsecond-api:7.4.1" in env
    assert "ARCSECOND_WEB_IMAGE=ghcr.io/arcsecond-io/arcsecond-web:7.4.1" in env
    output = " ".join(result.output.split())
    assert "must go through release 7.4.1 before this one" in output
    assert "1. Run `arcsecond update` now" in output
    assert "3. Run `arcsecond update` again" in output
    # Nothing for Arcsecond to look at: the report stays, unasked for.
    assert "no need to send it" in output
    assert "Please send" not in output
    assert len(list(install["path"].glob("update-check-*.txt"))) == 1


def test_an_install_behind_with_its_own_images_gets_the_lines_to_set(
    install, quiet_update, monkeypatch
):
    (install["path"] / ".env").write_text("ARCSECOND_API_IMAGE=arcsecond-api:latest\n")
    _answers(
        monkeypatch, install, subprocess.CompletedProcess([], 1, "", BEHIND_REFUSAL)
    )
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert (
        install["path"] / ".env"
    ).read_text() == "ARCSECOND_API_IMAGE=arcsecond-api:latest\n"
    output = " ".join(result.output.split())
    assert "ARCSECOND_API_IMAGE=ghcr.io/arcsecond-io/arcsecond-api:7.4.1" in output
    assert "put your own images back" in output
    assert "Please send" not in output


def test_drift_still_asks_for_the_report(install, quiet_update, monkeypatch):
    _answers(monkeypatch, install, subprocess.CompletedProcess([], 1, "", REFUSAL))
    result = CliRunner().invoke(lifecycle.update, [])
    assert "Please send that file to Arcsecond" in result.output
    assert "must go through" not in result.output


def test_an_image_without_the_check_updates_as_before(
    install, quiet_update, monkeypatch
):
    unknown = subprocess.CompletedProcess(
        [], 1, "", "Unknown command: 'rebaseline_migrations'\nType 'manage.py help'"
    )
    _answers(monkeypatch, install, unknown)
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 0, result.output
    assert install["calls"] == [("pull",), ("up", "-d", "--remove-orphans")]
    assert not list(install["path"].glob("update-check-*.txt"))
    assert "IMAGE" not in (install["path"] / ".env").read_text()


def test_any_other_failure_of_the_check_also_stops_the_update(
    install, quiet_update, monkeypatch
):
    crash = subprocess.CompletedProcess(
        [], 1, "", "Traceback ...\nOperationalError: could not connect"
    )
    _answers(monkeypatch, install, crash)
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert install["calls"] == [("pull",)]
    assert list(install["path"].glob("update-check-*.txt"))


def test_a_database_still_starting_is_waited_for(install, quiet_update, monkeypatch):
    empty = subprocess.CompletedProcess(
        [], 0, "Empty database: nothing to rebaseline.\n", ""
    )
    _answers(monkeypatch, install, empty, ready=(2, 2, 0))
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 0, result.output
    assert [args[0] for args in install["captured"]].count("exec") == 3


def test_a_database_that_never_answers_stops_the_update(
    install, quiet_update, monkeypatch
):
    _answers(
        monkeypatch, install, subprocess.CompletedProcess([], 0, "", ""), ready=(2,)
    )
    monkeypatch.setattr(preflight, "DB_READY_TIMEOUT", 0)
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert "did not answer" in result.output
    assert install["calls"] == [("pull",)]
    assert "arcsecond-api:7.4.1" in (install["path"] / ".env").read_text()


def test_a_stopped_installation_is_left_stopped_when_the_update_stops(
    install, quiet_update, monkeypatch
):
    _answers(
        monkeypatch,
        install,
        subprocess.CompletedProcess([], 1, "", REFUSAL),
        db_running=False,
    )
    result = CliRunner().invoke(lifecycle.update, [])
    assert result.exit_code == 1
    assert install["captured"][-1] == ("stop", "db")


def test_a_running_database_is_left_running_when_the_update_stops(
    install, quiet_update, monkeypatch
):
    _answers(monkeypatch, install, subprocess.CompletedProcess([], 1, "", REFUSAL))
    CliRunner().invoke(lifecycle.update, [])
    assert ("stop", "db") not in install["captured"]
