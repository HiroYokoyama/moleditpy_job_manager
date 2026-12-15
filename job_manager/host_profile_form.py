"""Host connection and resource fields, separate from persistence and network work."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .models import (
    BACKEND_JOB_SERVER,
    BACKEND_LOCAL,
    BACKEND_OPENSSH,
    BACKEND_PARAMIKO,
    BACKEND_WSL,
    MODE_LANES,
    MODE_RUNNER,
    HostProfile,
)
from .schedulers import available_schedulers
from .store import MAX_POLL_INTERVAL, MIN_POLL_INTERVAL
from .theme import mark_muted
from .window_utils import shell_editor

EQUAL_PATH_TIP = (
    "Set this when the host's filesystem is also reachable from this "
    "machine directly -- a Samba/CIFS share, a mapped drive, an sshfs "
    "or NFS mount -- rooted at the same place as 'Remote root' above.\n\n"
    "With it set, File Browser reads a job's files straight from here "
    "instead of downloading them first: the remote path and this local "
    "one are treated as the same files, just reached two different "
    "ways. Leave it empty if there is no such mirror."
)

KEY_TIP = (
    "An SSH key is usually less work than a password, not more.\n\n"
    "Once, on this machine:\n"
    "    ssh-keygen -t ed25519\n"
    "    ssh-copy-id user@cluster\n\n"
    "After that the OpenSSH backend connects with no prompt, no paramiko, and "
    "nothing kept in memory. Most clusters expect keys anyway, and many refuse "
    "password logins outright."
)


class HostProfileForm(QWidget):
    def __init__(self, callbacks, parent=None):
        super().__init__(parent)
        self._apply_queue_limits = callbacks["_apply_queue_limits"]
        self._detect_resources = callbacks["_detect_resources"]
        self._on_detect_toggled = callbacks["_on_detect_toggled"]
        self._on_pause_toggled = callbacks["_on_pause_toggled"]
        self._suggest_local_scheduler = callbacks["_suggest_local_scheduler"]
        self._update_backend_hint = callbacks["_update_backend_hint"]
        self._update_concurrency_row = callbacks["_update_concurrency_row"]
        right = QVBoxLayout(self)
        right.setContentsMargins(0, 0, 0, 0)
        self.form_box = QGroupBox("Connection")
        form = QFormLayout(self.form_box)
        self.connection_form = form

        self.chk_enabled = QCheckBox("Enabled")
        self.chk_enabled.setChecked(True)
        self.chk_enabled.setToolTip("Off keeps the profile but skips this host everywhere.")

        self.txt_name = QLineEdit()
        self.txt_hostname = QLineEdit()
        self.txt_username = QLineEdit()
        self.spin_port = QSpinBox()
        self.spin_port.setRange(1, 65535)
        self.spin_port.setValue(22)

        self.cmb_backend = QComboBox()
        self.cmb_backend.addItem("OpenSSH (system ssh, keys/agent)", BACKEND_OPENSSH)
        self.cmb_backend.addItem(
            "paramiko (keeps one session; private key, agent or password)", BACKEND_PARAMIKO
        )
        self.cmb_backend.addItem("Job Server (HTTPS)", "job_server")
        self.cmb_backend.addItem("This machine (no SSH)", BACKEND_LOCAL)
        self.cmb_backend.addItem("This machine, inside WSL (no SSH)", BACKEND_WSL)
        self.cmb_backend.currentIndexChanged.connect(self._update_backend_hint)
        self.cmb_backend.currentIndexChanged.connect(self._suggest_local_scheduler)

        # Editable: a distribution installed after this dialog opened can still
        # be typed in, and the list is only a convenience.
        self.cmb_distro = QComboBox()
        self.cmb_distro.setEditable(True)
        self.cmb_distro.setToolTip("Which WSL distribution to run in. Empty means the default one.")

        self.lbl_backend_hint = QLabel("")
        self.lbl_backend_hint.setWordWrap(True)

        self.cmb_scheduler = QComboBox()
        for scheduler in available_schedulers():
            self.cmb_scheduler.addItem(scheduler.label, scheduler.name)
        self.cmb_scheduler.currentIndexChanged.connect(self._update_concurrency_row)
        # Which shell the local backend needs depends on the scheduler, so the
        # hint has to follow it as well as the backend.
        self.cmb_scheduler.currentIndexChanged.connect(self._update_backend_hint)

        key_row = QWidget()
        self.key_row = key_row
        key_layout = QHBoxLayout(key_row)
        key_layout.setContentsMargins(0, 0, 0, 0)
        self.txt_key = QLineEdit()
        self.txt_key.setPlaceholderText("optional - leave empty to use the agent / ssh_config")
        browse = QPushButton("...")
        browse.setMaximumWidth(32)
        browse.clicked.connect(self._browse_key)
        key_layout.addWidget(self.txt_key)
        key_layout.addWidget(browse)

        self.txt_jump = QLineEdit()
        self.txt_jump.setPlaceholderText("user@bastion (ProxyJump), optional")
        self.txt_remote_root = QLineEdit()

        equal_path_row = QWidget()
        self.equal_path_row = equal_path_row
        equal_path_layout = QHBoxLayout(equal_path_row)
        equal_path_layout.setContentsMargins(0, 0, 0, 0)
        self.txt_equal_path = QLineEdit()
        self.txt_equal_path.setPlaceholderText(
            "optional - e.g. \\\\server\\share or /mnt/cluster, mirroring Remote root"
        )
        self.txt_equal_path.setToolTip(EQUAL_PATH_TIP)
        equal_path_browse = QPushButton("...")
        equal_path_browse.setMaximumWidth(32)
        equal_path_browse.setToolTip(EQUAL_PATH_TIP)
        equal_path_browse.clicked.connect(self._browse_equal_path)
        equal_path_layout.addWidget(self.txt_equal_path)
        equal_path_layout.addWidget(equal_path_browse)

        self.spin_max_concurrent = QSpinBox()
        self.spin_max_concurrent.setRange(0, 64)
        self.spin_max_concurrent.setSpecialValueText("no limit")
        self.spin_max_concurrent.setToolTip(
            "Run at most this many jobs here at once. 0 means no limit."
        )

        form.addRow("", self.chk_enabled)
        form.addRow("Display name", self.txt_name)
        # The backend decides which of the rows below apply, so it comes first.
        form.addRow("Backend", self.cmb_backend)
        form.addRow("", self.lbl_backend_hint)
        self.row_distro_label = QLabel("WSL distribution")
        form.addRow(self.row_distro_label, self.cmb_distro)
        form.addRow("Hostname", self.txt_hostname)
        form.addRow("Username", self.txt_username)
        form.addRow("Port", self.spin_port)
        self.txt_server_url = QLineEdit()
        self.txt_server_url.setPlaceholderText("https://compute.example.org")
        self.chk_server_lan_http = QCheckBox("Allow trusted LAN HTTP (unencrypted)")
        self.chk_server_lan_http.setToolTip(
            "Passwords, tokens and job data are readable on the network. "
            "Private IP addresses and .local names only; HTTPS remains recommended."
        )
        self.txt_server_key = QLineEdit()
        self.txt_server_key.setReadOnly(True)
        self.txt_server_key.setEnabled(False)
        self.txt_server_key.setPlaceholderText("Created automatically when you sign in")
        self.txt_server_key.setToolTip(
            "Managed by Sign in to Job Server; no manual path is needed."
        )
        self.txt_server_ca = QLineEdit()
        self.txt_server_ca.setPlaceholderText("Optional CA certificate file")
        self.txt_server_id = QLineEdit()
        self.txt_server_id.setReadOnly(True)
        self.txt_server_id.setEnabled(False)
        form.addRow("Server URL", self.txt_server_url)
        form.addRow("CA certificate path", self.txt_server_ca)
        self.btn_server_sign_in = QPushButton("Sign in to Job Server...")
        font = self.btn_server_sign_in.font()
        font.setBold(True)
        self.btn_server_sign_in.setFont(font)
        self.btn_server_sign_in.setToolTip(
            "Sign in with your username and password. Device credentials are managed automatically."
        )
        self.btn_server_sign_in.clicked.connect(lambda: self._server_sign_in())
        # Signed in, the one thing left to do is sign out: a second "sign in"
        # button beside the first read as a choice between two of the same.
        # A device the server stopped accepting is offered a fresh sign-in
        # when the next sign-in fails, so it needs no button of its own.
        self.btn_server_sign_out = QPushButton("Sign out...")
        self.btn_server_sign_out.setToolTip(
            "Revoke this device on the server and delete its credential. "
            "Sign in again with your username and password to use this host."
        )
        self.btn_server_sign_out.clicked.connect(lambda: self._server_sign_out())
        self.btn_server_trust = QPushButton("Trust local server CA...")
        self.btn_server_trust.clicked.connect(self._server_trust)
        # The order to do them in: reach the server, trust it, then sign in.
        form.addRow("", self.btn_server_trust)
        form.addRow("", self.chk_server_lan_http)
        form.addRow("", self.btn_server_sign_in)
        form.addRow("", self.btn_server_sign_out)
        form.addRow("Device credential path", self.txt_server_key)
        form.addRow("Server identity", self.txt_server_id)
        self.txt_server_id.textChanged.connect(self._update_server_identity_row)
        self.txt_server_key.textChanged.connect(self._update_server_identity_row)
        form.addRow("Private key", key_row)
        form.addRow("Jump host", self.txt_jump)
        form.addRow("Scheduler", self.cmb_scheduler)
        self.cmb_concurrency = QComboBox()
        # The helper first, because it is the default and the better of the two:
        # it is the only one that can schedule on cores and memory at all.
        self.cmb_concurrency.addItem("Queue them with a helper on the host", MODE_RUNNER)
        self.cmb_concurrency.addItem("Chain the jobs together", MODE_LANES)
        self.cmb_concurrency.setToolTip(
            "How that limit is kept: a small queue on the host, or jobs chained together."
        )
        self.cmb_concurrency.currentIndexChanged.connect(self._update_concurrency_row)

        self.chk_detect_resources = QCheckBox("Ask the host instead")
        self.chk_detect_resources.setToolTip(
            "Let the queue read the machine's own cores and memory instead of the fields above."
        )
        self.chk_detect_resources.toggled.connect(self._on_detect_toggled)

        self.spin_runner_cores = QSpinBox()
        self.spin_runner_cores.setRange(1, 4096)
        self.spin_runner_cores.setToolTip(
            "Cores the queue may hand out; a job starts when its CPUs per task are free."
        )

        self.spin_runner_memory = QSpinBox()
        self.spin_runner_memory.setRange(1, 8192)
        self.spin_runner_memory.setSuffix(" GB")
        self.spin_runner_memory.setToolTip(
            "Memory the queue may hand out in total, so two large jobs never share too little."
        )

        self.spin_runner_gpus = QSpinBox()
        self.spin_runner_gpus.setRange(0, 64)
        self.spin_runner_gpus.setToolTip(
            "NVIDIA GPUs the queue may hand out. A job asking for GPUs waits until that many "
            "are free and is given them as CUDA_VISIBLE_DEVICES. 0 for a host without GPUs."
        )

        form.addRow("Remote root", self.txt_remote_root)
        form.addRow("Equal path (local mirror)", equal_path_row)
        form.addRow("Run at most", self.spin_max_concurrent)
        form.addRow("Queueing", self.cmb_concurrency)
        form.addRow("Cores available", self.spin_runner_cores)
        form.addRow("Memory available", self.spin_runner_memory)
        form.addRow("GPUs available", self.spin_runner_gpus)
        form.addRow("", self.chk_detect_resources)
        right.addWidget(self.form_box)

        self.adv_box = QGroupBox("Advanced")
        adv = QFormLayout(self.adv_box)
        self.adv_form = adv
        self.txt_login = QPlainTextEdit()
        self.txt_login.setPlaceholderText("source /etc/profile\nmodule purge")
        shell_editor(self.txt_login)
        self.txt_options = QPlainTextEdit()
        self.txt_options.setPlaceholderText("StrictHostKeyChecking=yes\nServerAliveInterval=30")
        shell_editor(self.txt_options)
        self.spin_connect_timeout = QSpinBox()
        self.spin_connect_timeout.setRange(5, 300)
        self.spin_connect_timeout.setSuffix(" s")
        self.spin_command_timeout = QSpinBox()
        self.spin_command_timeout.setRange(10, 3600)
        self.spin_command_timeout.setSuffix(" s")
        self.chk_load_profile = QCheckBox("Read the login files first")
        self.chk_load_profile.setToolTip(
            "Read /etc/profile and the ~/.bash files before every command and in the job script."
        )
        adv.addRow("Environment", self.chk_load_profile)
        adv.addRow("Login commands", self.txt_login)
        adv.addRow("ssh -o options", self.txt_options)
        adv.addRow("Connect timeout", self.spin_connect_timeout)
        adv.addRow("Command timeout", self.spin_command_timeout)
        self.txt_submit_options = QLineEdit()
        self.txt_submit_options.setPlaceholderText("e.g. -W group_list=mygroup")
        self.txt_submit_options.setToolTip(
            "Added to every sbatch / qsub on this host, before the script:\n"
            "qsub <these> moleditpy_run.sh. Written as you would type them; a\n"
            "preset's own submit options come after. Ignored without a queue."
        )
        adv.addRow("Submit options", self.txt_submit_options)
        right.addWidget(self.adv_box)

        self.monitor_box = QGroupBox("Monitoring")
        mon = QFormLayout(self.monitor_box)
        self.monitor_form = mon
        self.chk_monitor_usage = QCheckBox("Sample load and memory in the Host Monitor")
        self.chk_monitor_usage.setToolTip(
            "Untick for a shared login node, such as a supercomputer's: its load is\n"
            "everyone's, and a probe every few seconds is traffic its admins do not\n"
            "want. The Host Monitor still lists this host's jobs."
        )
        self.spin_monitor_interval = QSpinBox()
        self.spin_monitor_interval.setRange(0, 3600)
        self.spin_monitor_interval.setSuffix(" s")
        self.spin_monitor_interval.setSpecialValueText("window setting")
        self.spin_monitor_interval.setToolTip(
            "How often the Host Monitor samples this host. 0 follows the window's own setting."
        )
        self.chk_monitor_usage.toggled.connect(self.spin_monitor_interval.setEnabled)
        self.spin_poll_interval = QSpinBox()
        self.spin_poll_interval.setRange(0, MAX_POLL_INTERVAL)
        self.spin_poll_interval.setSingleStep(30)
        self.spin_poll_interval.setSuffix(" s")
        self.spin_poll_interval.setSpecialValueText("global setting")
        self.spin_poll_interval.setToolTip(
            "How often this host's queue is asked about its jobs. 0 follows the\n"
            f"interval in the Jobs window; anything set is at least {MIN_POLL_INTERVAL} s.\n"
            "Set it higher for a busy login node, lower for your own workstation."
        )
        mon.addRow("", self.chk_monitor_usage)
        mon.addRow("Monitor every", self.spin_monitor_interval)
        mon.addRow("Poll jobs every", self.spin_poll_interval)
        right.addWidget(self.monitor_box)

        self.chk_ask_password = QCheckBox(
            "Ask for a password when connecting (kept in memory for this session only)"
        )
        self.chk_ask_password.setToolTip(KEY_TIP)
        right.addWidget(self.chk_ask_password)

        self.lbl_key_tip = QLabel(
            "Tip: a key is less work than a password — set one up once with "
            "<code>ssh-keygen -t ed25519</code> then "
            "<code>ssh-copy-id user@host</code>, and this host connects without "
            "asking again."
        )
        self.lbl_key_tip.setWordWrap(True)
        mark_muted(self.lbl_key_tip)
        self.lbl_key_tip.setToolTip(KEY_TIP)
        right.addWidget(self.lbl_key_tip)

        self.queue_box = QGroupBox("Queue on the host")
        queue_layout = QHBoxLayout(self.queue_box)
        self.chk_pause = QCheckBox("Hold the queue")
        self.chk_pause.setToolTip(
            "Stop the queue starting anything new. Jobs already running are left alone."
        )
        self.chk_pause.toggled.connect(self._on_pause_toggled)
        self.btn_apply_limits = QPushButton("Apply limits now")
        self.btn_apply_limits.setToolTip(
            "Send the limits above to a queue that is already running."
        )
        self.btn_apply_limits.clicked.connect(self._apply_queue_limits)
        self.btn_detect = QPushButton("Detect")
        self.btn_detect.setToolTip("Ask the host what it has, and fill the two fields in.")
        self.btn_detect.clicked.connect(self._detect_resources)
        self.lbl_queue = QLabel("")
        self.lbl_queue.setWordWrap(True)
        queue_layout.addWidget(self.chk_pause)
        queue_layout.addWidget(self.btn_detect)
        queue_layout.addWidget(self.btn_apply_limits)
        queue_layout.addWidget(self.lbl_queue, 1)
        right.addWidget(self.queue_box)

    def _browse_key(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select private key")
        if path:
            self.txt_key.setText(path)

    def _browse_equal_path(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select the local mirror of this host")
        if path:
            self.txt_equal_path.setText(path)

    def _server_trust(self):
        from .server_backend import show_ca_registration

        show_ca_registration(self, self.txt_server_url.text().strip(), self.txt_server_ca)

    def _server_sign_in(self, again=False):
        from .server_backend import show_enrollment

        options = {"allow_lan_http": self.chk_server_lan_http.isChecked()}
        if again:
            options["again"] = True
        show_enrollment(
            self,
            self.txt_server_url.text().strip(),
            self.txt_server_key,
            self.txt_server_ca.text().strip(),
            self._server_enrolled,
            **options,
        )

    def _server_sign_out(self):
        from .server_backend import show_sign_out

        show_sign_out(
            self,
            self.txt_server_url.text().strip(),
            self.txt_server_key,
            self.txt_server_ca.text().strip(),
            lambda: self.txt_server_id.clear(),
            allow_lan_http=self.chk_server_lan_http.isChecked(),
        )

    def _server_enrolled(self, capabilities):
        self.txt_server_id.setText(capabilities["server_id"])
        scheduler = "windows" if capabilities["execution_os"] == "windows" else "shell"
        self.cmb_scheduler.setCurrentIndex(self.cmb_scheduler.findData(scheduler))

    def set_server_fields_visible(self, visible):
        self._server_fields_visible = visible
        for widget in (
            self.txt_server_url,
            self.chk_server_lan_http,
            self.txt_server_ca,
            self.btn_server_trust,
        ):
            self.connection_form.setRowVisible(widget, visible)
        # Managed by signing in, so there is nothing here to read or to fill in.
        self.connection_form.setRowVisible(self.txt_server_key, False)
        self._update_server_identity_row()

    def _update_server_identity_row(self):
        visible = getattr(self, "_server_fields_visible", False)
        self.connection_form.setRowVisible(
            self.txt_server_id, visible and bool(self.txt_server_id.text())
        )
        signed_in = bool(self.txt_server_key.text().strip())
        self.connection_form.setRowVisible(self.btn_server_sign_in, visible and not signed_in)
        self.connection_form.setRowVisible(self.btn_server_sign_out, visible and signed_in)

    def show_rows_for_backend(self, backend):
        """Show only what this backend uses; the rest would be a wall of grey boxes."""
        server = backend == "job_server"
        ssh = not server and backend not in (BACKEND_LOCAL, BACKEND_WSL)
        for widget in (
            self.txt_hostname,
            self.txt_username,
            self.spin_port,
            self.key_row,
            self.txt_jump,
            self.equal_path_row,
        ):
            self.connection_form.setRowVisible(widget, ssh)
        for widget in (self.cmb_scheduler, self.txt_remote_root, self.spin_max_concurrent):
            self.connection_form.setRowVisible(widget, not server)
        for widget in (self.txt_options, self.spin_connect_timeout):
            self.adv_form.setRowVisible(widget, ssh)
        # A Job Server runs Login commands in each job's script and uses nothing else here.
        for widget in (self.chk_load_profile, self.spin_command_timeout, self.txt_submit_options):
            self.adv_form.setRowVisible(widget, not server)
        self.txt_login.setPlaceholderText(
            "conda activate orca\nmodule load orca"
            if server
            else "source /etc/profile\nmodule purge"
        )
        self.txt_login.setToolTip(
            "Run on the server PC at the start of each job, in its shell "
            "(PowerShell on a Windows server)."
            if server
            else ""
        )
        for widget in (self.chk_monitor_usage, self.spin_monitor_interval):
            self.monitor_form.setRowVisible(widget, not server)
        self.chk_ask_password.setVisible(backend == BACKEND_PARAMIKO)

    def show_queue_rows(self, offered, runner):
        """The choice exists only without a real queue; the limits only for the helper."""
        self.connection_form.setRowVisible(self.cmb_concurrency, offered)
        for widget in (
            self.spin_runner_cores,
            self.spin_runner_memory,
            self.spin_runner_gpus,
            self.chk_detect_resources,
        ):
            self.connection_form.setRowVisible(widget, runner)

    def _collect(self, host: HostProfile, validate: bool = True) -> HostProfile:
        """Write the form onto ``host``.

        An invalid Job Server URL raises ValueError before anything is
        written. ``validate=False`` takes it as typed, for comparing forms.
        """
        server_url = self.txt_server_url.text().strip()
        if validate and server_url and self.cmb_backend.currentData() == BACKEND_JOB_SERVER:
            from .server_backend import validate_server_url

            server_url = validate_server_url(server_url, self.chk_server_lan_http.isChecked())
        host.server_allow_lan_http = self.chk_server_lan_http.isChecked()
        host.server_url = server_url
        host.server_key_path = self.txt_server_key.text().strip()
        host.server_ca_file = self.txt_server_ca.text().strip()
        host.server_id = self.txt_server_id.text().strip()
        host.enabled = bool(self.chk_enabled.isChecked())
        host.name = self.txt_name.text().strip() or "cluster"
        host.hostname = self.txt_hostname.text().strip()
        host.username = self.txt_username.text().strip()
        host.port = int(self.spin_port.value())
        host.backend = self.cmb_backend.currentData()
        if host.is_job_server:
            host.hostname = host.server_url
            host.load_profile = False
            host.monitor_usage = False
        host.scheduler = self.cmb_scheduler.currentData()
        host.key_path = self.txt_key.text().strip()
        host.wsl_distro = self.cmb_distro.currentText().strip()
        host.jump_host = self.txt_jump.text().strip()
        host.remote_root = self.txt_remote_root.text().strip() or "~/moleditpy_jobs"
        host.equal_path = self.txt_equal_path.text().strip()
        host.max_concurrent = int(self.spin_max_concurrent.value())
        host.concurrency_mode = self.cmb_concurrency.currentData() or MODE_LANES
        host.runner_detect = bool(self.chk_detect_resources.isChecked())
        # 0 is what tells the helper to read the machine itself, so a detecting
        # host stores nothing rather than a number the user never chose.
        host.runner_cores = 0 if host.runner_detect else int(self.spin_runner_cores.value())
        host.runner_memory_mb = (
            0 if host.runner_detect else int(self.spin_runner_memory.value()) * 1024
        )
        host.runner_gpus = 0 if host.runner_detect else int(self.spin_runner_gpus.value())
        host.load_profile = bool(self.chk_load_profile.isChecked())
        host.login_commands = [
            line.strip() for line in self.txt_login.toPlainText().splitlines() if line.strip()
        ]
        host.ssh_options = [
            line.strip() for line in self.txt_options.toPlainText().splitlines() if line.strip()
        ]
        host.ask_password = bool(self.chk_ask_password.isChecked())
        host.connect_timeout = int(self.spin_connect_timeout.value())
        host.command_timeout = int(self.spin_command_timeout.value())
        host.submit_options = self.txt_submit_options.text().strip()
        host.monitor_usage = bool(self.chk_monitor_usage.isChecked())
        host.monitor_interval = int(self.spin_monitor_interval.value())
        poll = int(self.spin_poll_interval.value())
        # 1-4 s would be clamped up anyway; store what will actually happen.
        host.poll_interval = max(MIN_POLL_INTERVAL, poll) if poll else 0
        if host.is_job_server:
            host.hostname = host.server_url
            host.equal_path = ""
            host.max_concurrent = 0
            host.load_profile = host.monitor_usage = host.ask_password = False
            host.submit_options = ""
        return host
