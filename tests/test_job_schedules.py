"""定时任务在 Windows 安装脚本与 Ubuntu systemd timer 中的接线检查。"""
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
INSTALL_BAT = ROOT / "shenhui_app" / "scripts" / "install.bat"
INSTALL_UBUNTU = ROOT / "deploy" / "install_ubuntu.sh"

WINDOWS_JOBS = {
    "申辉精化平台-回收候选": ("02:30", r"jobs\recycle_job.py"),
    "申辉精化平台-停滞扫描": ("03:00", r"jobs\stale_job.py"),
    "申辉精化平台-通知投递": ("09:00", r"jobs\notification_job.py"),
    "申辉精化平台-样品对账": ("03:30", r"jobs\sample_reconcile_job.py"),
    "申辉精化平台-钉钉同步": (
        "01:00",
        "-m flask --app app dingtalk-sync --mode all",
    ),
}

UBUNTU_JOBS = {
    "recycle": ("02:30:00", "jobs.recycle_job"),
    "stale": ("03:00:00", "jobs.stale_job"),
    "notification": ("09:00:00", "jobs.notification_job"),
    "sample-reconcile": ("03:30:00", "jobs.sample_reconcile_job"),
    "dingtalk-sync": (
        "01:00:00",
        "flask --app app dingtalk-sync --mode all",
    ),
}


class JobScheduleTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.windows_installer = INSTALL_BAT.read_bytes().decode("gbk")
        cls.ubuntu_installer = INSTALL_UBUNTU.read_text(encoding="utf-8")

    def test_windows_tasks_are_daily_at_expected_times_and_overwrite(self):
        for task_name, (run_time, command_fragment) in WINDOWS_JOBS.items():
            with self.subTest(task=task_name):
                lines = [
                    line for line in self.windows_installer.splitlines()
                    if f'/tn "{task_name}"' in line
                ]
                self.assertEqual(len(lines), 1)
                line = lines[0]
                self.assertIn("%PYEXE%", line)
                self.assertIn(command_fragment, line)
                self.assertIn("/sc daily", line)
                self.assertIn(f"/st {run_time}", line)
                self.assertIn("/f", line)

    def test_windows_dingtalk_sets_working_directory_and_pythonpath(self):
        line = next(
            line for line in self.windows_installer.splitlines()
            if '/tn "申辉精化平台-钉钉同步"' in line
        )
        self.assertIn('set "APP_DIR=%~dp0.."', self.windows_installer)
        self.assertIn(r'cd /d \"%APP_DIR%\"', line)
        self.assertIn(r'set \"PYTHONPATH=%APP_DIR%\"', line)

    def test_ubuntu_services_use_expected_entrypoints(self):
        for job, (_run_time, entrypoint) in UBUNTU_JOBS.items():
            with self.subTest(job=job):
                service = (ROOT / "deploy" / f"shenhui-{job}.service").read_text(
                    encoding="utf-8"
                )
                self.assertIn(
                    "WorkingDirectory=/opt/shenhui/shenhui_app",
                    service,
                )
                self.assertIn(
                    "EnvironmentFile=-/etc/shenhui/db.env",
                    service,
                )
                expected = (
                    f"ExecStart=/opt/shenhui/.venv/bin/python -m {entrypoint}"
                )
                self.assertIn(expected, service)

    def test_ubuntu_timers_are_daily_and_persistent(self):
        for job, (run_time, _entrypoint) in UBUNTU_JOBS.items():
            with self.subTest(job=job):
                timer = (ROOT / "deploy" / f"shenhui-{job}.timer").read_text(
                    encoding="utf-8"
                )
                self.assertIn(f"OnCalendar=*-*-* {run_time}", timer)
                self.assertIn("Persistent=true", timer)
                self.assertIn(f"Unit=shenhui-{job}.service", timer)

    def test_ubuntu_installer_copies_and_enables_all_timers(self):
        for job in UBUNTU_JOBS:
            with self.subTest(job=job):
                for suffix in ("service", "timer"):
                    filename = f"shenhui-{job}.{suffix}"
                    self.assertIn(
                        f'$PKG_ROOT/deploy/{filename}',
                        self.ubuntu_installer,
                    )
                    self.assertIn(
                        f"/etc/systemd/system/{filename}",
                        self.ubuntu_installer,
                    )
                self.assertIn(
                    f"systemctl enable --now shenhui-{job}.timer",
                    self.ubuntu_installer,
                )


if __name__ == "__main__":
    unittest.main()
