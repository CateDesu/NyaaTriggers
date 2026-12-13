import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import venv
import zipfile

from nyaatriggers import updater


REPO = Path(__file__).resolve().parent.parent


class GitRepoCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nyaa update test ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.origin = self.root / "origin"
        self.clone = self.root / "installed program"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "program.txt").write_text("base", encoding="utf-8")
        self.commit("base")
        self.base = self.git(self.origin, "rev-parse", "HEAD")
        (self.origin / "program.txt").write_text("earlier push", encoding="utf-8")
        self.commit("earlier push")
        self.old = self.git(self.origin, "rev-parse", "HEAD")
        self.git(self.root, "clone", "-q", str(self.origin), str(self.clone))
        self.saved = self.clone / "settings.json"
        self.saved.write_text('{"user": "keep me"}', encoding="utf-8")

    def git(self, folder, *args):
        result = subprocess.run(
            ["git", "-C", str(folder), "-c", "user.name=CateDesu",
             "-c", "user.email=205492565+CateDesu@users.noreply.github.com",
             "-c", "commit.gpgsign=false", *args],
            capture_output=True, text=True, check=True, timeout=15)
        return result.stdout.strip()

    def commit(self, message):
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-qm", message)

    def rewrite(self):
        self.git(self.origin, "reset", "--soft", self.base)
        (self.origin / "program.txt").write_text("combined push", encoding="utf-8")
        self.commit("combined push")
        return self.git(self.origin, "rev-parse", "HEAD")

    def assert_saved_data(self):
        self.assertEqual(self.saved.read_text(encoding="utf-8"), '{"user": "keep me"}')


class GitUpdateTests(GitRepoCase):
    def test_combined_push_recovers_clean_published_checkout(self):
        target = self.rewrite()
        ok, message = updater.apply_git(self.clone)
        self.assertTrue(ok, message)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), target)
        backups = self.git(self.clone, "for-each-ref", "--format=%(objectname)",
                           "refs/nyaa-update-backups/").splitlines()
        self.assertIn(self.old, backups)
        self.assertIn("refs/nyaa-update-backups/", message)
        self.assert_saved_data()

    def test_combined_push_can_retry_after_an_earlier_failed_pull(self):
        target = self.rewrite()
        self.assertNotEqual(updater._git_pull(self.clone).returncode, 0)
        ok, message = updater.apply_git(self.clone)
        self.assertTrue(ok, message)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), target)
        self.assert_saved_data()

    def test_combined_push_keeps_local_commits(self):
        (self.clone / "program.txt").write_text("local work", encoding="utf-8")
        self.git(self.clone, "commit", "-qam", "local work")
        local = self.git(self.clone, "rev-parse", "HEAD")
        self.rewrite()
        ok, _ = updater.apply_git(self.clone)
        self.assertFalse(ok)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), local)
        self.assertEqual((self.clone / "program.txt").read_text(), "local work")
        self.assert_saved_data()

    def test_combined_push_keeps_tracked_edits_and_staged_changes(self):
        self.rewrite()
        for staged in (False, True):
            with self.subTest(staged=staged):
                (self.clone / "program.txt").write_text("local edit", encoding="utf-8")
                if staged:
                    self.git(self.clone, "add", "program.txt")
                ok, _ = updater.apply_git(self.clone)
                self.assertFalse(ok)
                self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.old)
                self.assertEqual((self.clone / "program.txt").read_text(), "local edit")
                self.assert_saved_data()

    def test_combined_push_keeps_conflicting_untracked_files(self):
        self.rewrite()
        (self.origin / "settings.json").write_text("incoming file", encoding="utf-8")
        self.commit("add conflicting path")
        ok, _ = updater.apply_git(self.clone)
        self.assertFalse(ok)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.old)
        self.assert_saved_data()

    def test_combined_push_requires_recorded_upstream_history(self):
        self.rewrite()
        self.assertNotEqual(updater._git_pull(self.clone).returncode, 0)
        self.git(self.clone, "reflog", "expire", "--expire=all", "refs/remotes/origin/main")
        ok, _ = updater.apply_git(self.clone)
        self.assertFalse(ok)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.old)
        self.assert_saved_data()

    def test_another_update_holds_the_checkout_lock(self):
        (self.origin / "program.txt").write_text("new code", encoding="utf-8")
        self.commit("next update")
        with updater._update_lock(self.clone):
            ok, message = updater.apply_git(self.clone)
        self.assertFalse(ok)
        self.assertIn("lock", message)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.old)

    def test_managed_python_pulls_and_checks_real_installed_requirements(self):
        (self.origin / "requirements.txt").write_bytes((REPO / "requirements.txt").read_bytes())
        self.commit("require current dependencies")
        with patch.object(updater, "_externally_managed_python", return_value=True):
            ok, message = updater.apply_git(self.clone)
        self.assertTrue(ok, message)
        self.assertIn("dependencies are up to date", message)
        self.assert_saved_data()


