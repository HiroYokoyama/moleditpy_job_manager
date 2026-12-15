"""Shared test setup.

Two things have to happen before any ``job_manager`` import:

1. Point the plugin's data directory, and the home directory itself, at a
   throwaway location. Without it the suite would read and write the
   developer's real ``~/.moleditpy/job_manager/jobs.json``.
2. Make Qt headless and create the single QApplication that must outlive every
   test -- when PySide6 is installed at all. CI installs only pytest, so the Qt
   test modules skip themselves there.
"""

import os
import shutil
import tempfile
import sys
import traceback

import pytest

# Python falls back to os.getcwd() when TMP/TEMP/TMPDIR are all unset, and the
# working directory of a test run is the repository. Every mkdtemp() in the
# suite then landed in the source tree -- which is why .gitignore carries a
# rule per test-module prefix. Pinned once here so a shell without a temp
# directory cannot scatter a run across the checkout.
if os.path.abspath(tempfile.gettempdir()) == os.path.abspath(os.getcwd()):
    tempfile.tempdir = os.path.abspath(
        os.environ.get("RUNNER_TEMP") or os.path.expanduser("~/.cache/moleditpy_job_manager_tests")
    )
    os.makedirs(tempfile.tempdir, exist_ok=True)

# Many tests mkdtemp() without removing it, and the shells they start mktemp
# on their own; a run left a few hundred entries in the system temp directory.
# Everything a run creates -- in this process and in the processes it starts --
# goes under one directory that is removed when the session ends.
# realpath turns the runner's 8.3 short name (RUNNER~1) into the long one,
# so a path under the fake home has no "~" the tilde tests would mistake.
_SESSION_TMP = os.path.realpath(tempfile.mkdtemp(prefix="moleditpy_job_manager_tests_"))
tempfile.tempdir = _SESSION_TMP
for _name in ("TMP", "TEMP", "TMPDIR"):
    os.environ[_name] = _SESSION_TMP

# Git for Windows' /etc/profile.d/aliases.sh probes for winpty programs, a
# subshell each, whenever TERM is xterm*. Every bash -lc a test starts paid
# that -- about 90 ms of a 380 ms login, on every poll.
os.environ["TERM"] = "dumb"

os.environ["MOLEDITPY_JOB_MANAGER_DIR"] = tempfile.mkdtemp(prefix="data_")

# A local host's default remote_root is ~/moleditpy_jobs, and a test that
# submitted to one without overriding it put a job directory and a live helper
# runner into the developer's real home. The shells and PowerShell a test
# starts inherit this too. XDG_* would otherwise still name the real home.
_SESSION_HOME = tempfile.mkdtemp(prefix="home_")
for _name in ("HOME", "USERPROFILE"):
    os.environ[_name] = _SESSION_HOME
for _name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
    os.environ.pop(_name, None)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
except ImportError:  # pragma: no cover - PySide6-less environments (CI)
    QApplication = None

if QApplication is not None:
    _app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def finish_deferred_qt_cleanup():
    yield
    if QApplication is not None:
        from PySide6.QtCore import QCoreApplication, QEvent

        # deleteLater() needs an event-loop turn. Most tests do not exec(),
        # and processEvents() alone does not flush DeferredDelete events.
        # Honor each test's cleanup before the next test dispatches callbacks.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def pytest_sessionstart(session):
    if not os.environ.get("JOB_MANAGER_QT_DIAGNOSTICS") or QApplication is None:
        return
    import faulthandler
    from PySide6.QtCore import qInstallMessageHandler

    worker = os.environ.get("PYTEST_XDIST_WORKER", "controller")
    diagnostic = open(f"qt-diagnostics-{worker}.txt", "a", encoding="utf-8", buffering=1)
    faulthandler.enable(diagnostic, all_threads=True)
    previous_exception = sys.excepthook

    def exception(kind, value, tb):
        traceback.print_exception(kind, value, tb, file=diagnostic)
        previous_exception(kind, value, tb)

    def message(kind, context, text):
        print(kind, text, file=diagnostic)
        if previous_message is not None:
            previous_message(kind, context, text)
        else:
            print(text, file=sys.__stderr__)

    sys.excepthook = exception
    previous_message = qInstallMessageHandler(message)


def pytest_sessionfinish(session, exitstatus):
    # A runner a test detached may still hold a file; what it holds is left.
    shutil.rmtree(_SESSION_TMP, ignore_errors=True)
