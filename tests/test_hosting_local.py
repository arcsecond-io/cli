from importlib import resources
from pathlib import Path, PurePosixPath, PureWindowsPath

from click.testing import CliRunner

from arcsecond.hosting import forecast, local

FIXTURES = Path(__file__).parent / "fixtures"


def _stub_env_generators(monkeypatch):
    monkeypatch.setattr(local, "_get_random_secret_key", lambda: "test-secret")
    monkeypatch.setattr(local, "_get_encryption_key", lambda: "test-encryption")
    monkeypatch.setattr(
        local, "_get_random_postgres_password", lambda: "test-pg-password"
    )
    monkeypatch.setattr(local, "prompt_shared_data_path", lambda: "/tmp/shared-data")
    monkeypatch.setattr(local, "_offer_token", lambda: None)
    monkeypatch.setattr(local, "_offer_sky_map", lambda env_path, flag: None)
    # The flag still applies; the prompt never fires (tests/test_hosting_forecast.py).
    monkeypatch.setattr(
        local,
        "_offer_forecast_key",
        lambda env_path, key: forecast.offer(env_path, key=key, interactive=False),
    )
    # The machine running the tests has a LAN address of its own; tests that
    # want one give it.
    monkeypatch.setattr(local, "lan_ipv4", lambda: None)


def _packaged_compose_text():
    return (
        resources.files("arcsecond.hosting.docker")
        .joinpath("docker-compose.yml")
        .read_text(encoding="utf-8")
    )


def test_write_env_file_includes_jwt_signing_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local, "_get_random_secret_key", lambda: "test-secret")
    monkeypatch.setattr(local, "_get_encryption_key", lambda: "test-encryption")
    monkeypatch.setattr(
        local, "_get_random_postgres_password", lambda: "test-pg-password"
    )
    monkeypatch.setattr(local, "prompt_shared_data_path", lambda: "/tmp/shared-data")
    monkeypatch.setattr(local, "_offer_token", lambda: None)

    local.write_env_file()

    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert "SECRET_KEY=test-secret" in env_contents
    assert "AUTH_JWT_SIGNING_KEY=test-secret" in env_contents
    # Read by no backend since 7.7 (the agents app is gone): not written.
    assert "AGENT_JWT_SIGNING_KEY" not in env_contents
    assert "FIELD_ENCRYPTION_KEY=test-encryption" in env_contents
    assert 'SHARED_DATA_PATH="/tmp/shared-data"' in env_contents
    # Fresh installs get a per-install random password, never the historical default.
    assert "POSTGRES_PASSWORD=test-pg-password" in env_contents
    assert "POSTGRES_PASSWORD=arcsecond_docker" not in env_contents


