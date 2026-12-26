"""Chrome 生命周期：只关闭本次由程序启动的 Chrome，不误关用户原有/其它罗盘窗口。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="juliang_lifecycle_")
os.environ.setdefault("JULIANG_DB", os.path.join(_TMP_DIR, "test_lifecycle.db"))

from app.browser import session_factory as sf  # noqa: E402
from app import profile_scan  # noqa: E402


class OwnershipTest(unittest.TestCase):
    def tearDown(self) -> None:
        sf.set_program_owned(False)
        sf._current = None
        sf._current_key = None
        sf._current_profile = None

    def test_owned_requires_alive_port_and_resets_when_dead(self) -> None:
        sf.set_program_owned(True)
        with mock.patch.object(sf, "port_alive", return_value=True):
            self.assertTrue(sf.is_program_owned())
        sf.set_program_owned(True)
        with mock.patch.object(sf, "port_alive", return_value=False):
            self.assertFalse(sf.is_program_owned())
        # 端口已无 Chrome → 标记自动复位
        self.assertFalse(sf.is_program_owned())

    def test_non_owned_never_reports_owned(self) -> None:
        sf.set_program_owned(False)
        with mock.patch.object(sf, "port_alive", return_value=True):
            self.assertFalse(sf.is_program_owned())

    def test_detach_current_keeps_browser_for_non_attach(self) -> None:
        class _FakeSession:
            attach = False

            def __init__(self) -> None:
                self.detached = False
                self.quit_called = False

            def detach(self) -> None:
                self.detached = True

            def quit(self) -> None:
                self.quit_called = True

        fake = _FakeSession()
        sf._current = fake
        sf._current_key = "Profile 1::0"
        sf._current_profile = "Profile 1"
        sf.detach_current()
        self.assertTrue(fake.detached)
        self.assertFalse(fake.quit_called)
        self.assertIsNone(sf._current)
        self.assertIsNone(sf._current_key)
        self.assertIsNone(sf._current_profile)

    def test_detach_current_falls_back_to_quit_only_for_attach(self) -> None:
        class _FakeAttach:
            attach = True

            def __init__(self) -> None:
                self.quit_called = False

            def quit(self) -> None:
                self.quit_called = True

        fake = _FakeAttach()
        sf._current = fake
        sf.detach_current()
        self.assertTrue(fake.quit_called)


class ProbeCloseGuardTest(unittest.TestCase):
    def test_close_after_probe_skips_when_browser_not_owned(self) -> None:
        from app import main as main_mod

        with mock.patch.object(sf, "is_program_owned", return_value=False), \
                mock.patch.object(sf, "close_chrome") as m_close:
            main_mod._close_chrome_after_probe("unit")
        m_close.assert_not_called()

    def test_close_after_probe_closes_when_owned(self) -> None:
        from app import main as main_mod

        with mock.patch.object(sf, "is_program_owned", return_value=True), \
                mock.patch.object(sf, "close_chrome",
                                  return_value={"ok": True}) as m_close:
            main_mod._close_chrome_after_probe("unit")
        m_close.assert_called_once()


class ProfileScanLifecycleTest(unittest.TestCase):
    def _run_scan(self, chrome_was_running: bool, owned: bool = True) -> tuple[mock.Mock, mock.Mock]:
        fake_result = {
            "profile": "P1", "ok": True,
            "qianchuan": {"ok": True, "user": "u"},
            "compass": {"ok": True, "shop": {"shop_id": "1", "shop_name": "s"}},
            "orgs": [], "accounts": [],
            "quota": {"preview_remaining": 10, "source": "page", "observed_at": 1},
            "quota_key": "profile:P1", "usable_for_switch": True,
        }
        report = Path(_TMP_DIR) / "profile_scan_report.json"
        with mock.patch.object(profile_scan, "_scan_one", return_value=fake_result), \
                mock.patch.object(profile_scan, "report_path", return_value=report), \
                mock.patch.object(sf, "port_alive", return_value=chrome_was_running), \
                mock.patch.object(sf, "is_program_owned", return_value=owned), \
                mock.patch.object(sf, "close_chrome", return_value={"ok": True}) as m_close, \
                mock.patch.object(sf, "detach_current") as m_detach:
            profile_scan._STOP.clear()
            profile_scan._runner(["P1"], False, None, "manual")
        return m_close, m_detach

    def test_scan_keeps_user_existing_chrome(self) -> None:
        m_close, m_detach = self._run_scan(chrome_was_running=True)
        m_close.assert_not_called()
        self.assertGreaterEqual(m_detach.call_count, 1)

    def test_scan_closes_only_program_started_chrome(self) -> None:
        m_close, _ = self._run_scan(chrome_was_running=False, owned=True)
        m_close.assert_called_once()

    def test_scan_started_chrome_but_not_owned_keeps_open(self) -> None:
        m_close, _ = self._run_scan(chrome_was_running=False, owned=False)
        m_close.assert_not_called()


class TaskUploadCleanupTest(unittest.TestCase):
    def test_upload_task_keeps_user_chrome_and_closes_owned_when_done(self) -> None:
        from app import main as main_mod

        class _Body:
            dry_run = False
            limit = 5

        with mock.patch.object(main_mod, "_upload_plan_material",
                               return_value={"results": [], "uploaded": 1, "failed": 0}), \
                mock.patch.object(main_mod, "_set_job"), \
                mock.patch.object(main_mod.storage, "upload_targets_summary",
                                  return_value={"pending": 0, "running": 0, "failed": 0}), \
                mock.patch.object(main_mod.storage, "update_task"), \
                mock.patch.object(main_mod, "write_upload_diagnostics"), \
                mock.patch.object(sf, "is_program_owned", return_value=False), \
                mock.patch.object(sf, "close_chrome") as m_close, \
                mock.patch.object(sf, "detach_current") as m_detach:
            main_mod._run_upload_task("t_upload_lifecycle", _Body(), "P1", _TMP_DIR)
        m_close.assert_not_called()
        m_detach.assert_called()

        with mock.patch.object(main_mod, "_upload_plan_material",
                               return_value={"results": [], "uploaded": 1, "failed": 0}), \
                mock.patch.object(main_mod, "_set_job"), \
                mock.patch.object(main_mod.storage, "upload_targets_summary",
                                  return_value={"pending": 0, "running": 0, "failed": 0}), \
                mock.patch.object(main_mod.storage, "update_task"), \
                mock.patch.object(main_mod, "write_upload_diagnostics"), \
                mock.patch.object(sf, "is_program_owned", return_value=True), \
                mock.patch.object(sf, "close_chrome") as m_close2, \
                mock.patch.object(sf, "detach_current") as m_detach2:
            main_mod._run_upload_task("t_upload_lifecycle", _Body(), "P1", _TMP_DIR)
        m_close2.assert_called_once()
        m_detach2.assert_not_called()

    def test_upload_task_keeps_owned_chrome_when_pending_remains(self) -> None:
        from app import main as main_mod

        class _Body:
            dry_run = False
            limit = 5

        with mock.patch.object(main_mod, "_upload_plan_material",
                               return_value={"results": [], "uploaded": 0, "failed": 1}), \
                mock.patch.object(main_mod, "_set_job"), \
                mock.patch.object(main_mod.storage, "upload_targets_summary",
                                  return_value={"pending": 0, "running": 0, "failed": 2}), \
                mock.patch.object(main_mod.storage, "update_task"), \
                mock.patch.object(main_mod, "write_upload_diagnostics"), \
                mock.patch.object(sf, "is_program_owned", return_value=True), \
                mock.patch.object(sf, "close_chrome") as m_close, \
                mock.patch.object(sf, "detach_current") as m_detach:
            main_mod._run_upload_task("t_upload_lifecycle", _Body(), "P1", _TMP_DIR)
        m_close.assert_not_called()
        m_detach.assert_called()


if __name__ == "__main__":
    unittest.main()
