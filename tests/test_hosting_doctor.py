"""`arcsecond doctor`: the parsers, the verdicts, and the command."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from arcsecond.errors import ArcsecondError
from arcsecond.hosting import doctor as check
from arcsecond.hosting import local, stack

# --- parsers ----------------------------------------------------------------

NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:5555           0.0.0.0:0              LISTENING       4711
  TCP    127.0.0.1:8800         0.0.0.0:0              LISTENING       4712
  TCP    192.168.1.42:49700     52.1.2.3:443           ESTABLISHED     1000
  TCP    [::]:5555              [::]:0                 LISTENING       4711
  UDP    0.0.0.0:5353           *:*                                    900
"""

LSOF = """COMMAND     PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME
com.docke  1234 user   99u  IPv6 0x1     0t0  TCP *:5555 (LISTEN)
com.docke  1234 user  100u  IPv6 0x2     0t0  TCP *:8800 (LISTEN)
postgres   2222 user    7u  IPv4 0x3     0t0  TCP 127.0.0.1:5432 (LISTEN)
"""

SS = """State  Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
LISTEN 0      4096         0.0.0.0:5555       0.0.0.0:*
LISTEN 0      4096       127.0.0.1:8800       0.0.0.0:*
LISTEN 0      4096            [::]:22            [::]:*
"""


def test_netstat_windows_keeps_only_listening_tcp():
    assert check.parse_netstat_windows(NETSTAT) == [
        ("0.0.0.0", 5555),
        ("127.0.0.1", 8800),
        ("[::]", 5555),
    ]


def test_lsof_and_ss_are_parsed():
    assert check.parse_lsof(LSOF) == [("*", 5555), ("*", 8800), ("127.0.0.1", 5432)]
    assert check.parse_ss(SS) == [("0.0.0.0", 5555), ("127.0.0.1", 8800), ("[::]", 22)]


def test_bind_classification():
    for host in ("0.0.0.0", "*", "[::]", "::"):
        assert check.bound_everywhere(host)
    for host in ("127.0.0.1", "[::1]", "localhost"):
        assert check.bound_to_loopback(host) and not check.bound_everywhere(host)


def test_powershell_json_one_or_many_or_none():
    assert check.parse_powershell_json("") == []
    assert check.parse_powershell_json('{"a": 1}') == [{"a": 1}]
    assert check.parse_powershell_json('[{"a": 1}, {"a": 2}]') == [{"a": 1}, {"a": 2}]
    assert check.parse_powershell_json("garbage") == []


def test_firewall_verdicts():
    assert check.firewall_verdict([]) == (check.FAIL, "no inbound rule allows TCP 5555")
    status, detail = check.firewall_verdict(
        [{"DisplayName": "Arcsecond", "Enabled": 1, "Profile": "Private"}]
    )
    assert status == check.OK and "Arcsecond" in detail
    status, _ = check.firewall_verdict(
        [{"DisplayName": "x", "Enabled": "True", "Profile": "Any"}]
    )
    assert status == check.OK
    status, detail = check.firewall_verdict(
        [{"DisplayName": "x", "Enabled": 2, "Profile": "Private"}]
    )
    assert status == check.FAIL and "none enabled" in detail
    status, _ = check.firewall_verdict(
        [{"DisplayName": "x", "Enabled": 1, "Profile": "Public"}]
    )
    assert status == check.FAIL


def test_network_profile_verdicts():
    assert check.network_profile_verdict([])[0] == check.WARN
    assert (
        check.network_profile_verdict([{"Name": "Home", "NetworkCategory": 1}])[0]
        == check.OK
    )
    status, detail = check.network_profile_verdict(
        [{"Name": "Observatory", "NetworkCategory": 0}]
    )
    assert status == check.FAIL and "Observatory" in detail
    assert (
        check.network_profile_verdict([{"Name": "x", "NetworkCategory": "Public"}])[0]
        == check.FAIL
    )


# --- a fake machine -------------------------------------------------------------


