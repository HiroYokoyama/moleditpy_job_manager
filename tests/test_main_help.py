"""``--help`` prints usage instead of opening a window."""

import sys

import pytest

pytest.importorskip("PySide6")

from job_manager import __main__ as entry  # noqa: E402


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_prints_usage_and_opens_nothing(monkeypatch, capsys, flag):
    def no_instance(*args, **kwargs):
        raise AssertionError("help must not claim or signal an instance")

    monkeypatch.setattr(entry.instances, "claim_or_defer", no_instance)
    monkeypatch.setattr(entry.instances, "claim_for_tray", no_instance)
    monkeypatch.setattr(entry, "_run", no_instance)
    monkeypatch.setattr(sys, "argv", ["__main__.py", "-m", flag])
    assert entry.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: moleditpy-job-manager")
    assert "moleditpy -r job_manager" in out
    out.encode("ascii")


# --- the script command line through the same entry point ------------------


def no_window(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a command must not claim an instance or open a window")

    monkeypatch.setattr(entry.instances, "claim_or_defer", refuse)
    monkeypatch.setattr(entry.instances, "claim_for_tray", refuse)
    monkeypatch.setattr(entry, "_run", refuse)


@pytest.mark.parametrize(
    "argv",
    [
        ["submit", "h2o.inp", "--host", "box", "--command", "x"],
        ["wait", "JOB"],
        ["hosts"],
        ["--json", "jobs"],
        ["--url", "http://127.0.0.1:1", "ping"],
        ["--token=abc", "ping"],
    ],
)
def test_a_command_goes_to_the_api_client(monkeypatch, argv):
    from job_manager import api_client

    no_window(monkeypatch)
    seen = {}

    def fake(args, prog="moleditpy-job"):
        seen.update(args=list(args), prog=prog)
        return 7

    monkeypatch.setattr(api_client, "main", fake)
    monkeypatch.setattr(sys, "argv", ["__main__.py", *argv])
    assert entry.main() == 7  # its exit status, unchanged
    assert seen == {"args": argv, "prog": "moleditpy-job-manager"}


def test_window_flags_never_mean_a_command():
    commands = set(entry.cli_commands())
    assert {"submit", "wait", "download", "hosts", "ping"} <= commands
    gui = (
        set(entry.HOST_MONITOR_FLAGS)
        | set(entry.HELP_FLAGS)
        | {"--tray"}
        | set(entry.TRAY_VALUE_OPTIONS)
    )
    assert not commands & gui
    for flags in (["-m"], ["--hosts"], ["host-monitor"], ["--host-monitor"], ["--tray"], []):
        assert not entry.is_cli(flags)


def test_a_command_help_is_the_command_lines(monkeypatch, capsys):
    no_window(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["__main__.py", "submit", "--help"])
    with pytest.raises(SystemExit) as raised:
        entry.main()
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith("usage: moleditpy-job-manager submit")


def test_started_as_a_plugin_help_names_the_plugin_command(monkeypatch, capsys):
    no_window(monkeypatch)
    monkeypatch.setitem(sys.modules, "moleditpy.plugins.plugin_runner", object())
    monkeypatch.setattr(sys, "argv", ["job_manager", "--help"])
    assert entry.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: moleditpy -r job_manager [--host-monitor]")
    assert "moleditpy -r job_manager COMMAND" in out and "submit" in out
    monkeypatch.setattr(sys, "argv", ["job_manager", "wait", "--help"])
    with pytest.raises(SystemExit):
        entry.main()
    assert capsys.readouterr().out.startswith("usage: moleditpy -r job_manager wait")


def test_the_api_client_alone_keeps_its_installed_name(capsys):
    from job_manager import api_client

    with pytest.raises(SystemExit):
        api_client.main(["--help"])
    assert capsys.readouterr().out.startswith("usage: moleditpy-job ")


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "a90d42a5bbf9"],
        ["--unknown"],
        ["--host-monitor", "--extra"],
        ["--tray", "--bogus"],
        ["--tray", "--after-pid"],
        ["--tray", "--relaunch"],
        ["--tray", "--view-state"],
    ],
)
def test_unknown_or_malformed_args_fail_without_claiming_instance(monkeypatch, capsys, argv):
    no_window(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["__main__.py", *argv])
    with pytest.raises(SystemExit) as raised:
        entry.main()
    assert raised.value.code == 2
    assert capsys.readouterr().err


def test_job_subcommand_help_prints_job_usage(monkeypatch, capsys):
    no_window(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["__main__.py", "job", "--help"])
    with pytest.raises(SystemExit) as raised:
        entry.main()
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith("usage: moleditpy-job-manager job")


def test_top_level_help_flag_alone_prints_usage(monkeypatch, capsys):
    no_window(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["__main__.py", "--help"])
    assert entry.main() == 0
    assert capsys.readouterr().out.startswith("usage: moleditpy-job-manager")


@pytest.mark.parametrize(
    ("argv", "expected_action", "expected_host_view"),
    [
        ([], entry.instances.ACTION_SHOW_MONITOR, False),
        (["--host-monitor"], entry.instances.ACTION_SHOW_HOST_MONITOR, True),
        (["-m"], entry.instances.ACTION_SHOW_HOST_MONITOR, True),
    ],
)
def test_valid_gui_launch_claims_instance_and_runs_monitor(
    monkeypatch, argv, expected_action, expected_host_view
):
    seen = {}

    class FakeLock:
        def __init__(self):
            self.released = False

        def release(self):
            self.released = True

    lock = FakeLock()

    def fake_claim_or_defer(data_dir, action):
        seen["claim_action"] = action
        return lock, None

    def refuse_tray(*args, **kwargs):
        raise AssertionError("GUI launch must not call claim_for_tray")

    def fake_run(args, data_dir, tray_mode, host_view, after_pid):
        seen["run"] = (list(args), tray_mode, host_view, after_pid)
        return 0

    monkeypatch.setattr(entry.instances, "claim_or_defer", fake_claim_or_defer)
    monkeypatch.setattr(entry.instances, "claim_for_tray", refuse_tray)
    monkeypatch.setattr(entry, "_run", fake_run)
    monkeypatch.setattr(sys, "argv", ["__main__.py", *argv])

    assert entry.main() == 0
    assert seen["claim_action"] == expected_action
    assert seen["run"] == (argv, False, expected_host_view, 0)
    assert lock.released


def test_valid_tray_launch_claims_tray_and_runs(monkeypatch):
    argv = ["--tray", "--relaunch", "[]", "--after-pid", "123", "--view-state", "{}"]
    seen = {}

    class FakeLock:
        def __init__(self):
            self.released = False

        def release(self):
            self.released = True

    lock = FakeLock()

    def refuse_gui(*args, **kwargs):
        raise AssertionError("tray launch must not call claim_or_defer")

    def fake_claim_for_tray(data_dir, after_pid):
        seen["after_pid"] = after_pid
        return lock

    def fake_run(args, data_dir, tray_mode, host_view, after_pid):
        seen["run"] = (list(args), tray_mode, host_view, after_pid)
        return 0

    monkeypatch.setattr(entry.instances, "claim_or_defer", refuse_gui)
    monkeypatch.setattr(entry.instances, "claim_for_tray", fake_claim_for_tray)
    monkeypatch.setattr(entry, "_run", fake_run)
    monkeypatch.setattr(sys, "argv", ["__main__.py", *argv])

    assert entry.main() == 0
    assert seen["after_pid"] == 123
    assert seen["run"] == (argv, True, False, 123)
    assert lock.released