def test_write_env_file_generates_strong_password_on_fresh_install(
    tmp_path, monkeypatch
):
    """End-to-end: when the helper is not stubbed, the generated value
    actually has the entropy / character set we expect."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local, "_get_random_secret_key", lambda: "x")
    monkeypatch.setattr(local, "_get_encryption_key", lambda: "x")
    monkeypatch.setattr(local, "prompt_shared_data_path", lambda: "/tmp/p")

    local.write_env_file()

    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    pg_line = next(
        line
        for line in env_contents.splitlines()
        if line.startswith("POSTGRES_PASSWORD=")
    )
    pg_password = pg_line.split("=", 1)[1]
    assert pg_password != "arcsecond_docker"
    assert len(pg_password) >= 32, f"too weak: {pg_password!r}"
    # URL-safe base64 alphabet: never needs quoting in shells or connection strings.
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    assert set(pg_password) <= allowed


def test_write_env_file_preserves_existing_values_and_adds_missing(
    tmp_path, monkeypatch
):
    """Critical for upgrades: rewriting POSTGRES_PASSWORD in .env after
    Postgres has been initialized would lock the operator out — the live
    DB still uses the original password baked in at first boot. Existing
    keys must never be touched."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local, "_get_random_secret_key", lambda: "generated-secret")
    monkeypatch.setattr(local, "_get_encryption_key", lambda: "generated-encryption")
    monkeypatch.setattr(
        local, "_get_random_postgres_password", lambda: "freshly-generated-but-unused"
    )
    monkeypatch.setattr(
        local, "prompt_shared_data_path", lambda: "/tmp/generated-shared"
    )

    env_path = Path(tmp_path) / ".env"
    env_path.write_text(
        "\n".join(
            [
                "SECRET_KEY=existing-secret",
                "AGENT_JWT_SIGNING_KEY=retired-but-kept",
                "POSTGRES_USER=existing-user",
                "POSTGRES_PASSWORD=existing-pg-password",
                "",
            ]
        ),
        encoding="utf-8",
    )

    local.write_env_file()
    env_contents = env_path.read_text(encoding="utf-8")

    assert "SECRET_KEY=existing-secret" in env_contents
    assert "POSTGRES_USER=existing-user" in env_contents
    # The pre-existing Postgres password is preserved verbatim — never overwritten.
    assert "POSTGRES_PASSWORD=existing-pg-password" in env_contents
    assert "POSTGRES_PASSWORD=freshly-generated-but-unused" not in env_contents
    assert "AUTH_JWT_SIGNING_KEY=generated-secret" in env_contents
    # A key the CLI no longer writes stays where an older release put it.
    assert "AGENT_JWT_SIGNING_KEY=retired-but-kept" in env_contents
    assert "AGENT_JWT_SIGNING_KEY=generated-secret" not in env_contents
    assert "FIELD_ENCRYPTION_KEY=generated-encryption" in env_contents
    assert 'SHARED_DATA_PATH="/tmp/generated-shared"' in env_contents
    assert "POSTGRES_DB=arcsecond_docker" in env_contents


def test_write_env_file_adds_gcn_placeholder_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)

    local.write_env_file()

    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert "GCN_CONSUMER_CLIENT_ID=\n" in env_contents
    assert "GCN_CONSUMER_CLIENT_SECRET=\n" in env_contents
    assert local.GCN_ENV_COMMENT in env_contents


def test_write_env_file_backfills_gcn_keys_into_existing_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)

    local.write_env_file()
    env_path = Path(tmp_path) / ".env"
    before = env_path.read_text(encoding="utf-8")
    pruned = "\n".join(
        line
        for line in before.splitlines()
        if not line.startswith("GCN_") and line != local.GCN_ENV_COMMENT
    )
    env_path.write_text(pruned + "\n", encoding="utf-8")

    local.write_env_file()
    after = env_path.read_text(encoding="utf-8")
    assert "GCN_CONSUMER_CLIENT_ID=" in after
    assert "GCN_CONSUMER_CLIENT_SECRET=" in after
    assert local.GCN_ENV_COMMENT in after
    assert "SECRET_KEY=test-secret" in after


def test_write_env_file_does_not_prompt_when_nothing_is_missing(tmp_path, monkeypatch):
    """The SHARED_DATA_PATH prompt used to fire on every re-run because the
    value dict was built eagerly. Values must now be computed lazily."""
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)
    local.write_env_file()

    def explode():
        raise AssertionError("prompt fired although .env is complete")

    monkeypatch.setattr(local, "prompt_shared_data_path", explode)
    local.write_env_file()


def test_expand_path_writes_forward_slashes_on_windows(monkeypatch):
    """Compose parses .env itself and treats a backslash as an escape, so a
    native Windows path silently loses characters before it reaches the bind
    mount. Everything we write must be posix-style."""
    monkeypatch.setattr(local, "_PATH_FLAVOUR", PureWindowsPath)

    assert local.expand_path(r"C:\Users\Obs\Data") == "C:/Users/Obs/Data"
    assert local.expand_path("C:/Users/Obs/Data") == "C:/Users/Obs/Data"
    assert "\\" not in local.expand_path(r"D:\astro\shared data\2026")


def test_expand_path_keeps_backslashes_on_posix(monkeypatch):
    """They are legal filename characters here — converting would point the
    mount at a different directory."""
    monkeypatch.setattr(local, "_PATH_FLAVOUR", PurePosixPath)

    assert local.expand_path("/tmp/odd\\name") == "/tmp/odd\\name"
    assert local.expand_path("/tmp/shared-data") == "/tmp/shared-data"