class PipUpdateTests(GitRepoCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = tempfile.TemporaryDirectory(prefix="nyaa-update-venv-")
        cls.addClassCleanup(cls.environment.cleanup)
        cls.venv_root = Path(cls.environment.name)
        venv.EnvBuilder(with_pip=True).create(cls.venv_root)
        cls.python = cls.venv_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def setUp(self):
        super().setUp()
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()

    def wheel(self, version):
        name = "nyaa_update_probe"
        info = f"{name}-{version}.dist-info"
        files = {
            f"{name}.py": f"VERSION = {version!r}\n",
            f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*files, f"{info}/RECORD"])
        with zipfile.ZipFile(self.wheels / f"{name}-{version}-py3-none-any.whl", "w") as wheel:
            for name, data in files.items():
                wheel.writestr(name, data)

    def run_update(self):
        result = subprocess.run(
            [str(self.python), "-c",
             "import json, sys; from pathlib import Path; from nyaatriggers import updater; "
             "print(json.dumps(updater.apply_git(Path(sys.argv[1]))))", str(self.clone)],
            cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO),
                           "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": self.wheels.as_uri(),
                           "PIP_CONFIG_FILE": os.devnull},
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_real_pip_failure_retries_with_unchanged_git_head(self):
        version = "2.0"
        (self.origin / "requirements.txt").write_text(f"nyaa-update-probe=={version}\n")
        self.commit("require new package")
        ok, message = self.run_update()
        self.assertFalse(ok, message)
        self.assertIn("dependencies failed", message)
        head = self.git(self.clone, "rev-parse", "HEAD")
        self.wheel(version)
        ok, message = self.run_update()
        self.assertTrue(ok, message)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), head)
        restarted = subprocess.run(
            [str(self.python), "-c", "import nyaa_update_probe; print(nyaa_update_probe.VERSION)"],
            check=True, capture_output=True, text=True, timeout=15)
        self.assertEqual(restarted.stdout.strip(), version)
        self.assert_saved_data()


class WindowsUpdateRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nyaa win recovery ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.dest = self.root / "NyaaTriggers"
        self.dest.mkdir()
        (self.dest / "NyaaTriggers.exe").write_bytes(b"old-exe")
        (self.dest / "_internal").mkdir()
        (self.dest / "_internal" / "runtime.bin").write_bytes(b"old-rt")

    def _staging(self):
        staging = self.root / ".nyaa-update-stage"
        app_root = staging / "NyaaTriggers"
        (app_root / "_internal").mkdir(parents=True)
        (app_root / "NyaaTriggers.exe").write_bytes(b"new-exe")
        (app_root / "_internal" / "runtime.bin").write_bytes(b"new-rt")
        (staging / updater._STAGING_OWNER).write_text(str(self.dest), encoding="utf-8")
        return staging, app_root

    def test_helper_only_accepts_its_recorded_sibling_and_phase(self):
        staging, app = self._staging()
        other = self.root / "Other"
        other.mkdir()
        fs_root = Path(self.root.anchor)
        self.assertIsNone(updater._update_staging_dir(fs_root, fs_root / ".nyaa-update-root" / "NyaaTriggers"))
        with patch.object(updater, "install_kind", return_value="frozen-windows"), \
                patch.object(updater, "install_dir", return_value=app):
            destination = updater.windows_helper_destination
            self.assertEqual(destination(str(self.dest), repair=False), self.dest)
            for bad in (str(other), str(self.dest / ".." / self.dest.name), self.dest.name,
                        str(self.dest) + "\n", str(self.root / "missing")):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    destination(bad, repair=False)
            owner = staging / updater._STAGING_OWNER
            repair = staging / updater._REPAIR_OWNER
            owner.rename(repair)
            self.assertEqual(destination(str(self.dest), repair=True), self.dest)
            with self.assertRaises(ValueError):
                destination(str(self.dest), repair=False)
            for target in (staging, app, self.root, self.root / "..", fs_root):
                repair.write_text(str(target), encoding="utf-8")
                with self.subTest(target=target), self.assertRaises(ValueError):
                    destination(str(target), repair=True)
            if os.name == "posix":
                linked_dest = self.root / "Linked"
                linked_dest.symlink_to(self.dest)
                repair.write_text(str(self.dest), encoding="utf-8")
                with self.assertRaises(ValueError):
                    destination(str(linked_dest), repair=True)
                repair.write_text(str(linked_dest), encoding="utf-8")
                with self.assertRaises(ValueError):
                    destination(str(linked_dest), repair=True)
                target_owner = self.root / "owner-target"
                target_owner.write_text(str(self.dest), encoding="utf-8")
                for link in ("symlink_to", "hardlink_to"):
                    repair.unlink()
                    getattr(repair, link)(target_owner)
                    with self.subTest(link=link), self.assertRaises(ValueError):
                        destination(str(self.dest), repair=True)
        self.assertEqual(list(other.iterdir()), [])

    def test_windows_executable_must_be_a_single_regular_filename(self):
        self.assertTrue(updater._valid_windows_exe_name("My Program.EXE"))
        for name in ("../app.exe", r"..\app.exe", "app:other.exe", "NUL.exe", "NUL .exe",
                     ".exe", "   .exe", "app\n.exe", "app\x7f.exe", None):
            with self.subTest(name=name):
                self.assertFalse(updater._valid_windows_exe_name(name))

    def test_main_apply_and_repair_helpers_validate_arguments_and_case_compatibility(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import sys
        import threading
        prev_excepthook, prev_thread_hook = sys.excepthook, threading.excepthook
        import main
        sys.excepthook, threading.excepthook = prev_excepthook, prev_thread_hook

        staging, app = self._staging()
        other = self.root / "Other"
        other.mkdir()
        staged_exe = app / "NyaaTriggers.exe"

        with patch.object(updater, "install_kind", return_value="frozen-windows"), \
                patch.object(updater, "install_dir", return_value=app), \
                patch.object(main.sys, "executable", str(staged_exe)):
            with patch.object(updater, "finish_windows_update") as finish:
                argv = [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                        "--staging", str(app), "--pid", "4321", "--exe-name", "nyaatriggers.exe"]
                with patch.object(main.sys, "argv", argv):
                    self.assertTrue(main._maybe_finish_windows_update())
                finish.assert_called_once_with(self.dest, app, 4321, "NyaaTriggers.exe")

            for bad_argv in (
                [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                 "--staging", str(app), "--pid", "4321", "--exe-name", "other.exe"],
                [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                 "--staging", str(app), "--pid", "4321", "--exe-name", ""],
                [str(staged_exe), "--apply-update", "--dest", str(other),
                 "--staging", str(app), "--pid", "4321", "--exe-name", "NyaaTriggers.exe"],
                [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                 "--staging", str(staging), "--pid", "4321", "--exe-name", "NyaaTriggers.exe"],
                [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                 "--staging", str(app), "--pid", "0", "--exe-name", "NyaaTriggers.exe"],
            ):
                with self.subTest(bad_argv=bad_argv), \
                        patch.object(updater, "finish_windows_update") as finish, \
                        patch.object(main.sys, "argv", bad_argv):
                    self.assertTrue(main._maybe_finish_windows_update())
                    finish.assert_not_called()
            self.assertEqual(list(other.iterdir()), [])
            self.assertFalse((self.dest / "nyaatriggers.log").exists())

            with patch.object(updater, "finish_windows_update", side_effect=RuntimeError("boom")), \
                    patch.object(main.sys, "argv", [
                        str(staged_exe), "--apply-update", "--dest", str(self.dest),
                        "--staging", str(app), "--pid", "4321", "--exe-name", "NyaaTriggers.exe"]):
                self.assertTrue(main._maybe_finish_windows_update())
            self.assertIn("APPLY-UPDATE FAILED", (self.dest / "nyaatriggers.log").read_text(encoding="utf-8"))

            with patch.object(updater, "repair_windows_update", return_value=True) as repair_fn:
                with patch.object(main.sys, "argv", [
                    str(staged_exe), "--repair-update", "--dest", str(self.dest),
                    "--caller-pid", "99", "--caller-created", "12345"]):
                    self.assertEqual(main._maybe_repair_windows_update(), 1)
                repair_fn.assert_not_called()

                (staging / updater._STAGING_OWNER).rename(staging / updater._REPAIR_OWNER)
                with patch.object(main.sys, "argv", [
                    str(staged_exe), "--repair-update", "--dest", str(self.dest),
                    "--caller-pid", "99", "--caller-created", "12345"]):
                    self.assertEqual(main._maybe_repair_windows_update(), 0)
                repair_fn.assert_called_once_with(self.dest, caller_pid=99, caller_created=12345)

    def test_windows_staging_release_and_cleanup_handle_existing_owner_and_links(self):
        staging, app = self._staging()
        (staging / updater._REPAIR_OWNER).write_text(str(self.dest), encoding="utf-8")
        updater._release_windows_staging(self.dest, app)
        self.assertFalse((staging / updater._REPAIR_OWNER).exists())
        self.assertEqual((staging / updater._STAGING_OWNER).read_text(encoding="utf-8"), str(self.dest))

        if os.name == "posix":
            from nyaatriggers import drop_log
            target = self.root / "protected"
            payload = b"x" * (drop_log._MAX_BYTES + 16)
            target.write_bytes(payload)
            target.chmod(0o644)

            linked_log = self.dest / updater._UPDATE_LOG_NAME
            linked_log.symlink_to(target)
            updater._log_update(self.dest, "should not touch target")
            self.assertEqual(target.read_bytes(), payload)

            linked_drop = self.dest / "nyaatriggers.log"
            linked_drop.symlink_to(target)
            with patch.object(drop_log, "_LOG_FILE", linked_drop):
                drop_log.log_crash("should not rotate or write\n")
            self.assertTrue(linked_drop.is_symlink())
            self.assertFalse(linked_drop.with_name(linked_drop.name + ".1").exists())
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)

            owner = staging / updater._STAGING_OWNER
            owner.unlink()
            owner_target = self.root / "aged-owner"
            owner_target.write_text(str(self.dest), encoding="utf-8")
            old_time = 1.0
            os.utime(owner_target, (old_time, old_time))
            owner.symlink_to(owner_target)
            updater.cleanup_old_backups(self.dest)
            self.assertTrue(staging.exists())

            from nyaatriggers import diagnostics
            diag_target = self.root / "diag-target"
            diag_payload = b"d" * (diagnostics._MAX_BYTES + 16)
            diag_target.write_bytes(diag_payload)
            diag_link = self.dest / "diagnostics.log"
            diag_link.hardlink_to(diag_target)
            with patch.object(diagnostics, "_LOG_FILE", diag_link):
                diagnostics.record("app_start", version="1.0", frozen=False)
            self.assertFalse(diag_link.with_name("diagnostics.log.1").exists())
            self.assertEqual(diag_target.read_bytes(), diag_payload)

    def test_staged_update_failure_transitions_to_repair_and_restores_previous_build(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import sys
        import threading
        prev_excepthook, prev_thread_hook = sys.excepthook, threading.excepthook
        import main
        sys.excepthook, threading.excepthook = prev_excepthook, prev_thread_hook

        staging, app = self._staging()
        staged_exe = app / "NyaaTriggers.exe"

        with patch.object(updater, "install_kind", return_value="frozen-windows"), \
                patch.object(updater, "install_dir", return_value=app), \
                patch.object(main.sys, "executable", str(staged_exe)), \
                patch.object(updater, "_wait_for_pid_exit", return_value=True), \
                patch.object(updater, "_windows_binary_occupied", side_effect=[False, True, False]), \
                patch.object(updater, "_relaunch_and_verify", side_effect=[False, True]):
            apply_argv = [str(staged_exe), "--apply-update", "--dest", str(self.dest),
                          "--staging", str(app), "--pid", "4321", "--exe-name", "nyaatriggers.exe"]
            with patch.object(main.sys, "argv", apply_argv):
                self.assertTrue(main._maybe_finish_windows_update())
            self.assertFalse((staging / updater._STAGING_OWNER).exists())
            self.assertTrue((staging / updater._REPAIR_OWNER).is_file())
            self.assertTrue((self.dest / updater._WINDOWS_PENDING).is_file())
            self.assertTrue((self.dest / updater._WINDOWS_REPAIR).is_file())
            self.assertEqual((self.dest / "NyaaTriggers.exe").read_bytes(), b"new-exe")

            with patch.object(updater, "finish_windows_update") as finish, \
                    patch.object(main.sys, "argv", apply_argv):
                self.assertTrue(main._maybe_finish_windows_update())
                finish.assert_not_called()

            repair_argv = [str(staged_exe), "--repair-update", "--dest", str(self.dest)]
            with patch.object(main.sys, "argv", repair_argv):
                self.assertEqual(main._maybe_repair_windows_update(), 0)
            self.assertEqual((self.dest / "NyaaTriggers.exe").read_bytes(), b"old-exe")
            self.assertEqual((self.dest / "_internal" / "runtime.bin").read_bytes(), b"old-rt")
            self.assertFalse((self.dest / updater._WINDOWS_PENDING).exists())
            self.assertFalse((self.dest / updater._WINDOWS_REPAIR).exists())
            self.assertFalse((self.dest / "RECOVER.txt").exists())
            self.assertTrue((staging / updater._STAGING_OWNER).is_file())
            self.assertFalse((staging / updater._REPAIR_OWNER).exists())

    def test_boot_witness_cleanup_removes_authored_recover_note(self):
        data = {"exe": "NyaaTriggers.exe",
                "exe_backup": "NyaaTriggers.exe.1.nyaa-old",
                "internal_backup": "_internal.1.nyaa-old"}
        (self.dest / updater._WINDOWS_BOOT_WITNESS).write_text(json.dumps(data), encoding="utf-8")
        (self.dest / "RECOVER.txt").write_text(updater._windows_recovery_note(data), encoding="utf-8")
        updater._discard_inactive_windows_recovery(self.dest)
        self.assertFalse((self.dest / "RECOVER.txt").exists())
        self.assertFalse((self.dest / updater._WINDOWS_BOOT_WITNESS).exists())

    def test_finish_windows_update_blocks_when_verified_backups_stay_locked(self):
        _staging, app_root = self._staging()
        data = {"exe": "NyaaTriggers.exe",
                "exe_backup": "NyaaTriggers.exe.1.nyaa-old",
                "internal_backup": "_internal.1.nyaa-old"}
        (self.dest / updater._WINDOWS_VERIFIED).write_text(json.dumps(data), encoding="utf-8")
        (self.dest / data["exe_backup"]).write_bytes(b"locked-bak")
        with patch.object(updater, "_wait_for_pid_exit", return_value=True), \
                patch.object(updater, "_windows_binary_occupied", return_value=False), \
                patch.object(updater, "_force_remove"):
            updater._finish_windows_update(self.dest, app_root, 1234, "NyaaTriggers.exe")
        self.assertEqual((self.dest / "NyaaTriggers.exe").read_bytes(), b"old-exe")
        self.assertTrue((self.dest / updater._WINDOWS_VERIFIED).exists())
        log = (self.dest / updater._UPDATE_LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("verified recovery must finish before another update", log)

    def test_cancel_windows_handoff_tolerates_terminate_race_after_exit(self):
        staging, _app_root = self._staging()

        class RacedProc:
            def __init__(self):
                self.exited = False

            def poll(self):
                return 0 if self.exited else None

            def terminate(self):
                self.exited = True
                raise PermissionError("process already exited")

            def wait(self, timeout=None):
                return 0

        handoff = updater._WindowsHandoff(RacedProc(), staging, self.dest)
        with patch.object(updater, "_windows_handoff", handoff):
            self.assertTrue(updater.cancel_windows_handoff())
            self.assertIsNone(updater._windows_handoff)
        self.assertFalse(staging.exists())

    def test_handoff_aborts_instead_of_quitting_when_helper_exited(self):
        from types import SimpleNamespace
        from nyaatriggers.ui.connection import ConnectionMixin

        staging, _app_root = self._staging()

        class DeadProc:
            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        messages = []
        refreshed = []
        stub = SimpleNamespace(
            _teardown_step=lambda _label, fn: fn(),
            _clear_pending_exit_retry=lambda: None,
            _pending_release=None,
            _upd_msg=SimpleNamespace(setText=messages.append),
            _prog_tab=SimpleNamespace(refresh=lambda: refreshed.append(True)),
            _windows_handoff_committed=False,
        )
        stub._finish_windows_handoff = lambda step: ConnectionMixin._finish_windows_handoff(stub, step)
        stub._cancel_handoff_for_saves = lambda **kw: ConnectionMixin._cancel_handoff_for_saves(stub, **kw)
        handoff = updater._WindowsHandoff(DeadProc(), staging, self.dest)
        with patch.object(updater, "_windows_handoff", handoff):
            ConnectionMixin._quit_for_windows_handoff(stub)
        self.assertFalse(stub._windows_handoff_committed)
        self.assertTrue(refreshed)
        self.assertFalse(staging.exists())
        self.assertTrue(any("helper exited" in m for m in messages), messages)


class GitRewriteBackupSafetyTests(GitRepoCase):
    @unittest.skipIf(os.name == "nt", "Windows symlinks require special permissions")
    def test_partial_backup_restores_relative_timeline_link(self):
        timelines = self.clone / "timelines"
        timelines.mkdir()
        link = timelines / "m1s.cactbot.txt"
        link.symlink_to("../settings.json")
        with self.assertRaises(FileNotFoundError):
            updater._preserve_untracked(self.clone, ["timelines/m1s.cactbot.txt", "timelines/missing.cactbot.txt"])
        self.assertTrue(link.is_symlink())
        self.assertTrue(link.samefile(self.saved))

    def test_failed_restore_preserves_backed_up_timelines(self):
        (self.origin / "timelines").mkdir()
        (self.origin / "timelines" / "m1s.cactbot.txt").write_text("upstream", encoding="utf-8")
        self.git(self.origin, "reset", "--soft", self.base)
        self.commit("add timeline on rewrite")
        (self.clone / "timelines").mkdir()
        local_tl = self.clone / "timelines" / "m1s.cactbot.txt"
        local_tl.write_text("user timeline", encoding="utf-8")
        real_replace = updater.os.replace
        real_run = updater.subprocess.run
        reset_calls = [0]

        def fail_second_reset(cmd, *args, **kwargs):
            if "reset" in cmd:
                reset_calls[0] += 1
                if reset_calls[0] == 2:
                    return subprocess.CompletedProcess(cmd, 1, "", "reset failed")
            return real_run(cmd, *args, **kwargs)

        def fail_restore(src, dst):
            if Path(dst) == local_tl:
                raise PermissionError("locked destination")
            return real_replace(src, dst)

        with patch.object(updater.subprocess, "run", side_effect=fail_second_reset), \
                patch.object(updater.os, "replace", side_effect=fail_restore):
            ok, _ = updater.apply_git(self.clone)
        self.assertFalse(ok)
        backups = list((self.clone / ".nyaa-timeline-backups").rglob("m1s.cactbot.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "user timeline")


if __name__ == "__main__":
    unittest.main()
