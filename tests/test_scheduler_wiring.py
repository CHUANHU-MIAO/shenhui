"""认领超时作业的 Windows / Ubuntu 调度接线静态检查。"""
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
INSTALL_BAT = ROOT / "shenhui_app" / "scripts" / "install.bat"
INSTALL_UBUNTU = ROOT / "deploy" / "install_ubuntu.sh"
CLAIM_SERVICE = ROOT / "deploy" / "shenhui-claim-timeout.service"
CLAIM_TIMER = ROOT / "deploy" / "shenhui-claim-timeout.timer"


class SchedulerWiringTest(unittest.TestCase):

    def test_windows_task_is_daily_at_0830_and_overwrites(self):
        text = INSTALL_BAT.read_bytes().decode("gbk")
        claim_lines = [
            line for line in text.splitlines()
            if "申辉精化平台-认领超时" in line
        ]

        self.assertEqual(len(claim_lines), 1)
        line = claim_lines[0]
        self.assertIn("%PYEXE%", line)
        self.assertIn(r"%~dp0..\jobs\claim_timeout_job.py", line)
        self.assertIn("/sc daily", line)
        self.assertIn("/st 08:30", line)
        self.assertIn("/f", line)

    def test_windows_install_keeps_existing_backup_task(self):
        text = INSTALL_BAT.read_bytes().decode("gbk")
        self.assertIn("申辉精化平台-每日备份", text)
        self.assertIn(r"jobs\backup_job.py", text)

    def test_ubuntu_service_runs_claim_timeout_module(self):
        self.assertTrue(CLAIM_SERVICE.is_file())
        service = CLAIM_SERVICE.read_text(encoding="utf-8")
        self.assertIn("WorkingDirectory=/opt/shenhui/shenhui_app", service)
        self.assertIn("EnvironmentFile=-/etc/shenhui/db.env", service)
        self.assertIn(
            "ExecStart=/opt/shenhui/.venv/bin/python -m jobs.claim_timeout_job",
            service,
        )

    def test_ubuntu_timer_is_daily_persistent(self):
        self.assertTrue(CLAIM_TIMER.is_file())
        timer = CLAIM_TIMER.read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 08:30:00", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("Unit=shenhui-claim-timeout.service", timer)

    def test_ubuntu_installer_copies_and_starts_timer(self):
        installer = INSTALL_UBUNTU.read_text(encoding="utf-8")
        for filename in (
            "shenhui-claim-timeout.service",
            "shenhui-claim-timeout.timer",
        ):
            self.assertIn(f"$PKG_ROOT/deploy/{filename}", installer)
            self.assertIn(f"/etc/systemd/system/{filename}", installer)
        self.assertIn(
            "systemctl enable --now shenhui-claim-timeout.timer",
            installer,
        )


if __name__ == "__main__":
    unittest.main()