def test_prompted_windows_path_lands_unescaped_in_the_env_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local, "_get_random_secret_key", lambda: "x")
    monkeypatch.setattr(local, "_get_encryption_key", lambda: "x")
    monkeypatch.setattr(local, "_get_random_postgres_password", lambda: "x")
    # The real prompt runs here — this is the path the Windows operator takes.
    monkeypatch.setattr(local, "_PATH_FLAVOUR", PureWindowsPath)
    monkeypatch.setattr("builtins.input", lambda _: r"C:\Users\Obs\Data")

    local.write_env_file()

    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert 'SHARED_DATA_PATH="C:/Users/Obs/Data"' in env_contents


def test_compose_fresh_write_with_alerts_contains_the_block(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local.write_docker_compose_file(enabled_services={"alerts"})

    text = (Path(tmp_path) / "docker-compose.yml").read_text(encoding="utf-8")
    assert text == _packaged_compose_text()
    assert "# >>> arcsecond:alerts" in text
    assert "container_name: arcsecond-alerts" in text
    assert text.index("arcsecond-alerts") < text.index("\nvolumes:")


def test_compose_fresh_write_without_alerts_strips_the_block(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local.write_docker_compose_file()

    text = (Path(tmp_path) / "docker-compose.yml").read_text(encoding="utf-8")
    assert "arcsecond:alerts" not in text
    assert "arcsecond-alerts" not in text
    assert "\n\n\n" not in text  # the blank separator went with the block


def _backups(tmp_path):
    return sorted(Path(tmp_path).glob("docker-compose.backup-*.yml"))


def test_compose_already_current_is_left_alone_and_backs_nothing_up(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    local.write_docker_compose_file()
    capsys.readouterr()

    local.write_docker_compose_file()

    assert _backups(tmp_path) == []
    assert "up to date" in capsys.readouterr().out


def test_compose_edited_by_hand_is_backed_up_and_replaced(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    compose_path = Path(tmp_path) / "docker-compose.yml"
    compose_path.write_text("custom-compose-content\n", encoding="utf-8")

    local.write_docker_compose_file()

    expected = local._strip_optional_service_block(_packaged_compose_text(), "alerts")
    assert compose_path.read_text(encoding="utf-8") == expected
    [backup] = _backups(tmp_path)
    assert backup.read_text(encoding="utf-8") == "custom-compose-content\n"
    out = capsys.readouterr().out
    assert backup.name in out
    assert "docker-compose.override.yml" in out


def test_compose_from_before_4_0_becomes_the_packaged_one(tmp_path, monkeypatch):
    """The installation 3.20 left: template 6.4, untouched. It used to be taken
    for an edited file and kept, so the new images ran on the old file."""
    monkeypatch.chdir(tmp_path)
    old = (FIXTURES / "docker-compose-6.4.yml").read_text(encoding="utf-8")
    compose_path = Path(tmp_path) / "docker-compose.yml"
    compose_path.write_text(old, encoding="utf-8")

    local.write_docker_compose_file()

    text = compose_path.read_text(encoding="utf-8")
    assert local._compose_version(text) == local._compose_version(
        _packaged_compose_text()
    )
    assert "container_name: arcsecond-dataworker" in text
    [backup] = _backups(tmp_path)
    assert backup.read_text(encoding="utf-8") == old


def test_compose_crlf_copy_of_the_packaged_file_counts_as_current(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    expected = local._strip_optional_service_block(_packaged_compose_text(), "alerts")
    (Path(tmp_path) / "docker-compose.yml").write_bytes(
        expected.replace("\n", "\r\n").encode("utf-8")
    )

    local.write_docker_compose_file()

    assert _backups(tmp_path) == []


def test_compose_backups_never_overwrite_each_other(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    compose_path = Path(tmp_path) / "docker-compose.yml"
    for content in ("first\n", "second\n"):
        compose_path.write_text(content, encoding="utf-8")
        local.write_docker_compose_file()

    contents = {b.read_text(encoding="utf-8") for b in _backups(tmp_path)}
    assert contents == {"first\n", "second\n"}


def test_compose_enabling_and_disabling_alerts_rewrites_the_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    compose_path = Path(tmp_path) / "docker-compose.yml"
    local.write_docker_compose_file()

    local.write_docker_compose_file(enabled_services={"alerts"})
    assert compose_path.read_text(encoding="utf-8") == _packaged_compose_text()

    local.write_docker_compose_file()
    assert "arcsecond:alerts" not in compose_path.read_text(encoding="utf-8")


def test_compose_removes_the_latest_copy_older_clis_left(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    latest = Path(tmp_path) / "docker-compose.latest.yml"
    latest.write_text("an older packaged copy\n", encoding="utf-8")

    local.write_docker_compose_file()

    assert not latest.exists()


def test_alerts_running_in_an_undecided_install_are_kept(tmp_path, monkeypatch):
    """3.20 put the alerts block in the file before .env recorded the answer.
    Rewriting the file must not drop a service that runs today."""
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: False)
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        (FIXTURES / "docker-compose-6.4.yml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    enabled, to_record = local._resolve_optional_services(
        tmp_path / ".env", {}, compose_path=compose_path
    )

    assert enabled == {"alerts"}
    assert to_record == [("alerts", True)]


def test_an_undecided_install_without_alerts_is_still_asked(tmp_path, monkeypatch):
    """A file from before the alerts service existed says nothing about it:
    the operator is offered it, as on a fresh setup."""
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(local.click, "confirm", lambda *a, **k: True)
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        (FIXTURES / "docker-compose-6.2.yml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    enabled, to_record = local._resolve_optional_services(
        tmp_path / ".env", {}, compose_path=compose_path
    )

    assert enabled == {"alerts"}
    assert to_record == [("alerts", True)]


def test_a_recorded_no_wins_over_the_file(tmp_path):
    env_path = tmp_path / ".env"
    local._record_optional_service_decision(env_path, "alerts", False)
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(_packaged_compose_text(), encoding="utf-8")

    enabled, to_record = local._resolve_optional_services(
        env_path, {}, compose_path=compose_path
    )

    assert enabled == set()
    assert to_record == []


def test_optional_service_decisions_roundtrip(tmp_path):
    env_path = tmp_path / ".env"
    local._record_optional_service_decision(env_path, "alerts", True)
    assert local._read_optional_service_decisions(env_path) == {"alerts": True}

    local._record_optional_service_decision(env_path, "alerts", False)
    assert local._read_optional_service_decisions(env_path) == {"alerts": False}
    contents = env_path.read_text(encoding="utf-8")
    assert contents.count(local.OPTIONAL_SERVICES_ENV_KEY) == 1


def test_optional_service_decisions_preserve_unknown_tokens(tmp_path):
    """A newer CLI may have recorded services this version does not know;
    a downgrade must not silently discard their answers."""
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"{local.OPTIONAL_SERVICES_ENV_KEY}=futureservice:yes\n", encoding="utf-8"
    )

    local._record_optional_service_decision(env_path, "alerts", True)

    line = env_path.read_text(encoding="utf-8")
    assert "futureservice:yes" in line
    assert "alerts:yes" in line
    assert local._read_optional_service_decisions(env_path) == {"alerts": True}


def test_setup_with_alerts_flag_records_and_includes_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)

    result = CliRunner().invoke(local.setup, ["--with-alerts"])

    assert result.exit_code == 0, result.output
    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert f"{local.OPTIONAL_SERVICES_ENV_KEY}=alerts:yes" in env_contents
    compose = (Path(tmp_path) / "docker-compose.yml").read_text(encoding="utf-8")
    assert "container_name: arcsecond-alerts" in compose
    assert "docs.arcsecond.io" in result.output


def test_setup_non_interactive_run_skips_the_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: False)

    result = CliRunner().invoke(local.setup, [])

    assert result.exit_code == 0, result.output
    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert local.OPTIONAL_SERVICES_ENV_KEY not in env_contents
    compose = (Path(tmp_path) / "docker-compose.yml").read_text(encoding="utf-8")
    assert "arcsecond:alerts" not in compose
    assert "Skipping optional-service prompts" in result.output


def test_setup_prompt_decline_is_recorded_and_not_reasked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: True)

    first = CliRunner().invoke(local.setup, [], input="n\n")
    assert first.exit_code == 0, first.output
    env_contents = (Path(tmp_path) / ".env").read_text(encoding="utf-8")
    assert f"{local.OPTIONAL_SERVICES_ENV_KEY}=alerts:no" in env_contents

    # No input provided: a re-prompt would abort the run.
    second = CliRunner().invoke(local.setup, [])
    assert second.exit_code == 0, second.output
    assert "Include the optional" not in second.output


# --- 4.0: the LAN address, the remembered folder, the local API ---------------


def _setup(tmp_path, monkeypatch, *args):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: False)
    return CliRunner().invoke(local.setup, list(args))


def test_setup_writes_the_frontend_host_placeholder_with_its_explanation(
    tmp_path, monkeypatch
):
    result = _setup(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    env_contents = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"{local.FRONTEND_HOST_ENV_KEY}=\n" in env_contents
    assert "start/network" in env_contents


def test_setup_lan_host_fills_it_in_with_the_default_port(tmp_path, monkeypatch):
    result = _setup(tmp_path, monkeypatch, "--lan-host", "192.168.1.42")
    assert result.exit_code == 0, result.output
    env_contents = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"{local.FRONTEND_HOST_ENV_KEY}=192.168.1.42:5555\n" in env_contents
    assert env_contents.count(local.FRONTEND_HOST_ENV_KEY + "=") == 1
    assert "http://192.168.1.42:5555" in result.output


def test_setup_lan_host_rewrites_an_existing_value_and_keeps_a_given_port(
    tmp_path, monkeypatch
):
    _setup(tmp_path, monkeypatch, "--lan-host", "192.168.1.42")
    result = _setup(tmp_path, monkeypatch, "--lan-host", "arcsecond.local:5556")
    assert result.exit_code == 0, result.output
    env_contents = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"{local.FRONTEND_HOST_ENV_KEY}=arcsecond.local:5556\n" in env_contents
    assert f"{local.FRONTEND_HOST_ENV_KEY}=192.168.1.42" not in env_contents


def test_setup_lan_host_refuses_a_scheme_or_a_path(tmp_path, monkeypatch):
    result = _setup(tmp_path, monkeypatch, "--lan-host", "http://192.168.1.42:5555")
    assert result.exit_code != 0
    assert "without scheme" in result.output


def _setup_on_lan(tmp_path, monkeypatch, lan, *args):
    monkeypatch.chdir(tmp_path)
    _stub_env_generators(monkeypatch)
    monkeypatch.setattr(local, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(local, "lan_ipv4", lambda: lan)
    return CliRunner().invoke(local.setup, list(args))


def _declared(tmp_path):
    for line in (tmp_path / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(local.FRONTEND_HOST_ENV_KEY + "="):
            return line.split("=", 1)[1]
    return None


def test_setup_declares_the_lan_address_when_none_is_declared(tmp_path, monkeypatch):
    result = _setup_on_lan(tmp_path, monkeypatch, "192.168.1.42")
    assert result.exit_code == 0, result.output
    assert _declared(tmp_path) == "192.168.1.42:5555"
    assert "http://192.168.1.42:5555" in result.output
    assert "--lan-host" in result.output


def test_setup_fills_in_an_empty_address_left_by_an_older_setup(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"{local.FRONTEND_HOST_ENV_KEY}=\n")
    result = _setup_on_lan(tmp_path, monkeypatch, "192.168.1.42")
    assert result.exit_code == 0, result.output
    assert _declared(tmp_path) == "192.168.1.42:5555"


def test_setup_never_overwrites_a_declared_address(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        f"{local.FRONTEND_HOST_ENV_KEY}=arcsecond.local:5555\n"
    )
    result = _setup_on_lan(tmp_path, monkeypatch, "192.168.1.42")
    assert result.exit_code == 0, result.output
    assert _declared(tmp_path) == "arcsecond.local:5555"
    assert "192.168.1.42" not in result.output


def test_setup_lan_host_wins_over_the_detected_address(tmp_path, monkeypatch):
    result = _setup_on_lan(
        tmp_path, monkeypatch, "192.168.1.42", "--lan-host", "arcsecond.local"
    )
    assert result.exit_code == 0, result.output
    assert _declared(tmp_path) == "arcsecond.local:5555"


def test_setup_leaves_the_address_empty_without_a_network(tmp_path, monkeypatch):
    for lan in (None, "127.0.0.1"):
        result = _setup_on_lan(tmp_path, monkeypatch, lan)
        assert result.exit_code == 0, result.output
        assert _declared(tmp_path) == ""


def test_an_empty_lan_host_keeps_the_links_on_this_machine_across_setups(
    tmp_path, monkeypatch
):
    first = _setup_on_lan(tmp_path, monkeypatch, "192.168.1.42", "--lan-host", "")
    assert first.exit_code == 0, first.output
    assert "this machine only" in first.output
    second = _setup_on_lan(tmp_path, monkeypatch, "192.168.1.42")
    assert second.exit_code == 0, second.output
    assert _declared(tmp_path) == local.THIS_MACHINE_ONLY_HOST


def test_setup_remembers_the_folder_for_start_to_find(tmp_path, monkeypatch):
    from arcsecond.hosting import stack

    result = _setup(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert stack.remembered_install_dir() == tmp_path.resolve()


def test_setup_registers_the_local_api_without_overwriting_an_operators_address(
    tmp_path, monkeypatch
):
    from arcsecond.api.config import ArcsecondConfig

    ArcsecondConfig(api_name=local.LOCAL_API_NAME).api_server = ""
    _setup(tmp_path, monkeypatch)
    assert (
        ArcsecondConfig(api_name=local.LOCAL_API_NAME).api_server
        == local.LOCAL_API_ADDRESS
    )

    ArcsecondConfig(api_name=local.LOCAL_API_NAME).api_server = "http://10.0.0.77:8800"
    _setup(tmp_path, monkeypatch)
    assert (
        ArcsecondConfig(api_name=local.LOCAL_API_NAME).api_server
        == "http://10.0.0.77:8800"
    )


def test_setup_hands_over_to_start_and_never_mentions_docker_compose(
    tmp_path, monkeypatch
):
    result = _setup(tmp_path, monkeypatch, "--with-alerts")
    assert result.exit_code == 0, result.output
    assert "arcsecond start" in result.output
    assert "arcsecond restart alerts" in result.output
    assert "docker compose" not in result.output


# --- the installation's own Tomorrow.io key ------------------------------------


def test_setup_writes_an_empty_forecast_key_with_its_explanation(tmp_path, monkeypatch):
    result = _setup(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    env_contents = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TOMORROW_IO_API_KEY=\n" in env_contents
    assert "tomorrow.io/weather-api" in env_contents
    assert "No Tomorrow.io key yet" in result.output


def test_setup_tomorrow_io_key_flag_fills_it_in_and_drops_the_next_step(
    tmp_path, monkeypatch
):
    result = _setup(tmp_path, monkeypatch, "--tomorrow-io-key", "abc123")
    assert result.exit_code == 0, result.output
    env_contents = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TOMORROW_IO_API_KEY=abc123\n" in env_contents
    assert env_contents.count("TOMORROW_IO_API_KEY=") == 1
    assert "No Tomorrow.io key yet" not in result.output


def test_an_existing_env_gets_the_forecast_key_line_once(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    env_path = tmp_path / ".env"
    lines = [
        line
        for line in env_path.read_text(encoding="utf-8").splitlines()
        if "TOMORROW_IO_API_KEY" not in line and "Tomorrow.io" not in line
    ]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _setup(tmp_path, monkeypatch)
    _setup(tmp_path, monkeypatch)
    env_contents = env_path.read_text(encoding="utf-8")
    assert env_contents.count("TOMORROW_IO_API_KEY=") == 1
    assert env_contents.count(forecast.ENV_COMMENT) == 1