class FakeHost(check.Host):
    def __init__(
        self,
        platform="darwin",
        sockets=None,
        lan="10.0.0.77",
        http=None,
        admin=False,
        powershell=None,
        outbound=None,
        free=500e9,
        inspect=None,
    ):
        self.platform = platform
        self._sockets = sockets
        self._lan = lan
        self._http = http or {}
        self._admin = admin
        self._powershell = powershell or {}
        self.powershell_calls = []
        self.outbound = outbound or []
        self.free = free
        self.inspect = inspect

    def outbound_findings(self):
        return list(self.outbound)

    def free_bytes(self, path):
        return self.free

    def host_name(self):
        return "dome-pc.observatory.example"

    def run(self, cmd, timeout=10.0):
        if cmd[:2] == ["docker", "inspect"] and self.inspect is not None:
            return SimpleNamespace(returncode=0, stdout=self.inspect)
        return None

    def listening_sockets(self):
        return self._sockets

    def lan_ipv4(self):
        return self._lan

    def http_ok(self, url):
        return self._http.get(url)

    def is_admin(self):
        return self._admin

    def powershell(self, script):
        self.powershell_calls.append(script)
        for needle, answer in self._powershell.items():
            if needle in script:
                return answer
        return None


@pytest.fixture
def install(tmp_path, monkeypatch):
    keys = (
        "\n".join(
            f"{k}=value"
            for k in local.REQUIRED_ENV_PROVIDERS
            if k != local.FRONTEND_HOST_ENV_KEY
        )
        + "\nHOSTED_FRONTEND_HOST=10.0.0.77:5555\n"
    )
    (tmp_path / ".env").write_text(keys)
    version = local._compose_version(local.packaged_compose_text())
    (tmp_path / "docker-compose.yml").write_text(
        f"# Version {version}\nservices: {{}}\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stack, "ensure_docker", lambda: "2.29")
    monkeypatch.setattr(
        stack,
        "services_status",
        lambda install: [
            {"Service": "backend", "State": "running", "Health": "healthy"},
            {"Service": "web", "State": "running", "Health": ""},
        ],
    )
    from arcsecond.imagesources import autostart
    from arcsecond.imagesources import commands as cameras
    from arcsecond.imagesources import store

    monkeypatch.setattr(store, "all_cameras", lambda: [])
    monkeypatch.setattr(cameras, "_running_proxy_port", lambda: None)
    monkeypatch.setattr(autostart, "is_enabled", lambda: False)
    return stack.InstallDir(tmp_path)


HEALTHY = {"http://localhost:8800/healthcheck/": 200, "http://localhost:5555/": 200}
OPEN = [("*", 5555), ("*", 8800)]


def _by_key(findings):
    return {f.key: f for f in findings}


def test_a_healthy_reachable_install_has_no_failure(install):
    findings = _by_key(check.run_checks(install, FakeHost(sockets=OPEN, http=HEALTHY)))
    assert not [k for k, f in findings.items() if f.status == check.FAIL]
    assert findings["ports.5555"].status == check.OK
    assert findings["answers.api"].status == check.OK
    assert findings["lan.host"].status == check.OK
    assert findings["lan.host"].detail == "http://10.0.0.77:5555"


def test_a_loopback_bound_port_is_the_failure_it_is(install):
    host = FakeHost(sockets=[("127.0.0.1", 5555), ("*", 8800)], http=HEALTHY)
    findings = _by_key(check.run_checks(install, host))
    assert findings["ports.5555"].status == check.FAIL
    assert "this machine alone" in findings["ports.5555"].detail


def test_the_api_port_belongs_to_this_machine(install):
    """Since compose 7.4 the API is published on the loopback: that is the
    packaged state, not a fault. Only the web interface must face the network."""
    host = FakeHost(sockets=[("*", 5555), ("127.0.0.1", 8800)], http=HEALTHY)
    findings = _by_key(check.run_checks(install, host))
    assert findings["ports.8800"].status == check.OK
    assert "this machine only" in findings["ports.8800"].detail


def test_an_api_port_open_to_the_network_is_worth_a_word(install):
    """An install whose compose file predates 7.4, or was edited: it works,
    and it leaves a door open that nothing needs."""
    host = FakeHost(sockets=[("*", 5555), ("*", 8800)], http=HEALTHY)
    findings = _by_key(check.run_checks(install, host))
    assert findings["ports.8800"].status == check.WARN
    assert "arcsecond update" in findings["ports.8800"].fix


def test_nothing_listening_is_a_failure_only_when_containers_run(install, monkeypatch):
    findings = _by_key(check.run_checks(install, FakeHost(sockets=[], http={})))
    assert findings["ports.5555"].status == check.FAIL
    monkeypatch.setattr(stack, "services_status", lambda install: [])
    findings = _by_key(check.run_checks(install, FakeHost(sockets=[], http={})))
    assert (
        findings["containers"].status == check.FAIL
        and findings["containers"].fix == "arcsecond start"
    )
    assert findings["ports.5555"].status == check.WARN
    assert "answers.api" not in findings


def test_an_undeclared_lan_host_says_what_it_costs_and_how_to_fix_it(install):
    (install.path / ".env").write_text(
        "\n".join(
            f"{k}=value"
            for k in local.REQUIRED_ENV_PROVIDERS
            if k != local.FRONTEND_HOST_ENV_KEY
        )
        + "\nHOSTED_FRONTEND_HOST=\n"
    )
    finding = check.check_lan_host(install, FakeHost(lan="192.168.1.42"))
    assert finding.status == check.WARN
    assert "localhost" in finding.detail
    assert "arcsecond setup --lan-host 192.168.1.42" in finding.fix


def test_a_lan_host_that_no_longer_matches_the_machine_is_flagged(install):
    finding = check.check_lan_host(install, FakeHost(lan="10.0.0.99"))
    assert finding.status == check.WARN
    assert "10.0.0.99" in finding.detail and "reboot" in finding.detail


def test_a_named_lan_host_is_not_compared_to_the_ip(install):
    (install.path / ".env").write_text("HOSTED_FRONTEND_HOST=arcsecond.local:5555\n")
    assert check.check_lan_host(install, FakeHost(lan="10.0.0.99")).status == check.OK


def test_env_file_checks(install):
    (install.path / ".env").write_text("SECRET_KEY=abc$def\nPOSTGRES_USER=x\n")
    findings = _by_key(check.check_env_file(install))
    assert (
        findings["env.keys"].status == check.WARN
        and "AUTH_JWT_SIGNING_KEY" in findings["env.keys"].detail
    )
    assert (
        findings["env.secrets"].status == check.WARN
        and "SECRET_KEY" in findings["env.secrets"].detail
    )


def test_the_retired_agent_key_is_neither_required_nor_checked(install):
    """AGENT_JWT_SIGNING_KEY is read by no backend since 7.7. An install
    without it is complete; one that still holds it, '$' and all, is fine."""
    env = install.path / ".env"
    assert "AGENT_JWT_SIGNING_KEY" not in env.read_text()
    findings = _by_key(check.check_env_file(install))
    assert findings["env.keys"].status == check.OK
    assert "env.secrets" not in findings

    env.write_text(env.read_text() + "AGENT_JWT_SIGNING_KEY=old$key\n")
    findings = _by_key(check.check_env_file(install))
    assert findings["env.keys"].status == check.OK
    assert "env.secrets" not in findings


def test_docker_unavailable_stops_the_container_checks(install, monkeypatch):
    def down():
        raise ArcsecondError(stack.DOCKER_NOT_RUNNING)

    monkeypatch.setattr(stack, "ensure_docker", down)
    findings = _by_key(check.run_checks(install, FakeHost(sockets=[], http={})))
    assert findings["docker"].status == check.FAIL
    assert "Docker Desktop" in (findings["docker"].fix or "")
    assert not any(k.startswith("containers") for k in findings)


def test_an_outdated_template_points_at_update(install):
    (install.path / "docker-compose.yml").write_text("# Version 1.0\nservices: {}\n")
    assert check.check_template(install).fix == "arcsecond update"


# --- windows --------------------------------------------------------------------

PS_PUBLIC = json.dumps(
    {"Name": "Observatory WiFi", "InterfaceAlias": "Wi-Fi", "NetworkCategory": 0}
)
PS_PRIVATE = json.dumps(
    {"Name": "Home", "InterfaceAlias": "Wi-Fi", "NetworkCategory": 1}
)
PS_RULE = json.dumps(
    {"DisplayName": "Arcsecond.local (TCP 5555)", "Enabled": 1, "Profile": "Private"}
)


def test_windows_profile_and_firewall_are_read_not_probed(install):
    host = FakeHost(
        platform="win32",
        sockets=OPEN,
        http=HEALTHY,
        powershell={
            "Get-NetConnectionProfile": PS_PUBLIC,
            "Get-NetFirewallPortFilter": "",
        },
    )
    findings = _by_key(check.run_checks(install, host))
    assert (
        findings["windows.profile"].status == check.FAIL
        and "Observatory WiFi" in findings["windows.profile"].detail
    )
    assert "Private" in findings["windows.profile"].fix
    assert findings["windows.firewall"].status == check.FAIL
    assert check.FIREWALL_FIX in findings["windows.firewall"].fix
    assert "cannot test its own firewall" in findings["windows.firewall"].data["note"]
    assert "windows.firewall.fix" not in findings  # no --fix asked


def test_windows_all_green(install):
    host = FakeHost(
        platform="win32",
        sockets=OPEN,
        http=HEALTHY,
        powershell={
            "Get-NetConnectionProfile": PS_PRIVATE,
            "Get-NetFirewallPortFilter": PS_RULE,
        },
    )
    findings = _by_key(check.run_checks(install, host))
    assert findings["windows.profile"].status == check.OK
    assert findings["windows.firewall"].status == check.OK


def test_fix_prints_the_command_without_admin_and_runs_it_with(install):
    host = FakeHost(
        platform="win32",
        sockets=OPEN,
        http=HEALTHY,
        admin=False,
        powershell={
            "Get-NetConnectionProfile": PS_PRIVATE,
            "Get-NetFirewallPortFilter": "",
        },
    )
    findings = _by_key(check.run_checks(install, host, fix=True))
    assert findings["windows.firewall.fix"].status == check.SKIP
    assert not any("New-NetFirewallRule" in s for s in host.powershell_calls)

    host = FakeHost(
        platform="win32",
        sockets=OPEN,
        http=HEALTHY,
        admin=True,
        powershell={
            "Get-NetConnectionProfile": PS_PRIVATE,
            "Get-NetFirewallPortFilter": "",
            "New-NetFirewallRule": "ok",
        },
    )
    findings = _by_key(check.run_checks(install, host, fix=True))
    assert findings["windows.firewall.fix"].status == check.OK
    assert any("New-NetFirewallRule" in s for s in host.powershell_calls)


def test_no_windows_checks_elsewhere(install):
    findings = _by_key(
        check.run_checks(
            install, FakeHost(platform="linux", sockets=OPEN, http=HEALTHY)
        )
    )
    assert not any(k.startswith("windows") for k in findings)


def test_the_network_profile_is_never_changed_by_fix(install):
    host = FakeHost(
        platform="win32",
        sockets=OPEN,
        http=HEALTHY,
        admin=True,
        powershell={
            "Get-NetConnectionProfile": PS_PUBLIC,
            "Get-NetFirewallPortFilter": PS_RULE,
        },
    )
    check.run_checks(install, host, fix=True)
    assert not any("Set-NetConnectionProfile" in s for s in host.powershell_calls)


# --- the proxy --------------------------------------------------------------------


def test_env_var_camera_passwords_are_flagged_when_autostart_is_on(
    install, monkeypatch
):
    from arcsecond.imagesources import autostart
    from arcsecond.imagesources import commands as cameras
    from arcsecond.imagesources import store
    from arcsecond.imagesources.store import Camera

    monkeypatch.setattr(
        store,
        "all_cameras",
        lambda: [
            Camera(id="dome", kind="net", url="rtsp://u:${CAM_PW}@cam/s"),
            Camera(id="sky", kind="allsky", path="/x.jpg"),
        ],
    )
    monkeypatch.setattr(cameras, "_running_proxy_port", lambda: 8765)
    monkeypatch.setattr(autostart, "is_enabled", lambda: True)
    findings = _by_key(check.check_proxy())
    assert (
        findings["proxy"].status == check.OK
        and "starts at login" in findings["proxy"].detail
    )
    assert (
        findings["proxy.passwords"].status == check.WARN
        and "dome" in findings["proxy.passwords"].detail
    )

    monkeypatch.setattr(autostart, "is_enabled", lambda: False)
    assert "proxy.passwords" not in _by_key(check.check_proxy())


# --- the command ----------------------------------------------------------------------


def test_the_command_prints_marks_remedies_and_the_lan_url(install, monkeypatch):
    monkeypatch.setattr(
        check,
        "Host",
        lambda: FakeHost(sockets=[("127.0.0.1", 5555), ("*", 8800)], http=HEALTHY),
    )
    result = CliRunner().invoke(check.doctor_cmd)
    assert result.exit_code == 2, result.output
    assert "✗" in result.output and "→" in result.output
    assert "problem(s)" in result.output
    assert "http://10.0.0.77:5555" in result.output


def test_the_command_exits_zero_when_nothing_fails(install, monkeypatch):
    monkeypatch.setattr(check, "Host", lambda: FakeHost(sockets=OPEN, http=HEALTHY))
    result = CliRunner().invoke(check.doctor_cmd)
    assert result.exit_code == 0, result.output


def test_json_output_is_structured(install, monkeypatch):
    monkeypatch.setattr(check, "Host", lambda: FakeHost(sockets=OPEN, http=HEALTHY))
    result = CliRunner().invoke(check.doctor_cmd, ["--json"])
    payload = json.loads(result.output)
    assert payload["installation"] == str(install.path)
    assert payload["platform"] == "darwin"
    keys = {f["key"] for f in payload["findings"]}
    assert {"docker", "template", "lan.host", "ports.5555", "api"} <= keys
    assert all(
        {"key", "label", "status", "detail", "fix", "data"} <= set(f)
        for f in payload["findings"]
    )


def test_check_is_mounted():
    from arcsecond import cli

    assert "check" in cli.main.commands


# --- looking outward --------------------------------------------------------------------


def _net(ident, status, need="recommended", without="No catalogue."):
    return check.Finding(
        f"net.{ident}",
        f"{ident}.example :443",
        status,
        "detail",
        fix="Please allow outbound connections …" if status != check.OK else None,
        data={
            "manifest": ident,
            "need": need,
            "without_it": without,
            "reachable": status == check.OK,
        },
    )


def test_the_report_opens_with_the_promise_and_names_each_manifest_entry(
    install, monkeypatch
):
    host = FakeHost(
        sockets=[("*", 5555), ("127.0.0.1", 8800)],
        http=HEALTHY,
        outbound=[_net("licensing", check.OK)],
    )
    monkeypatch.setattr(check, "Host", lambda: host)
    result = CliRunner().invoke(check.doctor_cmd)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == check.PROMISE
    assert "Outside destinations:" in result.output and "[licensing]" in result.output


def test_exit_codes_tell_required_from_optional(install):
    ok = [_net("licensing", check.OK)]
    optional_out = ok + [_net("catalogue", check.WARN)]
    required_out = [_net("licensing", check.FAIL, need="required")]
    local_warning = ok + [check.Finding("ports.8800", "Port 8800", check.WARN, "open")]
    assert check.exit_code(ok) == 0
    assert check.exit_code(optional_out) == 1
    assert check.exit_code(required_out) == 2
    # A warning about this machine is advice, not an unreachable destination.
    assert check.exit_code(local_warning) == 0


def test_with_no_way_out_the_report_says_what_the_installation_does_without(
    install, monkeypatch
):
    out = [
        _net(
            "licensing",
            check.FAIL,
            need="required",
            without="A new installation cannot be activated.",
        ),
        _net("catalogue", check.WARN, without="No exoplanet or transit data."),
    ]
    monkeypatch.setattr(
        check, "Host", lambda: FakeHost(sockets=OPEN, http=HEALTHY, outbound=out)
    )
    result = CliRunner().invoke(check.doctor_cmd)
    assert result.exit_code == 2
    assert "does without:" in result.output
    assert "A new installation cannot be activated." in result.output
    assert "No exoplanet or transit data." in result.output


def test_local_only_never_looks_outward(install, monkeypatch):
    host = FakeHost(sockets=OPEN, http=HEALTHY)
    host.outbound_findings = lambda: pytest.fail("looked outward")
    monkeypatch.setattr(check, "Host", lambda: host)
    result = CliRunner().invoke(check.doctor_cmd, ["--local-only"])
    assert result.exit_code == 0, result.output
    assert "Outside destinations" not in result.output


def test_the_report_file_leaves_the_local_network_out(install, monkeypatch, tmp_path):
    monkeypatch.setattr(
        check,
        "Host",
        lambda: FakeHost(
            sockets=OPEN, http=HEALTHY, outbound=[_net("licensing", check.OK)]
        ),
    )
    folder = tmp_path / "reports"
    result = CliRunner().invoke(check.doctor_cmd, ["--report", str(folder)])
    assert result.exit_code == 0, result.output
    (written,) = folder.glob("arcsecond-doctor-*.txt")
    text = written.read_text()
    assert text.startswith("Arcsecond.local doctor report, ")
    assert check.PROMISE in text and "--- machine-readable ---" in text
    assert "10.0.0.77" not in text and "<local address>" in text
    assert str(install.path) not in text
    assert "\x1b[" not in text  # no terminal colours in a file
    json.loads(
        text.split("--- machine-readable ---\n", 1)[1]
    )  # the second half is JSON


def test_show_local_keeps_them(install, monkeypatch, tmp_path):
    monkeypatch.setattr(check, "Host", lambda: FakeHost(sockets=OPEN, http=HEALTHY))
    result = CliRunner().invoke(
        check.doctor_cmd, ["--report", str(tmp_path), "--show-local"]
    )
    assert result.exit_code == 0, result.output
    (written,) = tmp_path.glob("arcsecond-doctor-*.txt")
    assert "10.0.0.77" in written.read_text()


def test_redaction_takes_private_addresses_and_the_machine_name_only():
    text = "dome-pc at 192.168.1.42, gateway 10.0.0.1, 172.20.3.4; licensing at 52.1.2.3, DOME-PC.observatory.example"
    out = check.redact_local(text, "dome-pc.observatory.example")
    assert (
        "192.168.1.42" not in out and "10.0.0.1" not in out and "172.20.3.4" not in out
    )
    assert "52.1.2.3" in out
    assert "dome-pc" not in out.lower()


def test_disk_space_is_measured_where_the_data_is_kept(install):
    (install.path / ".env").write_text(
        (install.path / ".env").read_text() + "SHARED_DATA_PATH=/data\n"
    )
    assert check.check_disk(install, FakeHost(free=500e9)).status == check.OK
    assert check.check_disk(install, FakeHost(free=10e9)).status == check.WARN
    low = check.check_disk(install, FakeHost(free=1e9))
    assert low.status == check.FAIL and "1 GB" in low.detail
    assert check.check_disk(install, FakeHost(free=None)).status == check.SKIP


INSPECT_PACKAGED = (
    "/arcsecond-api|false|null|arcsecond_default|arcsecond\n"
    "/arcsecond-db|false|null|arcsecond_default|\n"
)


def test_container_privileges_are_reported_as_they_are(install, monkeypatch):
    monkeypatch.setattr(
        stack,
        "services_status",
        lambda install: [
            {"Service": "backend", "Name": "arcsecond-api"},
            {"Service": "db", "Name": "arcsecond-db"},
        ],
    )
    packaged = check.check_privileges(install, FakeHost(inspect=INSPECT_PACKAGED))
    assert packaged.status == check.OK and "none privileged" in packaged.detail
    assert packaged.data["run_as_root_inside"] == ["arcsecond-db"]

    edited = INSPECT_PACKAGED.replace(
        "/arcsecond-api|false|null", '/arcsecond-api|true|["NET_ADMIN"]'
    )
    worry = check.check_privileges(install, FakeHost(inspect=edited))
    assert worry.status == check.WARN and "arcsecond-api" in worry.detail


def test_check_still_answers_as_doctor():
    """`check` was this command's name until 4.4; scripts and habits keep working."""
    from arcsecond import cli

    assert cli.main.commands["doctor"].name == "doctor"
    assert cli.main.commands["check"] is cli.main.commands["doctor"]
