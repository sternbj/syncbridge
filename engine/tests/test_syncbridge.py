import importlib.util
import io
import json
import os
import plistlib
import shutil
import subprocess
import time
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
import unicodedata
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "syncbridge.py"
SPEC = importlib.util.spec_from_file_location("syncbridge_tested", SCRIPT)
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


REAL_NOTIFY = sync.notify


def datetime_text(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


class SyncSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.local = self.root / "local"
        self.cloud = self.root / "cloud"
        self.state = self.root / "state"
        self.local.mkdir()
        self.cloud.mkdir()
        self.state.mkdir()
        self.pair = sync.SyncPair("Test", self.local, self.cloud)
        sync.CONFIG = sync.AppConfig(
            config_path=self.root / "config.json",
            state_dir=self.state,
            state_file=self.state / "state.json",
            log_file=self.state / "sync.log",
            lock_file=self.state / "sync.lock",
            conflicts_file=self.state / "conflicts.json",
            summary_file=self.state / "summary.txt",
            exclusions_file=self.state / "activated-exclusions.json",
            pending_deletions_file=self.state / "pending-deletions.json",
            pairs=[self.pair],
            exclude_names=set(sync.DEFAULT_EXCLUDE_NAMES),
            exclude_prefixes=sync.DEFAULT_EXCLUDE_PREFIXES,
            exclude_suffixes=sync.DEFAULT_EXCLUDE_SUFFIXES,
            exclude_dirs=set(sync.DEFAULT_EXCLUDE_DIRS),
            exclude_path_patterns=sync.DEFAULT_EXCLUDE_PATH_PATTERNS,
            staged_exclusions=(),
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def write_both(self, path="file.docx", content=b"baseline"):
        for base in (self.local, self.cloud):
            target = base / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    def baseline(self):
        return sync.refresh_pair_state(self.pair, force_full=True)

    def test_bidirectional_copy_actions(self):
        actions, conflicts = sync.classify_changes(
            {"local.txt": "B", "cloud.txt": "A"},
            {"local.txt": "A", "cloud.txt": "C"},
            {"local.txt": "A", "cloud.txt": "A"},
            {"local.txt": "A", "cloud.txt": "A"},
        )
        self.assertEqual(
            actions,
            [
                ("copy_onedrive_to_local", "cloud.txt"),
                ("copy_local_to_onedrive", "local.txt"),
            ],
        )
        self.assertEqual(conflicts, [])

    def test_no_delete_really_preserves_destination_and_retries(self):
        self.write_both()
        previous = self.baseline()
        (self.local / "file.docx").unlink()

        first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertTrue((self.cloud / "file.docx").exists())
        self.assertEqual(first["deleted_onedrive_files"], [])
        self.assertEqual(first["skipped_delete_files"], ["file.docx"])
        self.assertEqual(
            first["skipped_delete_actions"],
            [("delete_onedrive", "file.docx")],
        )
        self.assertIn("file.docx", first["state"]["local"])

        second = sync.sync_pair(
            self.pair, first["state"], "test", no_delete=True, dry_run=True
        )
        self.assertEqual(second["skipped_delete_files"], ["file.docx"])

    def test_explicit_delete_propagation_still_works(self):
        self.write_both()
        previous = self.baseline()
        (self.local / "file.docx").unlink()
        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)
        self.assertFalse((self.cloud / "file.docx").exists())
        self.assertEqual(result["deleted_onedrive_files"], ["file.docx"])

    def test_local_rename_is_propagated_despite_delete_protection(self):
        self.write_both("old-name.docx", b"content")
        previous = self.baseline()
        (self.local / "old-name.docx").rename(self.local / "new-name.docx")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertFalse((self.cloud / "old-name.docx").exists())
        self.assertEqual((self.cloud / "new-name.docx").read_bytes(), b"content")
        self.assertEqual(
            result["renamed_onedrive_files"],
            [("old-name.docx", "new-name.docx")],
        )
        self.assertEqual(result["skipped_delete_files"], [])

    def test_onedrive_rename_is_propagated_despite_delete_protection(self):
        self.write_both("old-name.docx", b"content")
        previous = self.baseline()
        (self.cloud / "old-name.docx").rename(self.cloud / "new-name.docx")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertFalse((self.local / "old-name.docx").exists())
        self.assertEqual((self.local / "new-name.docx").read_bytes(), b"content")
        self.assertEqual(
            result["renamed_local_files"],
            [("old-name.docx", "new-name.docx")],
        )
        self.assertEqual(result["skipped_delete_files"], [])

    def test_rename_with_simultaneous_edit_keeps_old_name_protected(self):
        self.write_both("old-name.docx", b"old")
        previous = self.baseline()
        (self.local / "old-name.docx").rename(self.local / "new-name.docx")
        (self.local / "new-name.docx").write_bytes(b"edited")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual((self.cloud / "old-name.docx").read_bytes(), b"old")
        self.assertEqual((self.cloud / "new-name.docx").read_bytes(), b"edited")
        self.assertEqual(result["renamed_onedrive_files"], [])
        self.assertEqual(result["skipped_delete_files"], ["old-name.docx"])

    def test_ambiguous_same_content_rename_keeps_old_name_protected(self):
        self.write_both("old-name.docx", b"same")
        previous = self.baseline()
        (self.local / "old-name.docx").rename(self.local / "new-name.docx")
        (self.local / "another-new-name.docx").write_bytes(b"same")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertTrue((self.cloud / "old-name.docx").exists())
        self.assertTrue((self.cloud / "new-name.docx").exists())
        self.assertTrue((self.cloud / "another-new-name.docx").exists())
        self.assertEqual(result["renamed_onedrive_files"], [])
        self.assertEqual(result["skipped_delete_files"], ["old-name.docx"])

    def test_preexisting_duplicate_does_not_bypass_delete_protection(self):
        self.write_both("old-name.docx", b"same")
        self.write_both("existing-copy.docx", b"same")
        previous = self.baseline()
        (self.local / "old-name.docx").unlink()

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertTrue((self.cloud / "old-name.docx").exists())
        self.assertEqual(result["renamed_onedrive_files"], [])
        self.assertEqual(result["skipped_delete_files"], ["old-name.docx"])

    def test_new_matching_destination_is_finished_as_a_safe_rename(self):
        self.write_both("old-name.docx", b"content")
        previous = self.baseline()
        (self.local / "old-name.docx").rename(self.local / "new-name.docx")
        (self.cloud / "new-name.docx").write_bytes(b"content")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertFalse((self.cloud / "old-name.docx").exists())
        self.assertEqual((self.cloud / "new-name.docx").read_bytes(), b"content")
        self.assertEqual(
            result["renamed_onedrive_files"],
            [("old-name.docx", "new-name.docx")],
        )

    def test_conflict_is_not_forgotten(self):
        self.write_both(content=b"old")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"local")
        (self.cloud / "file.docx").write_bytes(b"cloud")

        first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertEqual(len(first["conflicts"]), 1)
        second = sync.sync_pair(
            self.pair, first["state"], "test", no_delete=True, dry_run=True
        )
        self.assertEqual(len(second["conflicts"]), 1)

    def copy_then_edit(self, edits):
        """Patch copy_file so each successful copy is followed by edits (saved during the run)."""

        real_copy = sync.copy_file

        def copy_and_edit(*args, **kwargs):
            copied = real_copy(*args, **kwargs)
            for path, content in edits.items():
                path.write_bytes(content)
            return copied

        return mock.patch.object(sync, "copy_file", copy_and_edit)

    def test_source_saved_again_during_the_run_is_no_conflict_next_time(self):
        self.write_both(content=b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")

        with self.copy_then_edit({self.local / "file.docx": b"v3"}):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"v2")

        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)
        self.assertEqual(second["conflicts"], [])
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"v3")

    def test_target_also_changed_after_the_copy_stays_a_conflict(self):
        self.write_both(content=b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")

        edits = {self.local / "file.docx": b"v3", self.cloud / "file.docx": b"cloud edit"}
        with self.copy_then_edit(edits):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)
        self.assertEqual(len(second["conflicts"]), 1)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"cloud edit")
        self.assertEqual((self.local / "file.docx").read_bytes(), b"v3")

    def test_target_edited_while_the_check_scan_reads_it_stays_a_conflict(self):
        self.write_both(content=b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")
        target, real_md5, edited = self.cloud / "file.docx", sync.md5_file, []

        def edit_then_hash(path):
            if Path(path) == target and not edited:
                edited.append(True)
                target.write_bytes(b"cloud edit")
            return real_md5(path)

        with mock.patch.object(sync, "md5_file", edit_then_hash):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        (self.local / "file.docx").write_bytes(b"v3")
        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)

        self.assertEqual(len(second["conflicts"]), 1)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"cloud edit")

    def test_target_set_back_to_its_old_content_right_after_the_copy_stays_a_conflict(self):
        self.write_both(content=b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")

        edits = {self.cloud / "file.docx": b"v1", self.local / "file.docx": b"v3"}
        with self.copy_then_edit(edits):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)

        self.assertEqual(len(second["conflicts"]), 1)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"v1")
        self.assertEqual((self.local / "file.docx").read_bytes(), b"v3")

    def test_target_edited_right_after_the_copy_is_copied_back_next_time(self):
        self.write_both(content=b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")

        with self.copy_then_edit({self.cloud / "file.docx": b"cloud edit"}):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)

        self.assertEqual(second["conflicts"], [])
        self.assertEqual((self.local / "file.docx").read_bytes(), b"cloud edit")

    def test_first_sync_leaves_a_file_that_arrives_during_the_conflict_dialog_alone(self):
        (self.local / "a.txt").write_bytes(b"local a")
        (self.local / "z.txt").write_bytes(b"local z")
        (self.cloud / "z.txt").write_bytes(b"cloud z")

        def file_arrives_while_asking(*args, **kwargs):
            (self.cloud / "a.txt").write_bytes(b"arrived in the cloud")
            return None

        with mock.patch.object(sync, "show_conflict_dialog", side_effect=file_arrives_while_asking):
            sync.sync_pair(self.pair, None, "test", no_delete=True, interactive=True)

        self.assertEqual((self.cloud / "a.txt").read_bytes(), b"arrived in the cloud")

    def test_first_sync_source_saved_again_during_the_run_is_no_conflict_next_time(self):
        (self.local / "file.docx").write_bytes(b"v1")

        with self.copy_then_edit({self.local / "file.docx": b"v2"}):
            first = sync.sync_pair(self.pair, None, "test", no_delete=True)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"v1")

        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)
        self.assertEqual(second["conflicts"], [])
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"v2")

    def test_edit_saved_during_version_backup_is_not_overwritten(self):
        self.write_both("file.docx", b"v1")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"v2")
        real_keep = sync.keep_version

        def keep_and_edit(pair, side, rel_path, move):
            real_keep(pair, side, rel_path, move)
            (self.cloud / "file.docx").write_bytes(b"edited during backup")

        with mock.patch.object(sync, "keep_version", side_effect=keep_and_edit):
            result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(result["errors"], 1)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"edited during backup")

    def test_fileprovider_hydration_and_metadata_only_change_do_not_break_copy_guard(self):
        # 1. Reading a cloud-only file hydrates it and changes ctime/inode: scan stores post-read signature.
        self.write_both("a.txt", b"v1")
        target = self.cloud / "a.txt"
        real_md5 = sync.md5_file
        hydrated = []

        def hydrate_on_read(path):
            digest = real_md5(path)
            if Path(path) == target and not hydrated:
                hydrated.append(True)
                tmp = target.with_name(".hydrate-tmp")
                tmp.write_bytes(b"v1")
                os.replace(tmp, target)  # new inode & ctime, identical content
            return digest

        with mock.patch.object(sync, "md5_file", side_effect=hydrate_on_read):
            scan_state, _, _ = sync.scan_pair(self.pair, {}, force_full=True)
        self.assertEqual(scan_state["onedrive_signatures"]["a.txt"], sync.file_signature(target))

        # 2. Metadata-only change between scan and copy (same content checksum) still allows copy.
        self.write_both("b.txt", b"v1")
        previous = self.baseline()
        (self.local / "b.txt").write_bytes(b"v2")
        b_cloud = self.cloud / "b.txt"
        real_copy_with_checksum = sync.copy_with_checksum

        def change_meta_then_copy(src, dst):
            tmp = b_cloud.with_name(".meta-tmp")
            tmp.write_bytes(b"v1")
            os.replace(tmp, b_cloud)  # new inode & ctime, content unchanged
            return real_copy_with_checksum(src, dst)

        with mock.patch.object(sync, "copy_with_checksum", side_effect=change_meta_then_copy):
            result = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(b_cloud.read_bytes(), b"v2")

    def test_symlink_target_is_reported_distinctly_and_never_written_through(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"secret")
        (self.local / "note.txt").write_bytes(b"new content")
        (self.cloud / "note.txt").symlink_to(outside)

        self.assertIs(sync.current_signature(self.cloud / "note.txt"), sync.SYMLINK_TARGET)
        result = sync.sync_pair(self.pair, None, "test", no_delete=True)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(outside.read_bytes(), b"secret")
        self.assertTrue((self.cloud / "note.txt").is_symlink())
        log_text = sync.CONFIG.log_file.read_text(encoding="utf-8")
        self.assertIn("link", log_text.lower())
        self.assertNotIn("changed since it was read", log_text)

        # Broken symlink is also detected and never replaced.
        (self.local / "broken.txt").write_bytes(b"x")
        (self.cloud / "broken.txt").symlink_to(self.root / "does-not-exist")
        self.assertIs(sync.current_signature(self.cloud / "broken.txt"), sync.SYMLINK_TARGET)
        self.assertFalse(sync.copy_file(self.local, self.cloud, "broken.txt", expected_target=None))
        self.assertTrue((self.cloud / "broken.txt").is_symlink())

    def test_legacy_mismatched_baseline_never_triggers_overwrite(self):
        actions, conflicts = sync.classify_changes(
            {"file.docx": "LOCAL"},
            {"file.docx": "CLOUD-NEW"},
            {"file.docx": "LOCAL"},
            {"file.docx": "CLOUD-OLD"},
        )
        self.assertEqual(actions, [])
        self.assertEqual(
            conflicts[0]["reason"], "Previous baseline was not synchronized"
        )

    def test_case_and_unicode_name_differences_become_one_conflict(self):
        local_name = "TABLETOP-ÜBUNG.md"
        cloud_name = "Tabletop-U\u0308bung.md"
        conflicts, paths = sync.find_name_mismatch_conflicts(
            {local_name: "local"}, {cloud_name: "cloud"}
        )
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(paths, {local_name, cloud_name})

    def test_identical_case_and_unicode_name_differences_are_equivalent(self):
        local_name = "TABLETOP-ÜBUNG.md"
        cloud_name = "Tabletop-U\u0308bung.md"
        conflicts, paths = sync.find_name_mismatch_conflicts(
            {local_name: "same"}, {cloud_name: "same"}
        )
        self.assertEqual(conflicts, [])
        self.assertEqual(paths, {local_name, cloud_name})

    def test_same_colliding_names_on_both_sides_are_not_a_conflict(self):
        names = {"Report.md": "a", "report.md": "b"}
        conflicts, _ = sync.find_name_mismatch_conflicts(dict(names), dict(names))
        self.assertEqual(conflicts, [])

    def test_failed_copy_is_retried(self):
        self.write_both(content=b"old")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"new")

        with mock.patch.object(sync, "copy_file", return_value=False):
            failed = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertEqual(failed["errors"], 1)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"old")

        retried = sync.sync_pair(self.pair, failed["state"], "test", no_delete=True)
        self.assertEqual(retried["errors"], 0)
        self.assertEqual((self.cloud / "file.docx").read_bytes(), b"new")

    def test_file_created_during_sync_is_not_accepted_as_baseline(self):
        self.write_both(content=b"old")
        previous = self.baseline()
        (self.local / "file.docx").write_bytes(b"new")
        original_copy = sync.copy_file

        def copy_and_create_late(*args, **kwargs):
            success = original_copy(*args, **kwargs)
            (self.local / "late.docx").write_bytes(b"late")
            return success

        with mock.patch.object(sync, "copy_file", side_effect=copy_and_create_late):
            first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertNotIn("late.docx", first["state"]["local"])
        preview = sync.sync_pair(
            self.pair, first["state"], "test", no_delete=True, dry_run=True
        )
        self.assertEqual(preview["to_onedrive_files"], ["late.docx"])

    def test_incomplete_scan_skips_pair_without_actions(self):
        self.write_both()
        previous = self.baseline()
        original_md5 = sync.md5_file

        def fail_cloud(path):
            if str(path).startswith(str(self.cloud)):
                raise PermissionError("offline placeholder")
            return original_md5(path)

        with mock.patch.object(sync, "md5_file", side_effect=fail_cloud):
            result = sync.sync_pair(
                self.pair, previous, "test", no_delete=False, force_full=True
            )
        self.assertTrue(result["skipped"])
        self.assertTrue((self.local / "file.docx").exists())
        self.assertTrue((self.cloud / "file.docx").exists())

    def test_unreadable_file_blocks_only_that_path_not_the_pair(self):
        for index in range(150):
            self.write_both(f"docs/file{index}.docx", f"content {index}".encode())
        self.write_both("bundle.bin", b"bundle")
        previous = self.baseline()
        (self.local / "docs/file0.docx").write_bytes(b"edited")
        original_md5 = sync.md5_file

        def fail_cloud_bundle(path):
            if Path(path) == self.cloud / "bundle.bin":
                raise OSError(45, "Operation not supported")
            return original_md5(path)

        with mock.patch.object(sync, "md5_file", side_effect=fail_cloud_bundle):
            result = sync.sync_pair(
                self.pair, previous, "test", no_delete=False, force_full=True
            )

        self.assertFalse(result["skipped"])
        self.assertEqual(result["to_onedrive_files"], ["docs/file0.docx"])
        self.assertEqual((self.cloud / "docs/file0.docx").read_bytes(), b"edited")
        self.assertEqual(result["unreadable_files"], ["bundle.bin"])
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["deleted_local_files"], [])
        self.assertEqual(result["skipped_delete_files"], [])
        self.assertTrue((self.local / "bundle.bin").exists())
        self.assertEqual(
            result["state"]["onedrive"]["bundle.bin"],
            previous["onedrive"]["bundle.bin"],
        )

    def test_unreadable_directory_still_skips_pair(self):
        self.write_both("private/file.docx")
        previous = self.baseline()
        locked = self.cloud / "private"
        locked.chmod(0)
        try:
            result = sync.sync_pair(self.pair, previous, "test", no_delete=False)
        finally:
            locked.chmod(0o755)
        self.assertTrue(result["skipped"])
        self.assertTrue((self.local / "private/file.docx").exists())

    def test_case_only_directory_rename_is_applied_once_and_not_repeated(self):
        probe = self.cloud / "CaseProbe"
        probe.mkdir()
        case_insensitive = (self.cloud / "caseprobe").exists()
        probe.rmdir()
        if not case_insensitive:
            self.skipTest("Requires a case-insensitive file system like APFS")

        self.write_both("internal Audits/report.pdf", b"report")
        previous = self.baseline()
        os.rename(self.local / "internal Audits", self.local / "Internal Audits")

        first = sync.sync_pair(self.pair, previous, "test", no_delete=True)
        self.assertEqual(
            first["renamed_onedrive_files"],
            [("internal Audits/report.pdf", "Internal Audits/report.pdf")],
        )
        self.assertEqual(os.listdir(self.cloud), ["Internal Audits"])

        second = sync.sync_pair(self.pair, first["state"], "test", no_delete=True)
        self.assertEqual(second["renamed_onedrive_files"], [])
        self.assertEqual(second["renamed_local_files"], [])
        self.assertEqual(second["to_onedrive_files"], [])
        self.assertEqual(second["to_local_files"], [])
        self.assertEqual(second["skipped_delete_files"], [])
        self.assertEqual(second["conflicts"], [])

    def test_dialogs_and_notifications_use_the_app_icon(self):
        icon = self.root / "AppIcon.icns"
        icon.write_bytes(b"icns")
        with mock.patch.object(sync, "APP_ICON", icon), mock.patch.object(
            sync.subprocess, "run"
        ) as run:
            run.return_value = mock.Mock(stdout="OK\n")
            sync._osascript_with_tempfile("Hello", "Title", ["OK"], "OK")
            script = run.call_args.args[0][2]
            self.assertIn(f'with icon (POSIX file "{icon}")', script)

        with mock.patch.object(sync.shutil, "which", return_value="/bin/notifier"), \
                mock.patch.object(sync.subprocess, "run") as run:
            sync.notify("Title", "Message")
            command = run.call_args.args[0]
            self.assertIn("-sender", command)
            self.assertEqual(command[command.index("-sender") + 1], sync.APP_BUNDLE_ID)
            self.assertNotIn("-execute", command)

    def test_conflict_dialog_shows_dates_sizes_and_newer_version(self):
        (self.local / "plan.xlsx").write_bytes(b"x" * 2048)
        (self.cloud / "plan.xlsx").write_bytes(b"y" * 10)
        os.utime(self.local / "plan.xlsx", (1700000000, 1700000000))
        os.utime(self.cloud / "plan.xlsx", (1700090000, 1700090000))

        text = sync.conflict_versions_text(self.pair, "plan.xlsx")

        local_line, cloud_line = text.splitlines()
        self.assertIn(datetime_text(1700000000), local_line)
        self.assertIn("2.0 KB", local_line)
        self.assertNotIn("newer", local_line)
        self.assertIn(datetime_text(1700090000), cloud_line)
        self.assertIn("10 B", cloud_line)
        self.assertIn("newer", cloud_line)

        (self.cloud / "plan.xlsx").unlink()
        self.assertIn("deleted", sync.conflict_versions_text(self.pair, "plan.xlsx"))

    def test_conflict_diff_preview_is_short_with_change_summary(self):
        (self.cloud / "app.tsx").write_text(
            "".join(f"line {i}\n" for i in range(10)), encoding="utf-8"
        )
        (self.local / "app.tsx").write_text(
            "".join(f"line {i}\n" for i in range(10))
            + "".join(f"added {i}\n" for i in range(40)),
            encoding="utf-8",
        )

        preview = sync.conflict_diff_preview(self.pair, "app.tsx", max_lines=8)

        lines = preview.splitlines()
        self.assertEqual(lines[0], "The local folder has 40 added and 0 removed line(s) vs. the other folder.")
        self.assertNotIn("+++", preview)
        self.assertNotIn("---", preview)
        self.assertLessEqual(len(lines), 1 + 8 + 1)
        self.assertIn("more line(s)", lines[-1])

    def test_missing_root_is_never_treated_as_mass_deletion(self):
        self.write_both()
        previous = self.baseline()
        self.local.rename(self.root / "local-away")
        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)
        self.assertTrue(result["skipped"])
        self.assertTrue((self.cloud / "file.docx").exists())

    def test_signature_detects_same_mtime_content_replacement(self):
        self.write_both(content=b"AAAA")
        previous = self.baseline()
        old_stat = (self.cloud / "file.docx").stat()
        (self.cloud / "file.docx").write_bytes(b"BBBB")
        os.utime(
            self.cloud / "file.docx",
            ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns),
        )

        result = sync.sync_pair(
            self.pair, previous, "test", no_delete=True, dry_run=True
        )
        self.assertEqual(result["to_local_files"], ["file.docx"])

    def test_dry_run_does_not_change_state_conflicts_or_summary(self):
        self.write_both(content=b"old")
        pair_state = self.baseline()
        sync.save_state({"Test": pair_state})
        sync.save_conflicts(
            [{"pair": "Test", "file": "existing", "reason": "existing"}]
        )
        sync.atomic_write_text(sync.CONFIG.summary_file, "existing summary")
        before = {
            path: path.read_bytes()
            for path in (
                sync.CONFIG.state_file,
                sync.CONFIG.conflicts_file,
                sync.CONFIG.summary_file,
            )
        }
        (self.local / "file.docx").write_bytes(b"new")

        sync.sync_all(dry_run=True, no_delete=True)
        after = {path: path.read_bytes() for path in before}
        self.assertEqual(before, after)

    def test_summary_caps_large_pending_delete_lists(self):
        pending = [f"folder/file-{index}.jpg" for index in range(250)]
        result = {
            "pair": self.pair,
            "skipped": False,
            "skip_reason": None,
            "to_local_files": [],
            "to_onedrive_files": [],
            "deleted_onedrive_files": [],
            "deleted_local_files": [],
            "skipped_delete_files": pending,
            "conflicts": [],
            "errors": 0,
        }
        sync.write_summary("test", [result])
        summary = sync.CONFIG.summary_file.read_text(encoding="utf-8")
        self.assertIn("Skipped deletes (250 files):", summary)
        self.assertIn("... and 150 more", summary)
        self.assertNotIn("folder/file-249.jpg", summary)

    def test_pending_deletions_are_grouped_with_staged_outputs_first(self):
        sync.CONFIG.staged_exclusions = (
            sync.StagedExclusion(
                pair="Test",
                label="Temporary generated outputs",
                pattern="generated/**",
            ),
        )
        pending = [
            sync.PendingDeletion("Test", "delete_onedrive", "other/file.txt"),
            sync.PendingDeletion("Test", "delete_onedrive", "generated/a.jpg"),
            sync.PendingDeletion("Test", "delete_onedrive", "generated/b.jpg"),
        ]

        groups = sync.group_pending_deletions(pending)

        self.assertEqual(groups[0].path, "generated")
        self.assertTrue(groups[0].recommended)
        self.assertEqual(len(groups[0].items), 2)
        self.assertEqual(groups[1].path, "other")
        self.assertFalse(groups[1].recommended)

    def test_deletion_application_requires_explicit_confirmation(self):
        with self.assertRaises(PermissionError):
            sync.apply_approved_deletions(
                [sync.PendingDeletion("Test", "delete_onedrive", "file.docx")]
            )

    def test_selected_generated_cleanup_deletes_only_selection_and_activates_exclusion(self):
        sync.CONFIG.staged_exclusions = (
            sync.StagedExclusion(
                pair="Test",
                label="Temporary generated outputs",
                pattern="generated/**",
            ),
        )
        self.write_both("generated/a.jpg", b"a")
        self.write_both("generated/b.jpg", b"b")
        self.write_both("other/keep-cloud.txt", b"keep")
        sync.save_state({"Test": self.baseline()})
        (self.local / "generated/a.jpg").unlink()
        (self.local / "generated/b.jpg").unlink()
        (self.local / "other/keep-cloud.txt").unlink()
        pending, issues = sync.plan_pending_deletions()
        sync.save_pending_deletion_snapshot(pending)
        selected = [item for item in pending if item.file.startswith("generated/")]

        deleted, failed, activated = sync.apply_approved_deletions(
            selected,
            confirmed=True,
        )

        self.assertEqual(len(deleted), 2)
        self.assertEqual(failed, [])
        self.assertFalse((self.cloud / "generated/a.jpg").exists())
        self.assertFalse((self.cloud / "generated/b.jpg").exists())
        self.assertTrue((self.cloud / "other/keep-cloud.txt").exists())
        self.assertEqual([item.label for item in activated], ["Temporary generated outputs"])
        self.assertTrue(sync.should_exclude_rel_path("generated/future.jpg"))
        saved = json.loads(sync.CONFIG.exclusions_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["patterns"], ["generated/**"])
        self.assertEqual(issues, [])

    def test_changed_deletion_plan_aborts_without_deleting(self):
        self.write_both("folder/file.docx", b"content")
        sync.save_state({"Test": self.baseline()})
        (self.local / "folder/file.docx").unlink()
        pending, issues = sync.plan_pending_deletions()
        sync.save_pending_deletion_snapshot(pending)
        self.assertEqual(issues, [])
        (self.local / "folder/file.docx").write_bytes(b"content")

        with self.assertRaisesRegex(RuntimeError, "plan changed"):
            sync.apply_approved_deletions(pending, confirmed=True)

        self.assertTrue((self.cloud / "folder/file.docx").exists())

    def test_deletion_moves_local_file_to_trash_not_unlink(self):
        self.write_both("folder/file.docx", b"keep me")
        previous = self.baseline()
        (self.cloud / "folder/file.docx").unlink()

        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)

        self.assertEqual(result["deleted_local_files"], ["folder/file.docx"])
        self.assertFalse((self.local / "folder/file.docx").exists())
        trashed = list(sync.trash_root().glob("*/Test/local/folder/file.docx"))
        self.assertEqual(len(trashed), 1)
        self.assertEqual(trashed[0].read_bytes(), b"keep me")

    def test_old_trash_batches_are_pruned(self):
        old_batch = sync.trash_root() / "2000-01-01_000000"
        new_batch = sync.trash_root() / "2999-01-01_000000"
        for batch in (old_batch, new_batch):
            (batch / "Test").mkdir(parents=True)
            (batch / "Test" / "file.docx").write_bytes(b"x")
        old_time = 946684800
        os.utime(old_batch, (old_time, old_time))

        sync.prune_trash(retention_days=30)

        self.assertFalse(old_batch.exists())
        self.assertTrue(new_batch.exists())

    def test_auto_delete_held_for_review_above_threshold(self):
        for index in range(3):
            self.write_both(f"bulk/file{index}.docx", f"c{index}".encode())
        previous = self.baseline()
        for index in range(3):
            (self.local / f"bulk/file{index}.docx").unlink()

        held = sync.sync_pair(
            self.pair, previous, "test", no_delete=False, delete_limit=2
        )
        self.assertEqual(held["deleted_onedrive_files"], [])
        self.assertEqual(len(held["skipped_delete_files"]), 3)
        for index in range(3):
            self.assertTrue((self.cloud / f"bulk/file{index}.docx").exists())

        within = sync.sync_pair(
            self.pair, previous, "test", no_delete=False, delete_limit=3
        )
        self.assertEqual(len(within["deleted_onedrive_files"]), 3)
        self.assertEqual(within["skipped_delete_files"], [])

    def test_auto_delete_ignores_backlog_already_held_for_review(self):
        self.write_both("old.docx", b"old")
        self.write_both("new.docx", b"new")
        previous = self.baseline()
        (self.local / "old.docx").unlink()
        (self.local / "new.docx").unlink()

        result = sync.sync_pair(
            self.pair,
            previous,
            "test",
            no_delete=False,
            delete_limit=1,
            held_deletions={("delete_onedrive", "old.docx")},
        )

        self.assertEqual(result["deleted_onedrive_files"], ["new.docx"])
        self.assertEqual(result["skipped_delete_files"], ["old.docx"])
        self.assertTrue((self.cloud / "old.docx").exists())

    def test_restore_pending_deletion_copies_file_back(self):
        self.write_both("folder/file.docx", b"content")
        sync.save_state({"Test": self.baseline()})
        (self.local / "folder/file.docx").unlink()
        pending, issues = sync.plan_pending_deletions()
        sync.save_pending_deletion_snapshot(pending)
        self.assertEqual(issues, [])

        restored, failed = sync.restore_pending_deletions(pending)

        self.assertEqual([item.file for item in restored], ["folder/file.docx"])
        self.assertEqual(failed, [])
        self.assertEqual((self.local / "folder/file.docx").read_bytes(), b"content")
        self.assertEqual(sync.load_pending_deletion_snapshot(), [])
        state = sync.load_state()["pairs"]["Test"]
        after = sync.sync_pair(self.pair, state, "test", no_delete=True, dry_run=True)
        self.assertEqual(after["skipped_delete_files"], [])
        self.assertEqual(after["to_onedrive_files"], [])
        self.assertEqual(after["to_local_files"], [])

    def test_deleting_last_file_removes_empty_parent_dirs(self):
        self.write_both("a/b/only.docx", b"x")
        self.write_both("a/keep.docx", b"keep")
        previous = self.baseline()
        (self.cloud / "a/b/.DS_Store").write_bytes(b"finder")
        shutil.rmtree(self.local / "a/b")

        sync.sync_pair(self.pair, previous, "test", no_delete=False)

        self.assertFalse((self.cloud / "a/b").exists())
        self.assertTrue((self.cloud / "a/keep.docx").exists())
        self.assertTrue(self.cloud.exists())

    def test_deleting_last_file_keeps_folder_that_still_exists_on_other_side(self):
        self.write_both("a/b/only.docx", b"x")
        previous = self.baseline()
        (self.local / "a/b/only.docx").unlink()

        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)
        sync.sync_pair(self.pair, result["state"], "test", no_delete=False)

        self.assertTrue((self.cloud / "a/b").is_dir())
        self.assertTrue((self.local / "a/b").is_dir())

    def test_rename_removes_emptied_source_folder(self):
        self.write_both("old folder/file.docx", b"content")
        previous = self.baseline()
        (self.local / "old folder").rename(self.local / "new folder")

        sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(os.listdir(self.cloud), ["new folder"])

    def test_sensitive_and_volatile_files_are_excluded(self):
        files = [
            ".env",
            "project/.env.local",
            "project/.claude/settings.local.json",
            "project/cache.db-shm",
            "project/build.tsbuildinfo",
            "project/.wrangler/tmp/cache.json",
        ]
        for rel_path in files:
            target = self.local / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("secret", encoding="utf-8")
        included = self.local / "customer.docx"
        included.write_bytes(b"document")

        checksums, _, _ = sync.scan_directory(self.local)
        self.assertEqual(set(checksums), {"customer.docx"})

    def test_build_artifacts_are_excluded(self):
        excluded = [
            "web/.next-qa-qms/server/page.js",
            "proto/.local-test/computer-test.txt",
            "proto/clang-cache/module.pcm",
            "proto/dist/mac/Evidence Agent.app/Contents/Info.plist",
            "Frameworks/Electron Framework.framework/Versions/A/Resources/x.pak",
        ]
        included = [
            "web/src/next-steps.md",
            "web/.nextrc",
            "Kunde/App-Konzept.docx",
            "notes/application.docx",
        ]
        for rel_path in excluded + included:
            target = self.local / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("data", encoding="utf-8")
        # OneDrive can expose a bundle as a single opaque file.
        (self.local / "Frameworks/Mantle.framework").write_text("x", encoding="utf-8")

        checksums, _, _ = sync.scan_directory(self.local)
        self.assertEqual(set(checksums), set(included))

    def appears_just_before_copy(self, target: Path):
        """Patch copy_file so a new file lands at target right after the 'is it empty?' check."""

        real_copy = sync.copy_file

        def copy_after_new_file(*args, **kwargs):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"saved meanwhile")
            return real_copy(*args, **kwargs)

        return mock.patch.object(sync, "copy_file", side_effect=copy_after_new_file)

    def test_restore_never_overwrites_a_file_that_appeared_meanwhile(self):
        self.write_both("file.docx", b"content")
        sync.save_state({"Test": self.baseline()})
        (self.local / "file.docx").unlink()
        pending, _ = sync.plan_pending_deletions()
        sync.save_pending_deletion_snapshot(pending)

        with self.appears_just_before_copy(self.local / "file.docx"):
            restored, failed = sync.restore_pending_deletions(pending)

        self.assertEqual(restored, [])
        self.assertEqual([item.file for item in failed], ["file.docx"])
        self.assertEqual((self.local / "file.docx").read_bytes(), b"saved meanwhile")

    def test_reconcile_never_overwrites_a_file_that_appeared_meanwhile(self):
        (self.local / "local-only.docx").write_bytes(b"local")
        sync.save_state({"Test": self.baseline()})
        sync.save_conflicts([{
            "pair": "Test", "file": "local-only.docx", "reason": "old drift",
            "local_hash": sync.md5_file(self.local / "local-only.docx"), "onedrive_hash": None,
        }])

        with self.appears_just_before_copy(self.cloud / "local-only.docx"):
            sync.reconcile_missing_conflicts()

        self.assertEqual((self.cloud / "local-only.docx").read_bytes(), b"saved meanwhile")

    def test_reconcile_missing_only_copies_and_never_overwrites(self):
        self.write_both("parallel-change.docx", b"old")
        self.write_both("pending-delete.docx", b"old")
        (self.local / "local-only.docx").write_bytes(b"local")
        (self.cloud / "cloud-only.docx").write_bytes(b"cloud")
        (self.local / "different.docx").write_bytes(b"local version")
        (self.cloud / "different.docx").write_bytes(b"cloud version")
        pair_state = self.baseline()
        sync.save_state({"Test": pair_state})
        (self.local / "parallel-change.docx").write_bytes(b"new local edit")
        (self.local / "pending-delete.docx").unlink()
        sync.save_conflicts(
            [
                {
                    "pair": "Test",
                    "file": "local-only.docx",
                    "reason": "old drift",
                    "local_hash": sync.md5_file(self.local / "local-only.docx"),
                    "onedrive_hash": None,
                },
                {
                    "pair": "Test",
                    "file": "cloud-only.docx",
                    "reason": "old drift",
                    "local_hash": None,
                    "onedrive_hash": sync.md5_file(self.cloud / "cloud-only.docx"),
                },
                {
                    "pair": "Test",
                    "file": "different.docx",
                    "reason": "old drift",
                    "local_hash": sync.md5_file(self.local / "different.docx"),
                    "onedrive_hash": sync.md5_file(self.cloud / "different.docx"),
                },
            ]
        )

        resolved, remaining = sync.reconcile_missing_conflicts()
        self.assertEqual(len(resolved), 2)
        self.assertEqual(len(remaining), 1)
        self.assertEqual((self.cloud / "local-only.docx").read_bytes(), b"local")
        self.assertEqual((self.local / "cloud-only.docx").read_bytes(), b"cloud")
        self.assertEqual(
            (self.cloud / "different.docx").read_bytes(), b"cloud version"
        )
        saved = sync.load_state()["pairs"]["Test"]
        old_hash = sync.hashlib.md5(b"old").hexdigest()
        self.assertEqual(saved["local"]["parallel-change.docx"], old_hash)
        self.assertEqual(saved["onedrive"]["parallel-change.docx"], old_hash)
        self.assertEqual(saved["local"]["pending-delete.docx"], old_hash)
        self.assertEqual(saved["onedrive"]["pending-delete.docx"], old_hash)


class ConflictRuleTests(unittest.TestCase):
    """Automatic conflict rules configured in the app."""

    write_both = SyncSafetyTests.write_both
    baseline = SyncSafetyTests.baseline
    tearDown = SyncSafetyTests.tearDown

    def setUp(self):
        SyncSafetyTests.setUp(self)

    def edit_both(self, name, local_time, cloud_time):
        self.write_both(name, b"base")
        previous = self.baseline()
        (self.local / name).write_bytes(b"local version")
        (self.cloud / name).write_bytes(b"cloud version")
        os.utime(self.local / name, (local_time, local_time))
        os.utime(self.cloud / name, (cloud_time, cloud_time))
        return previous

    def backups(self, side, name):
        return list(sync.trash_root().glob(f"*/Test/{side}/{name}"))

    def test_rule_newer_keeps_newer_version_and_backs_up_other(self):
        sync.CONFIG.conflict_rule = "newer"
        previous = self.edit_both("report.docx", local_time=1700090000, cloud_time=1700000000)

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["to_onedrive_files"], ["report.docx"])
        self.assertEqual((self.cloud / "report.docx").read_bytes(), b"local version")
        backup = self.backups("onedrive", "report.docx")
        self.assertEqual(len(backup), 1)
        self.assertEqual(backup[0].read_bytes(), b"cloud version")

    def test_rule_ask_keeps_conflict_open(self):
        previous = self.edit_both("report.docx", local_time=1700090000, cloud_time=1700000000)

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual((self.cloud / "report.docx").read_bytes(), b"cloud version")

    def test_rule_local_always_keeps_local(self):
        sync.CONFIG.conflict_rule = "local"
        previous = self.edit_both("report.docx", local_time=1700000000, cloud_time=1700090000)

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.cloud / "report.docx").read_bytes(), b"local version")
        self.assertEqual(len(self.backups("onedrive", "report.docx")), 1)

    def test_rule_newer_keeps_edited_file_when_other_side_deleted(self):
        sync.CONFIG.conflict_rule = "newer"
        self.write_both("plan.xlsx", b"base")
        previous = self.baseline()
        (self.local / "plan.xlsx").unlink()
        (self.cloud / "plan.xlsx").write_bytes(b"edited in cloud")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.local / "plan.xlsx").read_bytes(), b"edited in cloud")
        self.assertEqual((self.cloud / "plan.xlsx").read_bytes(), b"edited in cloud")

    def test_rule_never_deletes_when_winning_side_was_deleted(self):
        sync.CONFIG.conflict_rule = "local"
        self.write_both("plan.xlsx", b"base")
        previous = self.baseline()
        (self.local / "plan.xlsx").unlink()
        (self.cloud / "plan.xlsx").write_bytes(b"edited in cloud")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=False)

        self.assertEqual(len(result["conflicts"]), 1)
        self.assertTrue((self.cloud / "plan.xlsx").exists())

    def test_rule_newer_leaves_same_time_and_name_conflicts_open(self):
        sync.CONFIG.conflict_rule = "newer"
        previous = self.edit_both("same.docx", local_time=1700000000, cloud_time=1700000000)

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(len(result["conflicts"]), 1)
        name_conflict = {"pair": "Test", "file": "A.md", "related_file": "a.md", "reason": "x"}
        self.assertIsNone(sync.rule_decision(self.pair, name_conflict, "newer"))

    def test_conflict_rule_is_read_and_validated_from_config(self):
        path = self.root / "config.json"
        pairs = [{"name": "T", "local": str(self.local), "onedrive": str(self.cloud)}]
        path.write_text(json.dumps({"pairs": pairs, "conflict_rule": "newer"}), encoding="utf-8")
        self.assertEqual(sync.load_config(str(path)).conflict_rule, "newer")
        errors = sync.validate_config_payload({"pairs": pairs, "conflict_rule": "random"})
        self.assertTrue(any("conflict_rule" in error for error in errors))


class AppInterfaceTests(unittest.TestCase):
    """JSON interface used by the SyncBridge menu bar app."""

    write_both = SyncSafetyTests.write_both
    baseline = SyncSafetyTests.baseline
    tearDown = SyncSafetyTests.tearDown

    def setUp(self):
        SyncSafetyTests.setUp(self)
        notify = mock.patch.object(sync, "notify")
        notify.start()
        self.addCleanup(notify.stop)

    def write_config(self, **extra):
        payload = {
            "state_dir": str(self.state),
            "pairs": [
                {"name": "Test", "local": str(self.local), "onedrive": str(self.cloud)}
            ],
        }
        payload.update(extra)
        path = self.root / "config.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_status_json_reports_pairs_counts_and_last_sync(self):
        self.write_both("a.docx", b"a")
        self.write_both("b.docx", b"b")
        sync.save_state({"Test": self.baseline()})
        (self.local / "a.docx").write_bytes(b"local edit")
        (self.cloud / "a.docx").write_bytes(b"cloud edit")
        (self.local / "b.docx").unlink()
        sync.sync_all(no_delete=True)

        status = sync.status_payload()

        self.assertFalse(status["running"])
        self.assertIsNotNone(status["last_sync"])
        self.assertEqual(status["conflicts"], 1)
        self.assertEqual(status["pending_deletions"], 1)
        self.assertEqual(status["pairs"][0]["name"], "Test")
        self.assertEqual(status["pairs"][0]["local"], str(self.local))
        self.assertIn("conflict", status["last_result"])
        json.dumps(status)

    def test_list_conflicts_json_includes_version_dates_and_sizes(self):
        self.write_both("notes.md", b"base\n")
        sync.save_state({"Test": self.baseline()})
        (self.local / "notes.md").write_bytes(b"base\nlocal line\n")
        (self.cloud / "notes.md").write_bytes(b"cloud\n")
        os.utime(self.local / "notes.md", (1700090000, 1700090000))
        os.utime(self.cloud / "notes.md", (1700000000, 1700000000))
        sync.sync_all(no_delete=True)

        conflicts = sync.conflicts_payload()

        self.assertEqual(len(conflicts), 1)
        item = conflicts[0]
        self.assertEqual(item["pair"], "Test")
        self.assertEqual(item["file"], "notes.md")
        self.assertEqual(item["local"]["size"], len(b"base\nlocal line\n"))
        self.assertEqual(item["local"]["modified"], 1700090000)
        self.assertEqual(item["onedrive"]["modified"], 1700000000)
        self.assertEqual(item["newer"], "local")
        self.assertIn("added", item["diff_preview"])
        json.dumps(conflicts)

    def test_list_deletions_json_groups_items_like_review(self):
        self.write_both("folder/a.docx", b"a")
        self.write_both("folder/b.docx", b"b")
        sync.save_state({"Test": self.baseline()})
        (self.local / "folder/a.docx").unlink()
        (self.local / "folder/b.docx").unlink()
        sync.sync_all(no_delete=True)

        groups = sync.deletions_payload()

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["pair"], "Test")
        self.assertEqual(group["remaining_on"], "the other folder")
        self.assertEqual(group["path"], "folder")
        self.assertEqual(group["count"], 2)
        self.assertEqual(
            [item["file"] for item in group["items"]], ["folder/a.docx", "folder/b.docx"]
        )
        json.dumps(groups)

    def test_apply_and_restore_deletions_from_json_selection(self):
        self.write_both("gone.docx", b"gone")
        self.write_both("back.docx", b"back")
        sync.save_state({"Test": self.baseline()})
        (self.local / "gone.docx").unlink()
        (self.local / "back.docx").unlink()
        sync.sync_all(no_delete=True)
        items = {item["file"]: item for group in sync.deletions_payload() for item in group["items"]}

        with self.assertRaises(PermissionError):
            sync.apply_deletion_selection([items["gone.docx"]], "delete", confirmed=False)
        deleted = sync.apply_deletion_selection([items["gone.docx"]], "delete", confirmed=True)
        restored = sync.apply_deletion_selection([items["back.docx"]], "restore", confirmed=True)

        self.assertEqual(deleted["done"], ["gone.docx"])
        self.assertEqual(restored["done"], ["back.docx"])
        self.assertFalse((self.cloud / "gone.docx").exists())
        self.assertEqual((self.local / "back.docx").read_bytes(), b"back")
        self.assertEqual(sync.deletions_payload(), [])

    def test_resolve_batch_applies_decisions_without_full_rescan(self):
        self.write_both("keep-local.md", b"base")
        self.write_both("keep-cloud.md", b"base")
        sync.save_state({"Test": self.baseline()})
        for name in ("keep-local.md", "keep-cloud.md"):
            (self.local / name).write_bytes(b"local " + name.encode())
            (self.cloud / name).write_bytes(b"cloud " + name.encode())
        sync.sync_all(no_delete=True)
        self.assertEqual(len(sync.conflicts_payload()), 2)

        with mock.patch.object(sync, "refresh_pair_state") as full_rescan:
            result = sync.resolve_conflicts_batch(
                [
                    {"pair": "Test", "file": "keep-local.md", "keep": "local"},
                    {"pair": "Test", "file": "keep-cloud.md", "keep": "onedrive"},
                ]
            )
        full_rescan.assert_not_called()

        self.assertEqual(sorted(result["done"]), ["keep-cloud.md", "keep-local.md"])
        self.assertEqual((self.cloud / "keep-local.md").read_bytes(), b"local keep-local.md")
        self.assertEqual((self.local / "keep-cloud.md").read_bytes(), b"cloud keep-cloud.md")
        self.assertEqual(sync.conflicts_payload(), [])
        state = sync.load_state()["pairs"]["Test"]
        after = sync.sync_pair(self.pair, state, "test", no_delete=True, dry_run=True)
        self.assertEqual(after["to_onedrive_files"] + after["to_local_files"], [])
        self.assertEqual(after["conflicts"], [])

    def test_config_roundtrip_preserves_unknown_fields_and_validates_pairs(self):
        path = self.write_config(custom_field={"keep": True})
        config = sync.read_config_payload(path)
        config["pairs"].append(
            {"name": "Docs", "local": str(self.root / "docs"), "onedrive": str(self.root / "cloud-docs")}
        )
        config.pop("custom_field")

        self.assertEqual(sync.save_config_payload(config, path), [])
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["custom_field"], {"keep": True})
        self.assertEqual([pair["name"] for pair in saved["pairs"]], ["Test", "Docs"])

        before = path.read_text(encoding="utf-8")
        invalid = {
            "pairs": [
                {"name": "A", "local": str(self.local), "onedrive": str(self.cloud)},
                {"name": "A", "local": str(self.local / "sub"), "onedrive": str(self.local)},
                {"name": "", "local": "", "onedrive": str(self.cloud)},
            ],
            "auto_delete_limit": -1,
        }
        errors = sync.save_config_payload(invalid, path)
        self.assertTrue(any("duplicate" in error.lower() for error in errors))
        self.assertTrue(any("overlap" in error.lower() for error in errors))
        self.assertTrue(any("required" in error.lower() for error in errors))
        self.assertTrue(any("auto_delete_limit" in error for error in errors))
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_default_config_location_is_application_support(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SYNCBRIDGE_CONFIG", None)
            self.assertEqual(
                sync.default_config_path(),
                Path.home() / "Library/Application Support/SyncBridge/config.json",
            )
        with mock.patch.dict(os.environ, {"SYNCBRIDGE_CONFIG": str(self.root / "c.json")}):
            self.assertEqual(sync.default_config_path(), self.root / "c.json")
        path = self.root / "minimal.json"
        path.write_text(
            json.dumps({"pairs": [{"name": "T", "local": str(self.local), "onedrive": str(self.cloud)}]}),
            encoding="utf-8",
        )
        self.assertEqual(
            sync.load_config(str(path)).state_dir,
            Path.home() / "Library/Application Support/SyncBridge/state",
        )

    def test_trash_retention_and_interval_come_from_config(self):
        config = sync.load_config(
            str(self.write_config(trash_retention_days=7, sync_interval_minutes=30))
        )
        self.assertEqual(config.trash_retention_days, 7)
        self.assertEqual(config.sync_interval_minutes, 30)
        sync.CONFIG = config
        batch = sync.trash_root() / "batch"
        batch.mkdir(parents=True)
        eight_days_ago = sync.time.time() - 8 * 86400
        os.utime(batch, (eight_days_ago, eight_days_ago))
        sync.prune_trash()
        self.assertFalse(batch.exists())



def core_xml(author="", revision=1, title=""):
    """The document properties of an Office file: save details and a title."""

    return (
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<cp:lastModifiedBy>{author}</cp:lastModifiedBy><cp:revision>{revision}</cp:revision>"
        f"<dc:title>{title}</dc:title></cp:coreProperties>"
    )


def office_file(paragraphs, author="", revision=1):
    """A minimal Word file with the given paragraphs and save metadata."""

    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    return zip_file({
        "docProps/core.xml": core_xml(author, revision),
        "word/document.xml": '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>",
    })


class ConflictAnalysisTests(unittest.TestCase):
    """Suggestions for open conflicts, and the engine side of AI help and merges."""

    write_both = SyncSafetyTests.write_both
    baseline = SyncSafetyTests.baseline
    tearDown = SyncSafetyTests.tearDown
    setUp = AppInterfaceTests.setUp

    def make_conflict(self, name, local, cloud, local_time=1700090000, cloud_time=1700000000):
        self.write_both(name, b"base")
        sync.save_state({"Test": self.baseline()})
        for base, content, stamp in ((self.local, local, local_time), (self.cloud, cloud, cloud_time)):
            path = base / name
            if content is None:
                path.unlink()
                continue
            path.write_bytes(content)
            os.utime(path, (stamp, stamp))
        sync.sync_all(no_delete=True)
        self.assertEqual(len(sync.load_conflicts()), 1)

    def analysis(self, name):
        return sync.analyze_conflict(self.pair, name)

    def test_office_files_report_author_revision_and_text(self):
        path = self.root / "plan.docx"
        path.write_bytes(office_file(["Scope", "Timeline"], author="Anna", revision=14))

        info = sync.office_info(path)

        self.assertEqual(info["author"], "Anna")
        self.assertEqual(info["revision"], 14)
        self.assertEqual(info["paragraphs"], ["Scope", "Timeline"])

    def test_version_that_contains_the_other_is_suggested_with_high_confidence(self):
        self.make_conflict(
            "plan.docx",
            local=office_file(["Scope", "Timeline"], author="Me", revision=12),
            cloud=office_file(["Scope", "Timeline", "New risk section"], author="Anna", revision=14),
            local_time=1700090000,
            cloud_time=1700000000,
        )

        result = self.analysis("plan.docx")

        # OneDrive is older by time but holds everything the laptop has, plus more.
        self.assertEqual(result["suggestion"], "onedrive")
        self.assertEqual(result["confidence"], "high")
        self.assertIn("contains everything", result["reason"])
        self.assertEqual(result["onedrive_info"]["author"], "Anna")
        self.assertEqual(result["local_info"]["revision"], 12)

    def test_both_sides_with_own_changes_need_a_merge(self):
        self.make_conflict(
            "notes.md",
            local=b"intro\nlocal idea\n",
            cloud=b"intro\ncloud idea\nsecond cloud idea\n",
        )

        result = self.analysis("notes.md")

        self.assertEqual(result["suggestion"], "merge")
        self.assertIn("1", result["reason"])
        self.assertIn("2", result["reason"])
        self.assertTrue(result["mergeable"])

    def places(self):
        """Point the cloud, iCloud and external-drive roots into the test folder."""
        for name, folder in (("CLOUD_STORAGE_DIR", "CloudStorage"), ("ICLOUD_DIR", "iCloud"), ("VOLUMES_DIR", "Volumes")):
            patcher = mock.patch.object(sync, name, self.root / folder)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_places_are_named_by_where_the_folder_lives(self):
        # A general app: names come from the chosen folders, never from one user's setup.
        self.places()
        for path, name in (
            (self.root / "CloudStorage/OneDrive-Contoso/Docs", "OneDrive (Contoso)"),
            (self.root / "CloudStorage/Dropbox", "Dropbox"),
            (self.root / "iCloud/Notes", "iCloud Drive"),
            (self.root / "Volumes/Backup/Work", 'external drive "Backup"'),
            (self.root / "Users/anyone/Documents", "this Mac"),
        ):
            with self.subTest(path=path):
                self.assertEqual(sync.place_name(path), name)

    def test_two_folders_on_the_same_place_are_named_local_and_other(self):
        self.places()
        self.assertEqual(sync.side_names(self.pair), {"local": "the local folder", "onedrive": "the other folder"})

    def test_conflict_texts_name_the_real_places_not_a_laptop_or_onedrive(self):
        self.places()
        drive = self.root / "Volumes/Backup"
        drive.mkdir(parents=True)
        self.cloud.rename(drive / "cloud")
        self.cloud = drive / "cloud"
        self.pair = sync.SyncPair("Test", self.local, self.cloud)
        sync.CONFIG.pairs = [self.pair]
        cases = (
            ("plan.md", b"edited\n", None, 'deleted from external drive "Backup"'),
            ("plan.docx", office_file(["A"], author="Me"), office_file(["B"], author="Anna"),
             'version from external drive "Backup" last saved by Anna'),
            ("notes.md", b"intro\nlocal idea\n", b"intro\ncloud idea\nsecond cloud idea\n",
             'this Mac has 1 line that external drive "Backup" lacks, '
             'external drive "Backup" has 2 lines that this Mac lacks'),
        )
        for name, local, cloud, expected in cases:
            with self.subTest(name=name):
                sync.save_conflicts([])
                self.make_conflict(name, local=local, cloud=cloud)
                reason = self.analysis(name)["reason"]
                self.assertIn(expected, reason)
                self.assertNotIn("laptop", reason.lower())
                self.assertNotIn("onedrive", reason.lower())
                if name != cases[-1][0]:
                    for base in (self.local, self.cloud):
                        (base / name).unlink(missing_ok=True)
        self.assertEqual(
            sync.conflicts_payload()[0]["names"], {"local": "this Mac", "onedrive": 'external drive "Backup"'}
        )

    def test_same_text_suggests_the_newer_file_with_medium_confidence(self):
        self.make_conflict(
            "plan.docx",
            local=office_file(["Scope"], revision=3),
            cloud=office_file(["Scope"], revision=4),
            local_time=1700000000,
            cloud_time=1700090000,
        )

        result = self.analysis("plan.docx")

        self.assertEqual(result["suggestion"], "onedrive")
        self.assertEqual(result["confidence"], "medium")
        self.assertIn("same text", result["reason"])
        self.assertFalse(result["mergeable"])

    def test_files_without_readable_text_fall_back_to_newer_with_low_confidence(self):
        self.make_conflict("logo.png", local=b"\x89PNG local", cloud=b"\x89PNG cloud")

        result = self.analysis("logo.png")

        self.assertEqual(result["suggestion"], "local")
        self.assertEqual(result["confidence"], "low")

    def test_damaged_office_file_does_not_break_the_analysis(self):
        self.make_conflict("plan.docx", local=b"not a zip", cloud=office_file(["Scope"]))

        result = self.analysis("plan.docx")

        # The damaged laptop file is newer, but the intact OneDrive file is the one to keep.
        self.assertEqual(result["suggestion"], "onedrive")
        self.assertEqual(result["confidence"], "high")
        self.assertIn("damaged", result["reason"])

    def test_same_text_with_other_pictures_names_the_pictures(self):
        self.make_conflict(
            "plan.docx",
            local=word_file(["Scope"], image=b"picture one"),
            cloud=word_file(["Scope"], image=b"picture two"),
        )

        result = self.analysis("plan.docx")

        self.assertIn("pictures", result["reason"])
        self.assertNotIn("only formatting", result["reason"])

    def test_same_text_with_other_links_does_not_say_only_formatting(self):
        links = "word/_rels/document.xml.rels"
        self.make_conflict(
            "plan.docx",
            local=word_file(["Scope"], parts={links: "https://a.example"}),
            cloud=word_file(["Scope"], parts={links: "https://b.example"}),
        )

        result = self.analysis("plan.docx")

        self.assertEqual(result["confidence"], "low")
        self.assertIn("links", result["reason"])
        self.assertNotIn("only formatting", result["reason"])

    def test_date_in_the_future_is_named_and_decides_nothing(self):
        self.make_conflict(
            "plan.docx",
            local=office_file(["Scope"], revision=3),
            cloud=office_file(["Scope"], revision=4),
            cloud_time=int(time.time()) + 3600,
        )

        result = self.analysis("plan.docx")

        self.assertIsNone(result["suggestion"])
        self.assertIn("future", result["reason"])

    def test_text_that_stops_in_the_middle_of_a_line_looks_cut_off(self):
        self.make_conflict(
            "notes.md",
            local=b"intro\nthe plan",
            cloud=b"intro\nthe plan is to grow\nend\n",
        )

        result = self.analysis("notes.md")

        self.assertEqual(result["suggestion"], "onedrive")
        self.assertEqual(result["confidence"], "medium")
        self.assertIn("cut off", result["reason"])

    def test_excel_analysis_sees_changed_numbers(self):
        self.make_conflict(
            "plan.xlsx",
            local=excel_file({"A1": ("s", 0), "B1": 10}, ("Total",)),
            cloud=excel_file({"A1": ("s", 0), "B1": 99}, ("Total",)),
        )

        result = self.analysis("plan.xlsx")

        self.assertEqual(result["suggestion"], "merge")
        self.assertIn("sheet1!B1: 10", sync.document_paragraphs(self.local / "plan.xlsx"))
        self.assertIn("sheet1!A1: Total", sync.document_paragraphs(self.local / "plan.xlsx"))

    def test_edit_against_deletion_gets_no_suggestion(self):
        self.make_conflict("plan.md", local=b"edited\n", cloud=None)

        result = self.analysis("plan.md")

        self.assertIsNone(result["suggestion"])
        self.assertIn("deleted", result["reason"])

    def test_conflict_list_includes_the_analysis(self):
        self.make_conflict("notes.md", local=b"intro\nlocal\n", cloud=b"intro\ncloud\n")

        item = sync.conflicts_payload()[0]

        self.assertEqual(item["analysis"]["suggestion"], "merge")
        json.dumps(item)

    def test_texts_for_ai_contain_both_versions_and_are_shortened(self):
        self.make_conflict("notes.md", local=b"L" * 500, cloud=b"C" * 500)

        payload = sync.conflict_texts_payload("Test", "notes.md", max_chars=100)

        self.assertEqual(payload["file"], "notes.md")
        self.assertTrue(payload["local_text"].startswith("L" * 100))
        self.assertLess(len(payload["local_text"]), 200)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["names"], {"local": "the local folder", "onedrive": "the other folder"})
        self.assertTrue(payload["mergeable"])
        self.assertIn("C", payload["onedrive_text"])

    def test_texts_for_ai_read_office_documents(self):
        self.make_conflict(
            "plan.docx", local=office_file(["Scope"]), cloud=office_file(["Scope", "Risks"])
        )

        payload = sync.conflict_texts_payload("Test", "plan.docx")

        self.assertEqual(payload["onedrive_text"], "Scope\nRisks")
        self.assertFalse(payload["mergeable"])

    def test_approved_merge_is_written_to_both_sides_and_old_versions_are_kept(self):
        self.make_conflict("notes.md", local=b"intro\nlocal\n", cloud=b"intro\ncloud\n")

        result = sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": "notes.md", "keep": "merged", "merged_text": "intro\nlocal\ncloud\n"}]
        )

        self.assertEqual(result["done"], ["notes.md"])
        for base in (self.local, self.cloud):
            self.assertEqual((base / "notes.md").read_text(), "intro\nlocal\ncloud\n")
        kept = sorted(p.read_bytes() for p in sync.trash_root().rglob("notes*.md"))
        self.assertEqual(kept, [b"intro\ncloud\n", b"intro\nlocal\n"])
        self.assertEqual(sync.conflicts_payload(), [])
        state = sync.load_state()["pairs"]["Test"]
        after = sync.sync_pair(self.pair, state, "test", no_delete=True, dry_run=True)
        self.assertEqual(after["to_onedrive_files"] + after["to_local_files"], [])

    def test_merge_is_refused_for_office_files(self):
        self.make_conflict("plan.docx", local=office_file(["A"]), cloud=office_file(["B"]))

        result = sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": "plan.docx", "keep": "merged", "merged_text": "A\nB"}]
        )

        self.assertEqual(result["done"], [])
        self.assertIn("merge", result["failed"][0]["error"])
        self.assertEqual(len(sync.conflicts_payload()), 1)


if __name__ == "__main__":
    unittest.main()


class OptionTestBase(unittest.TestCase):
    """Shared setup for the FreeFileSync-style options."""

    write_both = SyncSafetyTests.write_both
    baseline = SyncSafetyTests.baseline
    tearDown = SyncSafetyTests.tearDown

    def setUp(self):
        SyncSafetyTests.setUp(self)
        notify = mock.patch.object(sync, "notify")
        notify.start()
        self.addCleanup(notify.stop)

    def use_pair(self, **options):
        self.pair = sync.SyncPair("Test", self.local, self.cloud, **options)
        sync.CONFIG.pairs = [self.pair]
        return self.pair

    def run_pair(self, previous):
        return sync.sync_pair(self.pair, previous, "test", no_delete=False)


class SyncVariantTests(OptionTestBase):
    """Two way, Mirror, Update and Custom, as in FreeFileSync."""

    def test_variant_presets_map_each_change_to_a_direction(self):
        two_way = sync.effective_directions(self.use_pair())
        self.assertEqual(two_way["local_new"], "to_onedrive")
        self.assertEqual(two_way["local_deleted"], "to_onedrive")
        self.assertEqual(two_way["onedrive_changed"], "to_local")

        mirror = sync.effective_directions(self.use_pair(variant="mirror", direction="to_onedrive"))
        self.assertEqual(set(mirror.values()), {"to_onedrive"})

        update = sync.effective_directions(self.use_pair(variant="update", direction="to_local"))
        self.assertEqual(update["onedrive_new"], "to_local")
        self.assertEqual(update["onedrive_changed"], "to_local")
        self.assertEqual(update["onedrive_deleted"], "none")
        self.assertEqual(update["local_new"], "none")

    def test_mirror_makes_onedrive_an_exact_copy_of_local(self):
        self.use_pair(variant="mirror", direction="to_onedrive")
        for name in ("edited.docx", "deleted.docx", "both.docx"):
            self.write_both(name, b"base")
        previous = self.baseline()
        (self.cloud / "edited.docx").write_bytes(b"cloud edit")
        (self.cloud / "deleted.docx").unlink()
        (self.cloud / "cloud-only.docx").write_bytes(b"new in cloud")
        (self.local / "both.docx").write_bytes(b"local edit")
        (self.cloud / "both.docx").write_bytes(b"cloud edit")

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.cloud / "edited.docx").read_bytes(), b"base")
        self.assertEqual((self.cloud / "deleted.docx").read_bytes(), b"base")
        self.assertEqual((self.cloud / "both.docx").read_bytes(), b"local edit")
        self.assertFalse((self.cloud / "cloud-only.docx").exists())
        self.assertFalse((self.local / "cloud-only.docx").exists())

    def test_update_copies_new_and_changed_files_but_never_deletes(self):
        self.use_pair(variant="update", direction="to_onedrive")
        self.write_both("kept.docx", b"base")
        self.write_both("changed.docx", b"base")
        previous = self.baseline()
        (self.local / "kept.docx").unlink()
        (self.local / "changed.docx").write_bytes(b"local edit")
        (self.local / "new.docx").write_bytes(b"new")
        (self.cloud / "cloud-only.docx").write_bytes(b"stays in cloud")

        first = self.run_pair(previous)
        second = self.run_pair(first["state"])

        self.assertEqual((self.cloud / "kept.docx").read_bytes(), b"base")
        self.assertEqual((self.cloud / "changed.docx").read_bytes(), b"local edit")
        self.assertEqual((self.cloud / "new.docx").read_bytes(), b"new")
        self.assertFalse((self.local / "cloud-only.docx").exists())
        self.assertFalse((self.local / "kept.docx").exists())
        for result in (first, second):
            self.assertEqual(result["conflicts"], [])
        self.assertEqual(second["to_onedrive_files"], [])
        self.assertEqual(second["deleted_onedrive_files"], [])

    def test_custom_directions_per_change_category(self):
        self.use_pair(
            variant="custom",
            directions={
                "local_new": "to_onedrive",
                "local_changed": "to_onedrive",
                "local_deleted": "none",
                "onedrive_new": "none",
                "onedrive_changed": "to_local",
                "onedrive_deleted": "to_local",
            },
        )
        self.write_both("removed-locally.docx", b"base")
        self.write_both("removed-in-cloud.docx", b"base")
        previous = self.baseline()
        (self.local / "removed-locally.docx").unlink()
        (self.cloud / "removed-in-cloud.docx").unlink()
        (self.cloud / "cloud-new.docx").write_bytes(b"x")

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertTrue((self.cloud / "removed-locally.docx").exists())
        self.assertFalse((self.local / "removed-in-cloud.docx").exists())
        self.assertFalse((self.local / "cloud-new.docx").exists())

    def test_opposite_directions_for_a_file_changed_on_both_sides_is_a_conflict(self):
        self.use_pair(variant="custom", directions=dict(sync.effective_directions(self.use_pair())))
        self.write_both("report.docx", b"base")
        previous = self.baseline()
        (self.local / "report.docx").write_bytes(b"local")
        (self.cloud / "report.docx").write_bytes(b"cloud")

        result = self.run_pair(previous)

        self.assertEqual(len(result["conflicts"]), 1)


class FilterTests(OptionTestBase):
    """Per-pair include/exclude, size and time span filters."""

    def test_include_and_exclude_patterns_per_pair(self):
        self.use_pair(filter=sync.PairFilter(include=("Projects/**",), exclude=("*.mov",)))
        previous = self.baseline()
        for name in ("Projects/plan.docx", "Projects/clip.mov", "Private/notes.docx"):
            (self.local / name).parent.mkdir(parents=True, exist_ok=True)
            (self.local / name).write_bytes(b"x")

        result = self.run_pair(previous)

        self.assertEqual(result["to_onedrive_files"], ["Projects/plan.docx"])
        self.assertEqual(result["conflicts"], [])

    def test_size_filter_skips_large_files_without_deleting_the_other_copy(self):
        self.use_pair(filter=sync.PairFilter(max_size_bytes=10))
        self.write_both("video.bin", b"small")
        previous = sync.refresh_pair_state(self.pair, force_full=True)
        (self.local / "video.bin").write_bytes(b"x" * 100)
        (self.local / "large-new.bin").write_bytes(b"x" * 100)

        result = self.run_pair(previous)

        self.assertEqual((self.cloud / "video.bin").read_bytes(), b"small")
        self.assertFalse((self.cloud / "large-new.bin").exists())
        self.assertEqual(result["deleted_onedrive_files"], [])
        self.assertEqual(result["conflicts"], [])

    def test_time_span_filter_syncs_only_recently_changed_files(self):
        self.use_pair(filter=sync.PairFilter(max_age_days=30))
        previous = self.baseline()
        old = datetime.now().timestamp() - 100 * 86400
        (self.local / "old.docx").write_bytes(b"old")
        os.utime(self.local / "old.docx", (old, old))
        (self.local / "recent.docx").write_bytes(b"recent")

        result = self.run_pair(previous)

        self.assertEqual(result["to_onedrive_files"], ["recent.docx"])

    def test_adding_a_filter_never_deletes_files_that_are_now_excluded(self):
        self.write_both("archive/old.docx", b"keep")
        previous = self.baseline()
        self.use_pair(filter=sync.PairFilter(exclude=("archive/**",)))

        result = self.run_pair(previous)

        self.assertTrue((self.local / "archive/old.docx").exists())
        self.assertTrue((self.cloud / "archive/old.docx").exists())
        self.assertEqual(result["deleted_local_files"] + result["deleted_onedrive_files"], [])
        self.assertNotIn("archive/old.docx", result["state"]["local"])


class DeletionHandlingTests(OptionTestBase):
    """Versioning, macOS Trash or permanent delete, for deleted and overwritten files."""

    def overwrite_in_cloud(self, name="report.docx"):
        self.write_both(name, b"old")
        previous = self.baseline()
        (self.local / name).write_bytes(b"new")
        return self.run_pair(previous)

    def test_versioning_keeps_overwritten_files_not_only_deleted_ones(self):
        self.overwrite_in_cloud()

        version = sync.trash_root() / sync.RUN_ID / "Test" / "onedrive" / "report.docx"
        self.assertEqual(version.read_bytes(), b"old")

    def test_versioning_style_timestamp_file_appends_the_time_to_the_name(self):
        sync.CONFIG.versioning_style = "timestamp_file"
        self.overwrite_in_cloud()

        version = sync.trash_root() / "Test" / "onedrive" / f"report {sync.RUN_ID}.docx"
        self.assertEqual(version.read_bytes(), b"old")

    def test_versioning_style_replace_keeps_only_the_last_version(self):
        sync.CONFIG.versioning_style = "replace"
        self.overwrite_in_cloud()

        version = sync.trash_root() / "Test" / "onedrive" / "report.docx"
        self.assertEqual(version.read_bytes(), b"old")

    def test_version_limits_keep_max_count_and_at_least_min_count(self):
        sync.CONFIG.versioning_style = "timestamp_file"
        folder = sync.trash_root() / "Test" / "local"
        folder.mkdir(parents=True)
        for day in range(1, 6):
            (folder / f"plan 2000-01-0{day}_000000.docx").write_bytes(b"x")

        sync.CONFIG.versioning_max_count = 3
        sync.prune_trash(retention_days=0)
        sync.CONFIG.versioning_min_count = 2
        sync.CONFIG.versioning_max_count = 0
        sync.prune_trash(retention_days=30)

        self.assertEqual(
            sorted(path.name for path in folder.iterdir()),
            ["plan 2000-01-04_000000.docx", "plan 2000-01-05_000000.docx"],
        )

    def test_macos_trash_moves_deleted_files_to_the_finder_trash(self):
        sync.CONFIG.deletion_handling = "trash"
        finder_trash = self.root / "Finder Trash"
        finder_trash.mkdir()
        self.write_both("file.docx", b"content")
        previous = self.baseline()
        (self.cloud / "file.docx").unlink()

        with mock.patch.object(sync, "macos_trash_dir", return_value=finder_trash):
            self.run_pair(previous)

        self.assertEqual((finder_trash / "file.docx").read_bytes(), b"content")
        self.assertFalse(sync.trash_root().exists())

    def test_permanent_deletion_keeps_no_copy(self):
        sync.CONFIG.deletion_handling = "permanent"
        self.write_both("file.docx", b"content")
        previous = self.baseline()
        (self.cloud / "file.docx").unlink()

        self.run_pair(previous)

        self.assertFalse((self.local / "file.docx").exists())
        self.assertFalse(sync.trash_root().exists())


class FailSafeCopyTests(OptionTestBase):
    def test_interrupted_copy_leaves_the_old_file_intact(self):
        self.write_both("report.docx", b"old")
        previous = self.baseline()
        (self.local / "report.docx").write_bytes(b"new")

        def broken_copy(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b"partial")
            raise OSError("disk full")

        with mock.patch.object(sync.shutil, "copyfile", side_effect=broken_copy):
            result = self.run_pair(previous)

        self.assertEqual(result["errors"], 1)
        self.assertEqual((self.cloud / "report.docx").read_bytes(), b"old")
        self.assertEqual(sorted(path.name for path in self.cloud.iterdir()), ["report.docx"])


class PreviewAndRunOptionsTests(OptionTestBase):
    """Compare/preview with per-file overrides, single-pair runs, command after sync."""

    def setUp(self):
        super().setUp()
        self.write_both("cloud-edit.docx", b"base")
        sync.save_state({"Test": self.baseline()})
        (self.local / "new.docx").write_bytes(b"new")
        (self.cloud / "cloud-edit.docx").write_bytes(b"cloud edit")

    def test_preview_lists_planned_actions_without_changing_anything(self):
        preview = sync.preview_payload()

        self.assertEqual(
            [(item["pair"], item["file"], item["action"]) for item in preview["actions"]],
            [
                ("Test", "cloud-edit.docx", "copy_onedrive_to_local"),
                ("Test", "new.docx", "copy_local_to_onedrive"),
            ],
        )
        self.assertFalse((self.cloud / "new.docx").exists())
        self.assertEqual((self.local / "cloud-edit.docx").read_bytes(), b"base")
        json.dumps(preview)

    def test_preview_prints_nothing_and_never_notifies(self):
        import contextlib
        import io

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sync.preview_payload()

        self.assertEqual(output.getvalue(), "")
        sync.notify.assert_not_called()

    def test_overrides_skip_or_reverse_single_files(self):
        sync.sync_all(
            no_delete=True,
            overrides=[
                {"pair": "Test", "file": "new.docx", "action": "skip"},
                {"pair": "Test", "file": "cloud-edit.docx", "action": "copy_local_to_onedrive"},
            ],
        )

        self.assertFalse((self.cloud / "new.docx").exists())
        self.assertEqual((self.cloud / "cloud-edit.docx").read_bytes(), b"base")
        remaining = [item["file"] for item in sync.preview_payload()["actions"]]
        self.assertEqual(remaining, ["new.docx"])

    def test_preview_overrides_are_ignored_after_folder_change_or_file_edit(self):
        preview = sync.preview_payload()
        item = next(a for a in preview["actions"] if a["file"] == "cloud-edit.docx")
        self.assertEqual(item["roots"], sync.root_identity(self.pair))
        self.assertEqual(
            item["expected"],
            {
                "local": sync.md5_file(self.local / "cloud-edit.docx"),
                "onedrive": sync.md5_file(self.cloud / "cloud-edit.docx"),
            },
        )

        # Case 1: file changed on disk since Compare -> override must NOT overwrite the newer edit.
        (self.cloud / "cloud-edit.docx").write_bytes(b"newer cloud edit")
        sync.sync_all(
            no_delete=True,
            quiet=True,
            overrides=[{
                "pair": "Test",
                "file": "cloud-edit.docx",
                "action": "copy_local_to_onedrive",
                "roots": item["roots"],
                "expected": item["expected"],
            }],
        )
        self.assertEqual((self.cloud / "cloud-edit.docx").read_bytes(), b"newer cloud edit")
        self.assertEqual((self.local / "cloud-edit.docx").read_bytes(), b"base")

        # Case 2: folder replaced after Compare -> old override must NOT overwrite a file in the new folder.
        replacement = self.root / "replacement-cloud"
        replacement.mkdir()
        (replacement / "cloud-edit.docx").write_bytes(b"other folder file")
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, replacement)]
        _, conflicts = sync.sync_all(
            no_delete=True,
            quiet=True,
            overrides=[{
                "pair": "Test",
                "file": "cloud-edit.docx",
                "action": "copy_local_to_onedrive",
                "roots": item["roots"],
                "expected": item["expected"],
            }],
        )
        self.assertEqual((replacement / "cloud-edit.docx").read_bytes(), b"other folder file")
        self.assertTrue(any(c["file"] == "cloud-edit.docx" for c in conflicts))

    def test_first_sync_honours_explicit_delete_override_and_refuses_two_sided_delete(self):
        # Fresh first sync (no saved state).
        sync.CONFIG.state_file.unlink()
        (self.local / "drop-me.txt").write_bytes(b"unwanted")
        (self.local / "both.txt").write_bytes(b"local version")
        (self.cloud / "both.txt").write_bytes(b"cloud version")
        preview = sync.preview_payload()
        drop = next(a for a in preview["actions"] if a["file"] == "drop-me.txt")
        both = next(c for c in preview["conflicts"] if c["file"] == "both.txt")

        results, conflicts = sync.sync_all(
            no_delete=False,
            quiet=True,
            overrides=[
                {
                    "pair": "Test",
                    "file": "drop-me.txt",
                    "action": "delete_local",
                    "roots": drop["roots"],
                    "expected": drop["expected"],
                },
                {
                    "pair": "Test",
                    "file": "both.txt",
                    "action": "delete_local",
                    "roots": both["roots"],
                    "expected": both["expected"],
                },
            ],
        )

        # One-sided explicit delete is honoured and not copied on the next sync.
        self.assertFalse((self.local / "drop-me.txt").exists())
        self.assertFalse((self.cloud / "drop-me.txt").exists())
        self.assertEqual(results[0]["deleted_local_files"], ["drop-me.txt"])

        # Two-sided delete on first sync is refused visibly, leaving both files and the conflict open.
        self.assertEqual((self.local / "both.txt").read_bytes(), b"local version")
        self.assertEqual((self.cloud / "both.txt").read_bytes(), b"cloud version")
        self.assertGreaterEqual(results[0]["errors"], 1)
        self.assertTrue(any(c["file"] == "both.txt" for c in conflicts))

        # Next sync does not resurrect/copy drop-me.txt.
        sync.sync_all(no_delete=False, quiet=True)
        self.assertFalse((self.local / "drop-me.txt").exists())
        self.assertFalse((self.cloud / "drop-me.txt").exists())

    def test_sync_can_run_for_selected_pairs_only(self):
        other_local, other_cloud = self.root / "other-local", self.root / "other-cloud"
        other_local.mkdir()
        other_cloud.mkdir()
        (other_local / "x.docx").write_bytes(b"x")
        sync.CONFIG.pairs = [self.pair, sync.SyncPair("Other", other_local, other_cloud)]

        sync.sync_all(no_delete=True, pair_names=["Other"])

        self.assertTrue((other_cloud / "x.docx").exists())
        self.assertFalse((self.cloud / "new.docx").exists())
        self.assertIn("Test", sync.load_state()["pairs"])

    def test_command_after_sync_runs_with_status_file(self):
        sync.CONFIG.run_after_sync = "say done"
        with mock.patch.object(sync.subprocess, "run") as run:
            sync.sync_all(no_delete=True)
            sync.sync_all(dry_run=True)

        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "say done")
        self.assertTrue(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["env"]["SYNCBRIDGE_STATUS"], str(sync.status_file()))


class OptionConfigTests(OptionTestBase):
    def pairs(self, **options):
        return [{"name": "T", "local": str(self.local), "onedrive": str(self.cloud), **options}]

    def test_pair_options_are_loaded_from_config(self):
        path = self.root / "config.json"
        path.write_text(json.dumps({
            "pairs": self.pairs(
                variant="update",
                direction="to_onedrive",
                filter={"exclude": ["*.mov"], "max_size_bytes": 1000, "max_age_days": 7},
            ),
            "deletion_handling": "versioning",
            "versioning_style": "timestamp_file",
            "versioning_max_count": 10,
            "versioning_min_count": 1,
            "run_after_sync": "echo ok",
        }), encoding="utf-8")

        config = sync.load_config(str(path))

        pair = config.pairs[0]
        self.assertEqual((pair.variant, pair.direction), ("update", "to_onedrive"))
        self.assertEqual(pair.filter, sync.PairFilter(exclude=("*.mov",), max_size_bytes=1000, max_age_days=7))
        self.assertEqual(config.versioning_style, "timestamp_file")
        self.assertEqual((config.versioning_max_count, config.versioning_min_count), (10, 1))
        self.assertEqual(config.run_after_sync, "echo ok")

    def test_invalid_options_are_rejected(self):
        cases = [
            ({"pairs": self.pairs(variant="sideways")}, "variant"),
            ({"pairs": self.pairs(variant="mirror")}, "direction"),
            ({"pairs": self.pairs(variant="custom", directions={"local_new": "up"})}, "directions"),
            ({"pairs": self.pairs(filter={"max_size_bytes": -1})}, "max_size_bytes"),
            ({"pairs": self.pairs(), "deletion_handling": "shred"}, "deletion_handling"),
            ({"pairs": self.pairs(), "versioning_style": "zip"}, "versioning_style"),
        ]
        for payload, field in cases:
            with self.subTest(field=field):
                errors = sync.validate_config_payload(payload)
                self.assertTrue(any(field in error for error in errors), errors)


class AppIntegrationTests(OptionTestBase):
    def test_status_lists_counts_and_options_per_pair(self):
        self.use_pair(variant="update", direction="to_onedrive")
        sync.save_conflicts([{"pair": "Test", "file": "a.docx", "reason": "x"}])
        sync.save_pending_deletion_snapshot(
            [sync.PendingDeletion("Test", "delete_onedrive", "b.docx")]
        )

        pair = sync.status_payload()["pairs"][0]

        self.assertEqual((pair["conflicts"], pair["pending_deletions"]), (1, 1))
        self.assertEqual((pair["variant"], pair["direction"]), ("update", "to_onedrive"))

    def test_notifications_are_handed_to_the_app_so_they_show_its_icon(self):
        with mock.patch.dict(os.environ, {"SYNCBRIDGE_APP_NOTIFICATIONS": "1"}), \
                mock.patch.object(sync.subprocess, "run") as run, \
                mock.patch("builtins.print") as printed:
            REAL_NOTIFY("Sync Complete", "1 synced")

        run.assert_not_called()
        line = printed.call_args.args[0]
        self.assertTrue(line.startswith(sync.APP_NOTIFICATION_PREFIX))
        self.assertEqual(
            json.loads(line[len(sync.APP_NOTIFICATION_PREFIX):]),
            {"title": "Sync Complete", "message": "1 synced", "open": "summary"},
        )

    def test_new_conflict_notification_opens_the_conflicts_window_when_clicked(self):
        self.write_both("both.docx", b"base")
        sync.save_state({"Test": self.baseline()})
        (self.local / "both.docx").write_bytes(b"local edit")
        (self.cloud / "both.docx").write_bytes(b"cloud edit")
        sync.CONFIG.conflict_rule = "ask"

        sync.sync_all(no_delete=True)

        title, message = sync.notify.call_args.args[:2]
        self.assertIn("conflict", title.lower())
        self.assertEqual(sync.notify.call_args.kwargs.get("open"), "conflicts")


class EmptyFolderTests(OptionTestBase):
    """Empty folders are synced like files: created, removed and filtered."""

    def setUp(self):
        super().setUp()
        self.use_pair()
        self.write_both("Project/notes.docx", b"base")

    def test_empty_folder_created_on_one_side_is_created_on_the_other(self):
        previous = self.baseline()
        (self.local / "Project" / "01_Audits").mkdir()
        (self.cloud / "Cloud Only" / "Inbox").mkdir(parents=True)

        result = self.run_pair(previous)

        self.assertTrue((self.cloud / "Project" / "01_Audits").is_dir())
        self.assertTrue((self.local / "Cloud Only" / "Inbox").is_dir())
        self.assertEqual(result["created_onedrive_dirs"], ["Project/01_Audits"])
        self.assertEqual(result["created_local_dirs"], ["Cloud Only", "Cloud Only/Inbox"])
        self.assertIn("Project/01_Audits", result["state"]["onedrive_dirs"])

    def test_brand_new_pair_creates_empty_folders_both_ways(self):
        (self.local / "Local Empty").mkdir()
        (self.cloud / "Cloud Empty").mkdir()

        self.run_pair(None)

        self.assertTrue((self.cloud / "Local Empty").is_dir())
        self.assertTrue((self.local / "Cloud Empty").is_dir())

    def test_first_run_after_update_only_creates_folders(self):
        previous = self.baseline()
        for key in ("local_dirs", "onedrive_dirs"):
            previous.pop(key, None)  # state written by an older version
        (self.local / "Template" / "02_Norm_Gap").mkdir(parents=True)
        (self.cloud / "Old Empty").mkdir()

        result = self.run_pair(previous)
        second = self.run_pair(result["state"])

        # Laptop folders go to OneDrive; old empty OneDrive leftovers stay
        # where they are and are not copied to the laptop.
        self.assertTrue((self.cloud / "Template" / "02_Norm_Gap").is_dir())
        self.assertTrue((self.cloud / "Old Empty").is_dir())
        self.assertFalse((self.local / "Old Empty").exists())
        self.assertEqual(result["deleted_onedrive_dirs"] + result["deleted_local_dirs"], [])
        self.assertEqual(second["created_local_dirs"] + second["created_onedrive_dirs"], [])

    def test_deleted_empty_folder_is_removed_on_the_other_side(self):
        for base in (self.local, self.cloud):
            (base / "Project" / "Drafts").mkdir()
            (base / "Project" / "Drafts" / ".DS_Store").write_bytes(b"finder")
        previous = self.baseline()
        shutil.rmtree(self.local / "Project" / "Drafts")

        result = self.run_pair(previous)

        self.assertFalse((self.cloud / "Project" / "Drafts").exists())
        self.assertEqual(result["deleted_onedrive_dirs"], ["Project/Drafts"])
        second = self.run_pair(result["state"])
        self.assertFalse((self.local / "Project" / "Drafts").exists())
        self.assertEqual(second["created_local_dirs"], [])

    def test_folder_with_files_on_the_other_side_is_never_removed(self):
        for base in (self.local, self.cloud):
            (base / "Project" / "Shared").mkdir()
        previous = self.baseline()
        (self.local / "Project" / "Shared").rmdir()
        (self.cloud / "Project" / "Shared" / "new.docx").write_bytes(b"new in cloud")

        result = self.run_pair(previous)

        self.assertTrue((self.cloud / "Project" / "Shared" / "new.docx").exists())
        self.assertEqual(result["deleted_onedrive_dirs"], [])

    def test_case_only_folder_rename_never_deletes_the_folder(self):
        for base in (self.local, self.cloud):
            (base / "Project" / "Archive").mkdir()
        previous = self.baseline()
        (self.local / "Project" / "Archive").rename(self.local / "Project" / "archive")

        result = self.run_pair(previous)

        self.assertEqual(result["deleted_onedrive_dirs"], [])
        self.assertTrue(any(
            name.lower() == "archive" for name in os.listdir(self.cloud / "Project")
        ))

    def test_excluded_and_filtered_folders_are_not_created(self):
        self.use_pair(filter=sync.PairFilter(exclude=["Project/private/**"]))
        previous = self.baseline()
        (self.local / "node_modules").mkdir()
        (self.local / "Project" / "private").mkdir()

        result = self.run_pair(previous)

        self.assertFalse((self.cloud / "node_modules").exists())
        self.assertFalse((self.cloud / "Project" / "private").exists())
        self.assertEqual(result["created_onedrive_dirs"], [])

    def test_one_way_variants_create_folders_only_in_their_direction(self):
        self.use_pair(variant="update", direction="to_onedrive")
        for base in (self.local, self.cloud):
            (base / "Kept").mkdir()
        previous = self.baseline()
        (self.local / "Kept").rmdir()
        (self.local / "New Local").mkdir()
        (self.cloud / "New Cloud").mkdir()

        result = self.run_pair(previous)

        self.assertTrue((self.cloud / "New Local").is_dir())
        self.assertFalse((self.local / "New Cloud").exists())
        self.assertTrue((self.cloud / "Kept").is_dir())
        self.assertEqual(result["deleted_onedrive_dirs"], [])

    def test_dry_run_and_preview_list_folder_actions_without_changes(self):
        sync.save_state({"Test": self.baseline()})
        (self.local / "Planned").mkdir()

        dry = sync.sync_pair(self.pair, sync.load_state()["pairs"]["Test"], "test", dry_run=True)
        preview = sync.preview_payload()

        self.assertEqual(dry["created_onedrive_dirs"], ["Planned"])
        self.assertIn(
            ("Test", "Planned", "create_folder_onedrive"),
            [(item["pair"], item["file"], item["action"]) for item in preview["actions"]],
        )
        self.assertFalse((self.cloud / "Planned").exists())

    def test_folder_holding_files_is_left_to_the_file_sync(self):
        """A folder whose files wait for review is not recreated empty on the other side."""
        self.write_both("Old/report.docx", b"base")
        previous = self.baseline()
        for key in ("local_dirs", "onedrive_dirs"):
            previous.pop(key)  # first run after the update
        shutil.rmtree(self.local / "Old")

        result = sync.sync_pair(self.pair, previous, "test", no_delete=True)

        self.assertEqual(result["skipped_delete_files"], ["Old/report.docx"])
        self.assertFalse((self.local / "Old").exists())
        self.assertEqual(result["created_local_dirs"], [])


class LockWaitTests(OptionTestBase):
    """App commands (resolve, apply deletions) wait for a running sync."""

    def test_app_command_waits_for_a_running_sync_instead_of_failing(self):
        import threading

        running_sync = sync.acquire_lock()
        threading.Timer(0.3, sync.release_lock, args=[running_sync]).start()

        with mock.patch("builtins.print") as printed:
            code = sync.run_locked(lambda: {"done": ["a.docx"]}, wait_seconds=5)

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(printed.call_args.args[0]), {"done": ["a.docx"]})

    def test_app_command_reports_busy_after_waiting_too_long(self):
        running_sync = sync.acquire_lock()
        self.addCleanup(sync.release_lock, running_sync)

        with mock.patch("builtins.print") as printed:
            code = sync.run_locked(lambda: {"done": []}, wait_seconds=0.2)

        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(printed.call_args.args[0]))


class FolderRuleTests(OptionTestBase):
    """Fixed rules: protected folders, per-folder conflict rules and author priority."""

    def rules(self, *rules, authors=()):
        sync.CONFIG.folder_rules = tuple(sync.FolderRule(pattern, rule) for pattern, rule in rules)
        sync.CONFIG.author_priority = tuple(authors)

    def edit_both(self, name, local, cloud, local_time=1700000000, cloud_time=1700090000):
        self.write_both(name, b"base")
        previous = self.baseline()
        (self.local / name).write_bytes(local)
        (self.cloud / name).write_bytes(cloud)
        os.utime(self.local / name, (local_time, local_time))
        os.utime(self.cloud / name, (cloud_time, cloud_time))
        return previous

    def edit_both_office(self, name, local_author, cloud_author):
        return self.edit_both(
            name,
            office_file(["base", "local"], author=local_author),
            office_file(["base", "cloud"], author=cloud_author),
        )

    def backups(self, side, name):
        return list(sync.trash_root().glob(f"*/Test/{side}/{name}"))

    # Protected folders

    def test_protected_file_deleted_on_onedrive_is_restored_there(self):
        self.rules(("Clients/**", "protect"))
        self.write_both("Clients/plan.docx", b"keep me")
        previous = self.baseline()
        (self.cloud / "Clients/plan.docx").unlink()

        result = self.run_pair(previous)

        self.assertEqual((self.local / "Clients/plan.docx").read_bytes(), b"keep me")
        self.assertEqual((self.cloud / "Clients/plan.docx").read_bytes(), b"keep me")
        self.assertEqual(result["to_onedrive_files"], ["Clients/plan.docx"])
        self.assertEqual(result["deleted_local_files"], [])

    def test_protected_file_deleted_locally_is_restored_locally(self):
        self.rules(("Clients/**", "protect"))
        self.write_both("Clients/plan.docx", b"keep me")
        previous = self.baseline()
        (self.local / "Clients/plan.docx").unlink()

        result = self.run_pair(previous)

        self.assertEqual((self.local / "Clients/plan.docx").read_bytes(), b"keep me")
        self.assertEqual(result["to_local_files"], ["Clients/plan.docx"])
        self.assertEqual(result["deleted_onedrive_files"], [])

    def test_protected_file_deleted_and_edited_keeps_the_edit_without_conflict(self):
        self.rules(("Clients/**", "protect"))
        self.write_both("Clients/plan.docx", b"base")
        previous = self.baseline()
        (self.cloud / "Clients/plan.docx").unlink()
        (self.local / "Clients/plan.docx").write_bytes(b"edited")

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.cloud / "Clients/plan.docx").read_bytes(), b"edited")
        self.assertEqual((self.local / "Clients/plan.docx").read_bytes(), b"edited")

    def test_deletions_outside_protected_folders_work_as_before(self):
        self.rules(("Clients/**", "protect"))
        self.write_both("Notes/old.txt", b"old")
        previous = self.baseline()
        (self.cloud / "Notes/old.txt").unlink()

        result = self.run_pair(previous)

        self.assertFalse((self.local / "Notes/old.txt").exists())
        self.assertEqual(result["deleted_local_files"], ["Notes/old.txt"])

    def test_large_deletion_batch_in_protected_folder_is_restored_not_held(self):
        self.rules(("Clients/**", "protect"))
        names = [f"Clients/file{index}.docx" for index in range(3)]
        for name in names:
            self.write_both(name, b"keep")
        previous = self.baseline()
        for name in names:
            (self.cloud / name).unlink()

        result = sync.sync_pair(self.pair, previous, "test", no_delete=False, delete_limit=1)

        self.assertEqual(result["skipped_delete_files"], [])
        self.assertEqual(sorted(result["to_onedrive_files"]), names)
        for name in names:
            self.assertTrue((self.cloud / name).exists())

    # Author priority (Office files)

    def test_author_priority_keeps_the_higher_ranked_authors_version(self):
        self.rules(authors=("Alice Example", "Bob Example"))
        previous = self.edit_both_office("report.docx", "Bob Example", "Alice Example")

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["to_local_files"], ["report.docx"])
        self.assertIn("cloud", sync.office_info(self.local / "report.docx")["paragraphs"])
        self.assertEqual(len(self.backups("local", "report.docx")), 1)

    def test_author_priority_reads_only_the_save_metadata(self):
        self.rules(authors=("Alice Example", "Bob Example"))
        broken_sheet = {"xl/worksheets/sheet1.xml": "<worksheet><unclosed>"}
        local, cloud = (
            zip_file({"docProps/core.xml": core_xml(author), **broken_sheet})
            for author in ("Bob Example", "Alice Example")
        )
        previous = self.edit_both("budget.xlsx", local, cloud)

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.local / "budget.xlsx").read_bytes(), cloud)

    def test_author_priority_never_keeps_a_damaged_version(self):
        self.rules(authors=("Alice Example", "Bob Example"))
        damaged = office_file(["Scope"], author="Alice Example").replace(b"Scope", b"Scopf")
        previous = self.edit_both("report.docx", office_file(["Scope"], author="Bob Example"), damaged)

        result = self.run_pair(previous)

        self.assertEqual(len(result["conflicts"]), 1)

    def test_author_priority_with_the_same_author_leaves_the_conflict_open(self):
        self.rules(authors=("Alice Example", "Bob Example"))
        previous = self.edit_both_office("report.docx", "Alice Example", "Alice Example")

        result = self.run_pair(previous)

        self.assertEqual(len(result["conflicts"]), 1)

    def test_author_priority_ignores_unknown_authors_and_non_office_files(self):
        self.rules(authors=("Alice Example", "Bob Example"))

        def open_conflicts(previous):
            return [conflict["file"] for conflict in self.run_pair(previous)["conflicts"]]

        one_unknown = self.edit_both_office("report.docx", "Carol Example", "Alice Example")
        self.assertIn("report.docx", open_conflicts(one_unknown))
        both_unknown = self.edit_both_office("memo.docx", "Carol Example", "Dave Example")
        self.assertIn("memo.docx", open_conflicts(both_unknown))
        text = self.edit_both("notes.txt", b"local", b"cloud")
        self.assertIn("notes.txt", open_conflicts(text))

    def test_author_priority_does_not_decide_delete_versus_edit(self):
        self.rules(authors=("Alice Example", "Bob Example"))
        self.write_both("report.docx", office_file(["base"], author="Bob Example"))
        previous = self.baseline()
        (self.local / "report.docx").unlink()
        (self.cloud / "report.docx").write_bytes(office_file(["edited"], author="Alice Example"))

        result = self.run_pair(previous)

        self.assertEqual(len(result["conflicts"]), 1)
        self.assertFalse((self.local / "report.docx").exists())

    # Per-folder conflict rules

    def test_folder_rule_keep_local_wins_inside_its_folder_only_and_before_authors(self):
        self.rules(("Drafts/**", "keep_local"), authors=("Alice Example", "Bob Example"))
        inside = self.edit_both_office("Drafts/a.docx", "Bob Example", "Alice Example")
        result = self.run_pair(inside)
        self.assertEqual(result["conflicts"], [])
        self.assertIn("local", sync.office_info(self.cloud / "Drafts/a.docx")["paragraphs"])

        outside = self.edit_both("Other/b.txt", b"local", b"cloud")
        self.assertEqual(len(self.run_pair(outside)["conflicts"]), 1)

    def test_folder_rule_keep_onedrive_never_deletes(self):
        self.rules(("Client/**", "keep_onedrive"))
        edited = self.edit_both("Client/a.txt", b"local", b"cloud")
        self.assertEqual(self.run_pair(edited)["conflicts"], [])
        self.assertEqual((self.local / "Client/a.txt").read_bytes(), b"cloud")

        self.write_both("Client/b.txt", b"base")
        previous = self.baseline()
        (self.cloud / "Client/b.txt").unlink()
        (self.local / "Client/b.txt").write_bytes(b"edited")
        self.assertEqual(len(self.run_pair(previous)["conflicts"]), 1)
        self.assertTrue((self.local / "Client/b.txt").exists())

    def test_folder_rule_keep_newer(self):
        self.rules(("Work/**", "keep_newer"))
        previous = self.edit_both("Work/a.txt", b"local", b"cloud", local_time=1700090000, cloud_time=1700000000)

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.cloud / "Work/a.txt").read_bytes(), b"local")

    def test_folder_rule_keep_older(self):
        self.rules(("Archive/**", "keep_older"))
        previous = self.edit_both("Archive/a.txt", b"local", b"cloud", local_time=1700090000, cloud_time=1700000000)

        result = self.run_pair(previous)

        self.assertEqual(result["conflicts"], [])
        self.assertEqual((self.local / "Archive/a.txt").read_bytes(), b"cloud")

    # Config

    def test_rules_are_read_and_validated_from_config(self):
        path = self.root / "config.json"
        pairs = [{"name": "T", "local": str(self.local), "onedrive": str(self.cloud)}]
        rules = [{"pattern": "Clients/**", "rule": "protect"}, {"pattern": "Archive/**", "rule": "keep_older"}]
        path.write_text(
            json.dumps({"pairs": pairs, "folder_rules": rules, "author_priority": ["Alice Example"]}),
            encoding="utf-8",
        )
        config = sync.load_config(str(path))
        self.assertEqual(
            config.folder_rules,
            (sync.FolderRule("Clients/**", "protect"), sync.FolderRule("Archive/**", "keep_older")),
        )
        self.assertEqual(config.author_priority, ("Alice Example",))

        for payload, field in (
            ({"folder_rules": [{"pattern": "X/**", "rule": "random"}]}, "folder_rules"),
            ({"folder_rules": [{"pattern": " ", "rule": "protect"}]}, "folder_rules"),
            ({"author_priority": ["Alice", " "]}, "author_priority"),
        ):
            errors = sync.validate_config_payload({"pairs": pairs, **payload})
            self.assertTrue(any(field in error for error in errors), (payload, errors))


def zip_file(parts, compression=zipfile.ZIP_STORED):
    """An Office-style package with the given parts (name -> text or bytes)."""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def excel_file(cells, strings=()):
    """A minimal Excel file: cells maps a reference to a number, "=formula" or (cell type, value),
    e.g. ("s", string index) or ("b", 1) for TRUE."""

    def cell(reference, value):
        if isinstance(value, tuple):
            return f'<c r="{reference}" t="{value[0]}"><v>{value[1]}</v></c>'
        if str(value).startswith("="):
            return f'<c r="{reference}"><f>{value[1:]}</f><v>0</v></c>'
        return f'<c r="{reference}"><v>{value}</v></c>'

    namespace = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    return zip_file({
        "xl/sharedStrings.xml": f"<sst {namespace}>" + "".join(f"<si><t>{text}</t></si>" for text in strings) + "</sst>",
        "xl/worksheets/sheet1.xml": f"<worksheet {namespace}><sheetData><row>"
        + "".join(cell(reference, value) for reference, value in cells.items())
        + "</row></sheetData></worksheet>",
    })


def word_file(paragraphs, header="", image=b"", revision=1, parts=None):
    """A Word file with a header and an embedded image next to the body text, plus any other parts."""

    extra = parts or {}
    namespace = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    parts = {
        "docProps/core.xml": core_xml(revision=revision),
        "word/document.xml": f"<w:document {namespace}><w:body>{body}</w:body></w:document>",
        "word/header1.xml": f"<w:hdr {namespace}><w:p><w:r><w:t>{header}</w:t></w:r></w:p></w:hdr>",
    }
    if image:
        parts["word/media/image1.png"] = image
    return zip_file({**parts, **extra})


class SafeRuleTests(OptionTestBase):
    """The conflict rule "safe": decide only where no content can be lost, leave the rest open."""

    edit_both = FolderRuleTests.edit_both
    backups = FolderRuleTests.backups
    OLD, NEW = 1700000000, 1700090000
    PNG = b"\x89PNG\r\n\x1a\n picture data \x00\x00\x00\x00IEND\xaeB`\x82"
    LZMA_ZIP = zip_file({"report.txt": "quarterly figures " * 50}, zipfile.ZIP_LZMA)

    def setUp(self):
        super().setUp()
        sync.CONFIG.conflict_rule = "safe"

    def resolve(self, name, local, cloud, local_time=OLD, cloud_time=NEW):
        """Runs a sync with this conflict; returns the kept side, or None if it stays open."""

        previous = self.edit_both(name, local, cloud, local_time, cloud_time)
        result = self.run_pair(previous)
        if any(conflict["file"] == name for conflict in result["conflicts"]):
            self.assertEqual((self.local / name).read_bytes(), local)
            self.assertEqual((self.cloud / name).read_bytes(), cloud)
            return None
        kept = (self.local / name).read_bytes()
        self.assertEqual(kept, (self.cloud / name).read_bytes())
        side = "local" if kept == local else "onedrive"
        # The overwritten version is kept, as for every rule.
        self.assertEqual(len(self.backups("onedrive" if side == "local" else "local", name)), 1)
        return side

    def test_same_text_with_other_formatting_keeps_the_newer_version(self):
        local = office_file(["Scope", "Timeline"], revision=3)
        cloud = office_file(["Scope", "Timeline"], revision=4)
        self.assertEqual(self.resolve("plan.docx", local, cloud), "onedrive")

    def test_same_content_saved_in_the_same_second_stays_open(self):
        local = office_file(["Scope"], revision=3)
        cloud = office_file(["Scope"], revision=4)
        self.assertIsNone(self.resolve("plan.docx", local, cloud, local_time=self.OLD, cloud_time=self.OLD))

    def test_newer_version_that_only_adds_content_is_kept(self):
        local = b"intro\nplan\nnew risk\nnew owner\n"
        self.assertEqual(self.resolve("notes.md", local, b"intro\nplan\n", self.NEW, self.OLD), "local")

    def test_older_version_with_more_content_stays_open(self):
        # The newer side may have removed the lines on purpose.
        self.assertIsNone(self.resolve("notes.md", b"intro\nplan\nrisk\n", b"intro\nplan\n"))

    def test_own_changes_on_both_sides_stay_open(self):
        self.assertIsNone(self.resolve("notes.md", b"intro\nlocal idea\n", b"intro\ncloud idea\n"))

    def test_reordered_or_repeated_lines_stay_open(self):
        self.assertIsNone(self.resolve("a.md", b"one\ntwo\nthree\n", b"two\none\nthree\nfour\n"))
        self.assertIsNone(self.resolve("b.md", b"one\none\ntwo\n", b"one\ntwo\n"))

    def test_line_endings_and_bom_do_not_count(self):
        local = "﻿Title\r\n\r\nCafé text\r\n".encode()
        cloud = "Title\n\nCafé text\n".encode()
        self.assertEqual(self.resolve("notes.md", local, cloud), "onedrive")

    def test_line_endings_and_bom_count_in_scripts_and_code(self):
        # A CRLF shell script no longer runs; a BOM before "#!" breaks it too.
        self.assertIsNone(self.resolve("run.sh", b"#!/bin/sh\necho hi\n", b"#!/bin/sh\r\necho hi\r\n"))
        self.assertIsNone(self.resolve("tool.py", b"print(1)\n", b"print(1)\r\n"))
        self.assertIsNone(self.resolve("run.md", b"#!/bin/sh\necho\n", b"\xef\xbb\xbf#!/bin/sh\necho\n"))

    def test_the_way_accents_are_stored_counts(self):
        # In code the two forms are different strings; treating them as the same overwrote one.
        for name in ("script.py", "notes.md"):
            with self.subTest(name=name):
                local = ('s = "' + unicodedata.normalize("NFD", "é") + '"\n').encode()
                cloud = ('s = "' + unicodedata.normalize("NFC", "é") + '"\n').encode()
                self.assertIsNone(self.resolve(name, local, cloud))

    def test_trailing_spaces_blank_lines_and_unreadable_characters_count(self):
        # Two trailing spaces are a line break in Markdown, a blank line separates paragraphs.
        self.assertIsNone(self.resolve("a.md", b"Title  \nText\n", b"Title\nText\n"))
        # The newer version removed the blank line: not the same, and not only an addition.
        self.assertIsNone(self.resolve("b.md", b"Title\n\nText\n", b"Title\nText\n"))
        self.assertIsNone(self.resolve("c.md", b"Title\n\xff\n", b"Title\n\xfe\n"))
        self.assertIsNone(self.resolve("d.md", b"Title\n", b"Title\n\xff\n"))
        # Only CRLF and LF end a line; a lone CR inside a quoted CSV field is a value.
        self.assertIsNone(self.resolve("e.csv", b'"A\rB",1\n', b'"A\nB",1\n'))
        self.assertIsNone(self.resolve("f.csv", b'"A\r\nB",1\n', b'"A\nB",1\n'))
        # A line added inside a quoted cell changes that cell's value.
        self.assertIsNone(self.resolve("g.csv", b'"pending\napproved\nreview",1\n', b'"pending\nreview",1\n', self.NEW, self.OLD))

    def test_changed_indentation_stays_open(self):
        self.assertIsNone(self.resolve("job.yml", b"steps:\n  run: test\n", b"steps:\nrun: test\n"))

    def test_json_with_other_layout_but_the_same_data_keeps_the_newer_version(self):
        local = b'{"name": "x", "tags": [1, 2]}'
        cloud = b'{\n  "tags": [1, 2],\n  "name": "x"\n}\n'
        self.assertEqual(self.resolve("data.json", local, cloud), "onedrive")
        self.assertIsNone(self.resolve("other.json", b'{"tags": [1, 2]}', b'{"tags": [2, 1]}'))

    def test_json_types_duplicate_keys_and_deep_nesting_stay_open(self):
        self.assertIsNone(self.resolve("a.json", b'{"on": true}', b'{"on": 1}'))
        # An added line with a known key changes the value read, it does not only add.
        self.assertIsNone(self.resolve("b.json", b'{\n"on": true\n}\n', b'{\n"on": true,\n"on": false\n}\n'))
        deep = b"[" * 1500 + b"]" * 1500
        self.assertIsNone(self.resolve("c.json", deep, b"[ " * 1500 + b"]" * 1500))
        self.assertIsNone(self.resolve("d.json", b'{"x": 1.00000000000000001}', b'{"x": 1.00000000000000002}'))
        nfc, nfd = (unicodedata.normalize(form, "\u00e9") for form in ("NFC", "NFD"))
        two_keys = json.dumps({nfc: 1, nfd: 2}, ensure_ascii=False).encode()
        repeated = ('{"%s": 1, "%s": 2}' % (nfc, nfc)).encode()
        self.assertIsNone(self.resolve("e.json", two_keys, repeated))
        self.assertIsNone(self.resolve("f.json", b'{"x": 1.25}', b'{"x": "\\u0000fraction:1.25"}'))

    def test_empty_or_damaged_file_loses_even_when_it_is_newer(self):
        pdf = b"%PDF-1.7\ncontent\n%%EOF\n"
        cases = {
            "broken.docx": (office_file(["Scope"]), b"not a zip"),
            "empty.xlsx": (excel_file({"A1": 1}), b""),
            "empty.jpg": (b"\xff\xd8 picture \xff\xd9", b""),
            "cut.pdf": (pdf, pdf[:14]),
            "cut.png": (self.PNG, self.PNG[:9]),
            # The end marker of an earlier image, then the copy stopped.
            "middle.png": (self.PNG, self.PNG + b" cut off image dat"),
            # The zip directory is intact, but a part's bytes do not match its checksum.
            "checksum.docx": (office_file(["Scope"]), office_file(["Scope"]).replace(b"Scope", b"Scopf")),
            # Packed data that no longer unpacks.
            "packed.zip": (self.LZMA_ZIP, self.LZMA_ZIP[:44] + bytes(8) + self.LZMA_ZIP[52:]),
        }
        for name, (intact, damaged) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.resolve(name, intact, damaged), "local")

    def test_two_damaged_files_stay_open(self):
        self.assertIsNone(self.resolve("plan.docx", b"not a zip", b"also broken"))
        # Each copy is damaged in another part; their directories still match.
        both = office_file(["Scope", "Plan"])
        local, cloud = both.replace(b"Scope", b"Scopf"), both.replace(b"Plan", b"Plam")
        self.assertIsNone(self.resolve("both.docx", local, cloud))

    def test_files_that_only_look_damaged_stay_open(self):
        # A password-protected Office file is not a zip file, but it is not damaged.
        encrypted = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600
        self.assertIsNone(self.resolve("plan.docx", office_file(["Scope"]), encrypted))
        # Files that may be empty or shorter on purpose: a marker file, a trimmed log.
        self.assertIsNone(self.resolve("COMPLETE", b"done", b""))
        lines = b"".join(b'{"n": %d}\n' % n for n in range(5000))
        self.assertIsNone(self.resolve("events.jsonl", lines, lines[:20_000]))
        # A song cut at a frame boundary is the beginning of the full one, and still playable.
        song = bytes(range(256)) * 400
        self.assertIsNone(self.resolve("song.mp3", song, song[:50_000]))
        # Neither zip file opens, so the longer one is no complete copy either.
        self.assertIsNone(self.resolve("files.zip", b"abcdef", b"abc"))
        # A zip file can start with another complete one and still hide its files.
        first = zip_file({"original.txt": "kept"})
        self.assertIsNone(self.resolve("archive.zip", first + zip_file({"other.txt": "new"}), first))

    def test_zip_files_with_unreadable_names_count_as_damaged_without_stopping_the_sync(self):
        broken = zip_file({"aé.txt": "x"}).replace("é".encode(), b"\xff\xfe")
        self.assertIsNone(self.resolve("files.zip", broken, broken + b"\x00"))
        self.assertEqual(self.resolve("plan.docx", office_file(["Scope"]), broken), "local")

    def test_saves_less_than_a_second_apart_count_as_the_same_time(self):
        local, cloud = office_file(["Scope"], revision=3), office_file(["Scope"], revision=4)
        self.assertIsNone(self.resolve("plan.docx", local, cloud, self.OLD + 0.97, self.OLD + 1.03))

    def test_emptied_text_file_stays_open_unless_the_full_one_is_newer(self):
        self.assertIsNone(self.resolve("notes.md", b"intro\nplan\n", b""))
        self.assertEqual(self.resolve("later.md", b"", b"intro\nplan\n"), "onedrive")

    def test_incomplete_copy_of_a_file_without_text_loses_even_when_it_is_newer(self):
        video = bytes(range(256)) * 600
        self.assertEqual(self.resolve("clip.mp4", video, video[:70_000]), "local")
        self.assertIsNone(self.resolve("other.mp4", video, video[:70_000] + b"different end"))

    def test_excel_numbers_and_formulas_count_as_content(self):
        strings = ("Total",)
        base = excel_file({"A1": ("s", 0), "B1": 10, "C1": "=B1*2"}, strings)
        self.assertIsNone(self.resolve("a.xlsx", base, excel_file({"A1": ("s", 0), "B1": 99, "C1": "=B1*2"}, strings)))
        self.assertIsNone(self.resolve("b.xlsx", base, excel_file({"A1": ("s", 0), "B1": 10, "C1": "=B1*3"}, strings)))
        added = excel_file({"A1": ("s", 0), "B1": 10, "C1": "=B1*2", "D1": 5}, strings)
        self.assertIsNone(self.resolve("c.xlsx", base, added))
        self.assertIsNone(self.resolve("d.xlsx", excel_file({"A1": ("b", 1)}), excel_file({"A1": 1})))

    def test_word_headers_and_images_count_as_content(self):
        base = word_file(["Scope"], header="Draft", image=b"picture one")
        self.assertIsNone(self.resolve("a.docx", base, word_file(["Scope"], header="Final", image=b"picture one")))
        self.assertIsNone(self.resolve("b.docx", base, word_file(["Scope"], header="Draft", image=b"picture two")))
        same = word_file(["Scope"], header="Draft", image=b"picture one", revision=2)
        self.assertEqual(self.resolve("c.docx", base, same), "onedrive")

    def test_office_files_count_as_the_same_only_when_just_the_metadata_differs(self):
        links = "word/_rels/document.xml.rels"
        old = word_file(["Scope"], parts={links: '<Relationships><Relationship Target="https://a.example"/></Relationships>'})
        new = word_file(["Scope"], parts={links: '<Relationships><Relationship Target="https://b.example"/></Relationships>'})
        self.assertIsNone(self.resolve("link.docx", old, new))
        # The same picture moved to another slide: same text, same media, other relations.
        slide = "ppt/slides/_rels/slide{}.xml.rels"
        picture = {"ppt/media/image1.png": "picture"}
        first = zip_file({**picture, slide.format(1): "image1.png", slide.format(2): "none"})
        second = zip_file({**picture, slide.format(1): "none", slide.format(2): "image1.png"})
        self.assertIsNone(self.resolve("deck.pptx", first, second))
        # Custom properties (a retention period, a classification) are content.
        core = "docProps/core.xml"
        self.assertIsNone(self.resolve("title.docx", word_file(["Scope"], parts={core: core_xml(title="Draft scope")}),
                                       word_file(["Scope"], parts={core: core_xml(title="Approved scope")})))
        saved_again = word_file(["Scope"], parts={core: core_xml("Anna", 7, title="Scope")})
        self.assertEqual(self.resolve("saved.docx", word_file(["Scope"], parts={core: core_xml("Ben", 3, title="Scope")}),
                                      saved_again), "onedrive")
        custom = "docProps/custom.xml"
        self.assertIsNone(self.resolve("kept.docx", word_file(["Scope"], parts={custom: "1 year"}),
                                       word_file(["Scope"], parts={custom: "10 years"})))

    def test_deletions_and_name_conflicts_stay_open(self):
        self.write_both("plan.md", b"base")
        previous = self.baseline()
        (self.local / "plan.md").unlink()
        (self.cloud / "plan.md").write_bytes(b"base\nedited\n")
        self.assertEqual(len(self.run_pair(previous)["conflicts"]), 1)
        name_conflict = {"pair": "Test", "file": "A.md", "related_file": "a.md", "reason": "x"}
        self.assertIsNone(sync.rule_decision(self.pair, name_conflict, "safe"))

    def test_folder_rules_still_come_first(self):
        sync.CONFIG.folder_rules = (sync.FolderRule("Drafts/**", "keep_older"),)
        local = office_file(["Scope"], revision=3)
        cloud = office_file(["Scope"], revision=4)
        self.assertEqual(self.resolve("Drafts/plan.docx", local, cloud), "local")

    # Names that differ only by capitalisation or the Unicode form of "ä"

    def test_name_conflicts_stay_open_with_every_rule(self):
        local, cloud = office_file(["Scope"], revision=3), office_file(["Scope"], revision=4)
        for index, rule in enumerate(("safe", "newer", "local", "onedrive")):
            names = (
                (f"r{index}.docx", f"R{index}.docx"),
                tuple(unicodedata.normalize(form, f"Qualität{index}.docx") for form in ("NFC", "NFD")),
            )
            for local_name, cloud_name in names:
                with self.subTest(rule=rule, name=cloud_name):
                    sync.CONFIG.conflict_rule = rule
                    previous = self.baseline()
                    for base, name, content, stamp in (
                        (self.local, local_name, local, self.OLD), (self.cloud, cloud_name, cloud, self.NEW)
                    ):
                        (base / name).write_bytes(content)
                        os.utime(base / name, (stamp, stamp))
                    result = self.run_pair(previous)
                    self.assertTrue(any(c["file"] == local_name for c in result["conflicts"]))
                    self.assertEqual((self.local / local_name).read_bytes(), local)
                    self.assertEqual((self.cloud / cloud_name).read_bytes(), cloud)

    # A clock that is wrong makes "newer" meaningless

    def test_version_dated_in_the_future_is_not_treated_as_newer(self):
        future = int(time.time()) + 3600
        local, cloud = office_file(["Scope"], revision=3), office_file(["Scope"], revision=4)
        self.assertIsNone(self.resolve("plan.docx", local, cloud, cloud_time=future))
        sync.CONFIG.conflict_rule = "newer"
        self.assertIsNone(self.resolve("other.docx", local, cloud, cloud_time=future))

    def test_damaged_file_is_replaced_even_with_a_date_in_the_future(self):
        future = int(time.time()) + 3600
        self.assertEqual(self.resolve("plan.docx", office_file(["Scope"]), b"not a zip", cloud_time=future), "local")

    def test_text_file_that_stops_in_the_middle_of_a_line_stays_open(self):
        self.assertIsNone(self.resolve("notes.md", b"intro\nthe plan is to grow\nend\n", b"intro\nthe plan"))

    def test_safe_is_a_valid_conflict_rule(self):
        self.assertIn("safe", sync.CONFLICT_RULES)
        self.assertEqual(sync.config_choice_errors({"conflict_rule": "safe"}), [])

    def test_encrypted_office_zip_member_stays_open_and_does_not_abort_sync(self):
        def encrypted_docx(text):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("docProps/core.xml", core_xml(revision=1))
                zf.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
            data = bytearray(buf.getvalue())
            data[6] |= 1  # mark first member (docProps/core.xml) encrypted in local header
            cd = data.index(b"PK\x01\x02")
            data[cd + 8] |= 1  # and in central directory header
            return bytes(data)

        self.write_both("other.txt", b"old")
        local_enc, cloud_enc = encrypted_docx("local"), encrypted_docx("cloud")
        previous = self.edit_both("secret.docx", local_enc, cloud_enc, self.OLD, self.NEW)
        (self.local / "other.txt").write_bytes(b"updated")

        self.assertIsNone(sync.office_parts(self.local / "secret.docx"))
        self.assertIsNone(sync.office_info(self.local / "secret.docx"))

        result = self.run_pair(previous)
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(result["conflicts"][0]["file"], "secret.docx")
        self.assertEqual((self.cloud / "other.txt").read_bytes(), b"updated")


class NameConflictResolutionTests(unittest.TestCase):
    """Keep Local / Keep OneDrive also settle conflicts whose names differ only
    invisibly (Unicode form of "ä") or by capitalisation: the kept side's
    content and spelling end up on both sides."""

    write_both = SyncSafetyTests.write_both
    baseline = SyncSafetyTests.baseline
    tearDown = SyncSafetyTests.tearDown
    setUp = AppInterfaceTests.setUp

    def make_name_conflict(self, local_name, cloud_name):
        (self.local / local_name).write_bytes(b"local content")
        (self.cloud / cloud_name).write_bytes(b"cloud content")
        sync.save_state({"Test": self.baseline()})
        sync.sync_all(no_delete=True)
        conflicts = sync.load_conflicts()
        self.assertEqual(len(conflicts), 1)
        self.assertTrue(conflicts[0].get("related_file"))
        return conflicts[0]

    def assert_settled(self, name, content):
        for base in (self.local, self.cloud):
            self.assertEqual(os.listdir(base), [name])
            self.assertEqual((base / name).read_bytes(), content)
        self.assertEqual(sync.conflicts_payload(), [])
        sync.sync_all(no_delete=True)
        self.assertEqual(sync.load_conflicts(), [])

    def test_first_sync_keeps_a_name_conflict_open(self):
        (self.local / "report.md").write_bytes(b"local content")
        (self.cloud / "Report.md").write_bytes(b"cloud content")
        (self.local / "notes.md").write_bytes(b"same content")
        (self.cloud / "Notes.md").write_bytes(b"same content")

        sync.sync_all(no_delete=True)

        conflicts = [(c["file"], c.get("related_file")) for c in sync.load_conflicts()]
        self.assertEqual(conflicts, [("report.md", "Report.md")])
        self.assertEqual(sorted(os.listdir(self.local)), ["notes.md", "report.md"])
        self.assertEqual(sorted(os.listdir(self.cloud)), ["Notes.md", "Report.md"])
        self.assertEqual((self.local / "report.md").read_bytes(), b"local content")
        self.assertEqual((self.cloud / "Report.md").read_bytes(), b"cloud content")
        (self.cloud / "Notes.md").unlink()
        (self.local / "notes.md").unlink()
        sync.resolve_conflicts_batch([{"pair": "Test", "file": "report.md", "keep": "onedrive"}])
        self.assert_settled("Report.md", b"cloud content")

    def test_same_side_case_collision_is_reported_as_conflict_without_copying(self):
        # Case-sensitive source has both Report.txt and report.txt; target is empty (or has one).
        for cloud_files in ({}, {"Report.txt": "H1"}):
            with self.subTest(cloud_files=cloud_files):
                scan_state = {
                    "timestamp": "test",
                    "roots": sync.root_identity(self.pair),
                    "local": {"Report.txt": "H1", "report.txt": "H2"},
                    "onedrive": dict(cloud_files),
                    "local_dirs": [],
                    "onedrive_dirs": [],
                    "local_mtimes": {"Report.txt": 1.0, "report.txt": 1.0},
                    "onedrive_mtimes": dict.fromkeys(cloud_files, 1.0),
                    "local_signatures": {"Report.txt": "s1", "report.txt": "s2"},
                    "onedrive_signatures": dict.fromkeys(cloud_files, "s1"),
                }
                with mock.patch.object(sync, "scan_pair", return_value=(scan_state, set(), set())), \
                        mock.patch.object(sync, "copy_file") as copy_mock:
                    result = sync.sync_pair(self.pair, None, "test", no_delete=True)

                copy_mock.assert_not_called()
                self.assertEqual(result["errors"], 0)
                self.assertEqual(len(result["conflicts"]), 1)
                conflict = result["conflicts"][0]
                self.assertEqual({conflict["file"], conflict["related_file"]}, {"Report.txt", "report.txt"})

                # Trying to auto-resolve a same-side collision by keeping one side is refused safely.
                sync.save_conflicts(result["conflicts"])
                batch = sync.resolve_conflicts_batch([{"pair": "Test", "file": conflict["file"], "keep": "local"}])
                self.assertEqual(batch["done"], [])
                self.assertEqual(len(batch["failed"]), 1)
                sync.save_conflicts([])

    def test_both_sides_case_sensitive_holding_same_pair_names_sync_edits(self):
        # Both sides legitimately hold Report.txt and report.txt: editing one must sync,
        # not stall behind an unresolvable case-collision conflict.
        prev = {
            "timestamp": "test",
            "roots": sync.root_identity(self.pair),
            "local": {"Report.txt": "H1", "report.txt": "H2"},
            "onedrive": {"Report.txt": "H1", "report.txt": "H2"},
            "local_dirs": [],
            "onedrive_dirs": [],
            "local_mtimes": {"Report.txt": 1.0, "report.txt": 1.0},
            "onedrive_mtimes": {"Report.txt": 1.0, "report.txt": 1.0},
            "local_signatures": {"Report.txt": "s1", "report.txt": "s2"},
            "onedrive_signatures": {"Report.txt": "s1", "report.txt": "s2"},
        }
        scan_edit_one = {
            **prev,
            "local": {"Report.txt": "H1-edited", "report.txt": "H2"},
        }
        with mock.patch.object(sync, "scan_pair", return_value=(scan_edit_one, set(), set())), \
                mock.patch.object(sync, "copy_file", return_value=True) as copy_mock:
            result = sync.sync_pair(self.pair, prev, "test", dry_run=True, no_delete=True)
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["to_onedrive_files"], ["Report.txt"])
        copy_mock.assert_called_once()

        # Editing Report.txt on both sides produces a normal resolvable content conflict.
        scan_edit_both = {
            **prev,
            "local": {"Report.txt": "H1-local", "report.txt": "H2"},
            "onedrive": {"Report.txt": "H1-cloud", "report.txt": "H2"},
        }
        with mock.patch.object(sync, "scan_pair", return_value=(scan_edit_both, set(), set())):
            both_result = sync.sync_pair(self.pair, prev, "test", dry_run=True, no_delete=True)
        self.assertEqual(len(both_result["conflicts"]), 1)
        self.assertEqual(both_result["conflicts"][0]["file"], "Report.txt")
        self.assertNotEqual(both_result["conflicts"][0]["reason"], sync.CASE_COLLISION_REASON)
        self.assertNotIn("related_files", both_result["conflicts"][0])

    def test_apply_merge_and_apply_name_resolution_refuse_symlink_targets(self):
        outside = self.root / "outside.txt"
        outside.write_text("secret", encoding="utf-8")

        # 1. apply_merge refuses when a target file is a symlink.
        (self.local / "merge.txt").write_text("local", encoding="utf-8")
        (self.cloud / "merge.txt").symlink_to(outside)
        with self.assertRaises(RuntimeError):
            sync.apply_merge(self.pair, "merge.txt", "merged")
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")
        self.assertEqual((self.local / "merge.txt").read_text(encoding="utf-8"), "local")

        # 2. apply_merge refuses when a parent directory is a symlink.
        outside_dir = self.root / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "note.txt").write_text("secret dir", encoding="utf-8")
        (self.local / "sub").mkdir()
        (self.local / "sub" / "note.txt").write_text("local", encoding="utf-8")
        (self.cloud / "sub").symlink_to(outside_dir)
        with self.assertRaises(RuntimeError):
            sync.apply_merge(self.pair, "sub/note.txt", "merged")
        self.assertEqual((outside_dir / "note.txt").read_text(encoding="utf-8"), "secret dir")
        self.assertEqual((self.local / "sub" / "note.txt").read_text(encoding="utf-8"), "local")

        # 3. apply_name_resolution refuses when the target file or parent is a symlink.
        (self.local / "Report.md").write_text("local", encoding="utf-8")
        (self.cloud / "report.md").symlink_to(outside)
        conflict = {"file": "Report.md", "related_file": "report.md", "reason": sync.NAME_CONFLICT_REASON}
        with self.assertRaisesRegex(RuntimeError, sync.SYMLINK_ERROR_MESSAGE):
            sync.apply_name_resolution(self.pair, conflict, "local")
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")
        self.assertTrue((self.cloud / "report.md").is_symlink())

        # The kept file itself is a link: its outside content must not be copied over.
        (self.local / "Linked.md").symlink_to(outside)
        (self.cloud / "linked.md").write_text("cloud", encoding="utf-8")
        linked = {"file": "Linked.md", "related_file": "linked.md", "reason": sync.NAME_CONFLICT_REASON}
        with self.assertRaisesRegex(RuntimeError, sync.SYMLINK_ERROR_MESSAGE):
            sync.apply_name_resolution(self.pair, linked, "local")
        self.assertEqual((self.cloud / "linked.md").read_text(encoding="utf-8"), "cloud")

        (outside_dir / "cap.md").write_text("secret cap", encoding="utf-8")
        (self.local / "sub" / "Cap.md").write_text("local cap", encoding="utf-8")
        sub_conflict = {"file": "sub/Cap.md", "related_file": "sub/cap.md", "reason": sync.NAME_CONFLICT_REASON}
        with self.assertRaisesRegex(RuntimeError, sync.SYMLINK_ERROR_MESSAGE):
            sync.apply_name_resolution(self.pair, sub_conflict, "local")
        self.assertEqual((outside_dir / "cap.md").read_text(encoding="utf-8"), "secret cap")

    def test_keep_local_settles_invisible_unicode_name_difference(self):
        nfc = unicodedata.normalize("NFC", "Qualität.docx")
        nfd = unicodedata.normalize("NFD", "Qualität.docx")
        self.make_name_conflict(nfc, nfd)

        result = sync.resolve_conflicts_batch([{"pair": "Test", "file": nfc, "keep": "local"}])

        self.assertEqual(result["done"], [nfc])
        self.assert_settled(nfc, b"local content")
        kept = [p.read_bytes() for p in sync.trash_root().rglob("*.docx")]
        self.assertEqual(kept, [b"cloud content"])

    def test_a_name_conflict_in_a_subfolder_is_closed_after_it_is_settled(self):
        (self.local / "Docs").mkdir()
        (self.cloud / "Docs").mkdir()
        conflict = self.make_name_conflict("Docs/Report.md", "Docs/report.md")

        result = sync.resolve_conflicts_batch([{"pair": "Test", "file": conflict["file"], "keep": "local"}])

        self.assertEqual(result["done"], [conflict["file"]])
        self.assertEqual(sync.load_conflicts(), [])

    def test_keep_onedrive_settles_capitalisation_difference(self):
        self.make_name_conflict("report.md", "Report.md")

        result = sync.resolve_conflicts_batch([{"pair": "Test", "file": "report.md", "keep": "onedrive"}])

        self.assertEqual(result["done"], ["report.md"])
        self.assert_settled("Report.md", b"cloud content")


class RuleSuggestionTests(OptionTestBase):
    """Rules suggested from the user's own conflict decisions, approved by the user."""

    BOTH = "Modified in both locations"

    def setUp(self):
        super().setUp()
        self.use_pair()
        # The logic tests use a small minimum; the default (10) has its own test.
        sync.CONFIG.rule_suggestion_min_decisions = 5
        self.notified = mock.patch.object(sync, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def open_conflicts(self, *files, reason=BOTH):
        conflicts = []
        for name in files:
            for base, side in ((self.local, "local"), (self.cloud, "cloud")):
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f"{side} {name}".encode())
            conflicts.append({"pair": "Test", "file": name, "reason": reason})
        sync.save_conflicts(sync.load_conflicts() + conflicts)

    def decide(self, keep, *files):
        self.open_conflicts(*files)
        result = sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": name, "keep": keep} for name in files]
        )
        self.assertEqual(sorted(result["done"]), sorted(files))

    def write_decisions(self, entries):
        for entry in entries:  # recorded for the pair's folders as they are now
            entry.setdefault("roots", sync.pair_roots(sync.get_pair_by_name(entry["pair"])))
        sync.atomic_write_json(sync.decisions_file(), {"decisions": entries})

    def app_files(self, count, folder="Projects/App"):
        names = ["a.txt", "src/b.txt", "src/c.txt", "tests/d.txt", "e.txt", "src/f.txt"]
        names += [f"more/{index}.txt" for index in range(count)]
        return [f"{folder}/{name}" for name in names[:count]]

    def test_by_default_ten_decisions_are_needed(self):
        sync.CONFIG.rule_suggestion_min_decisions = sync.DEFAULT_RULE_SUGGESTION_MIN_DECISIONS
        self.assertEqual(sync.DEFAULT_RULE_SUGGESTION_MIN_DECISIONS, 10)

        self.decide("local", *self.app_files(9))
        self.assertEqual(sync.suggest_rules(), [])
        self.decide("local", "Projects/App/src/tenth.txt")
        self.assertEqual([s["decisions"] for s in sync.suggest_rules()], [10])

    def test_the_minimum_is_set_in_the_config_and_validated(self):
        path = self.root / "config.json"
        pairs = [{"name": "Test", "local": str(self.local), "onedrive": str(self.cloud)}]
        path.write_text(json.dumps({"pairs": pairs, "rule_suggestion_min_decisions": 3}), encoding="utf-8")
        self.assertEqual(sync.load_config(str(path)).rule_suggestion_min_decisions, 3)
        path.write_text(json.dumps({"pairs": pairs}), encoding="utf-8")
        self.assertEqual(sync.load_config(str(path)).rule_suggestion_min_decisions, 10)

        for value in (0, -1, True, "10"):
            with self.subTest(value=value):
                errors = sync.validate_config_payload({"pairs": pairs, "rule_suggestion_min_decisions": value})
                self.assertTrue(any("rule_suggestion_min_decisions" in error for error in errors), errors)

    def test_resolving_a_conflict_records_the_decision_in_the_history(self):
        self.decide("local", "Projects/App/a.txt")

        decisions = sync.load_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertEqual(
            {key: decisions[0][key] for key in ("pair", "file", "reason", "keep")},
            {"pair": "Test", "file": "Projects/App/a.txt", "reason": self.BOTH, "keep": "local"},
        )
        self.assertIn("date", decisions[0])

    def test_repeated_keep_local_in_one_folder_suggests_a_keep_local_folder_rule(self):
        self.decide("local", *self.app_files(5))
        self.open_conflicts("Projects/App/src/new.txt", "Elsewhere/other.txt")

        suggestions = sync.suggest_rules()

        self.assertEqual(len(suggestions), 1)
        suggestion = suggestions[0]
        self.assertEqual(
            (suggestion["kind"], suggestion["pattern"], suggestion["rule"]),
            ("folder_rule", "Projects/App/**", "keep_local"),
        )
        self.assertEqual(suggestion["decisions"], 5)
        self.assertEqual(suggestion["open_conflicts"], 1)
        self.assertTrue(suggestion["id"])
        self.assertIn("Keep the version from the local folder", suggestion["title"])
        self.assertNotIn("laptop", suggestion["detail"].lower())

    def test_one_contradicting_decision_blocks_the_suggestion(self):
        self.decide("local", *self.app_files(5))
        self.decide("onedrive", "Projects/App/src/g.txt")

        self.assertEqual(sync.suggest_rules(), [])

    def test_too_few_decisions_suggest_nothing(self):
        self.decide("local", *self.app_files(4))

        self.assertEqual(sync.suggest_rules(), [])

    def test_suggestion_never_deletes_and_skips_name_conflicts(self):
        now = datetime.now().isoformat()
        entries = [
            {"date": now, "pair": "Test", "file": name, "reason": reason, "keep": "local"}
            for reason in (
                "Deleted locally, modified on the other side",
                "Modified locally, deleted on the other side",
                "Name differs by case or Unicode normalization",
            )
            for name in self.app_files(5)
        ]
        self.write_decisions(entries)

        self.assertEqual(sync.suggest_rules(), [])

    def test_new_suggestion_notifies_once_and_not_on_the_next_run(self):
        self.decide("local", *self.app_files(5))

        sync.update_rule_suggestions()
        sync.update_rule_suggestions()

        self.assertEqual(self.notified.call_count, 1)
        self.assertEqual(self.notified.call_args.kwargs.get("open"), "rules")
        self.assertIn("Projects/App", self.notified.call_args.args[1])

    def test_rejected_suggestion_is_never_suggested_again(self):
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]

        sync.reject_rule_suggestion(suggestion["id"])
        self.decide("local", "Projects/App/src/f.txt")
        self.notified.reset_mock()

        self.assertEqual(sync.update_rule_suggestions(), [])
        self.notified.assert_not_called()

    def test_approving_a_suggestion_adds_the_folder_rule_through_config_validation(self):
        self.write_config(rule_suggestion_min_decisions=5)
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]

        result = sync.approve_rule_suggestion(suggestion["id"])

        self.assertEqual(result["errors"], [])
        saved = json.loads(sync.CONFIG.config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["folder_rules"],
            [{"pattern": "Projects/App/**", "rule": "keep_local", "pair": "Test", "roots": sync.pair_roots(self.pair)}],
        )
        self.assertEqual(sync.folder_rule_for("Projects/App/src/x.txt", self.pair), "keep_local")
        self.assertEqual(sync.update_rule_suggestions(), [])

    def test_conflicts_in_log_and_cache_folders_suggest_an_exclusion(self):
        self.open_conflicts("Tool/logs/server.ndjson", "Tool/logs/client.ndjson")

        suggestions = sync.suggest_rules()

        self.assertEqual(
            [(s["kind"], s["pattern"], s["open_conflicts"]) for s in suggestions],
            [("exclude", "Tool/logs/**", 2)],
        )

    def test_already_excluded_folders_are_not_suggested_again(self):
        sync.CONFIG.exclude_dirs = set(sync.CONFIG.exclude_dirs) | {".t3*"}
        self.open_conflicts(".t3/userdata/logs/a.ndjson", ".t3/userdata/logs/b.ndjson")

        self.assertEqual(sync.suggest_rules(), [])

    def test_a_sync_run_announces_new_suggestions(self):
        self.decide("local", *self.app_files(5))
        sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})

        sync.sync_all(no_delete=True, quiet=True)

        targets = [call.kwargs.get("open") for call in self.notified.call_args_list]
        self.assertIn("rules", targets)

    def write_config(self, **extra):
        pairs = [{"name": pair.name, "local": str(pair.local_dir), "onedrive": str(pair.onedrive_dir)}
                 for pair in sync.CONFIG.pairs]
        payload = {"pairs": pairs, "state_dir": str(self.state), **extra}
        sync.atomic_write_json(sync.CONFIG.config_path, payload)

    def add_other_pair(self):
        other_local, other_cloud = self.root / "other-local", self.root / "other-cloud"
        other_local.mkdir()
        other_cloud.mkdir()
        sync.CONFIG.pairs = [self.pair, sync.SyncPair("Other", other_local, other_cloud)]
        return other_local, other_cloud

    def test_decisions_in_one_pair_suggest_a_rule_for_that_pair_only(self):
        self.add_other_pair()
        self.write_config(rule_suggestion_min_decisions=5)
        self.decide("local", *self.app_files(5))

        suggestion = sync.update_rule_suggestions()[0]
        self.assertEqual(suggestion["pair"], "Test")
        self.assertIn("Test", suggestion["title"])
        self.assertEqual(sync.approve_rule_suggestion(suggestion["id"])["errors"], [])

        self.assertEqual(sync.folder_rule_for("Projects/App/x.txt", self.pair), "keep_local")
        self.assertIsNone(sync.folder_rule_for("Projects/App/x.txt", sync.get_pair_by_name("Other")))

    def test_decisions_spread_over_two_pairs_do_not_add_up(self):
        self.add_other_pair()
        now = datetime.now().isoformat()
        self.write_decisions([
            {"date": now, "pair": pair, "file": name, "reason": self.BOTH, "keep": "local"}
            for pair, names in (("Test", self.app_files(3)), ("Other", self.app_files(3)))
            for name in names
        ])

        self.assertEqual(sync.suggest_rules(), [])

    def test_a_folder_rule_for_another_pair_is_validated(self):
        pairs = [{"name": "Test", "local": str(self.local), "onedrive": str(self.cloud)}]
        rules = [{"pattern": "A/**", "rule": "keep_local", "pair": "Missing"}]
        errors = sync.validate_config_payload({"pairs": pairs, "folder_rules": rules})
        self.assertTrue(any("Missing" in error for error in errors), errors)

    def test_generated_folders_are_excluded_in_their_own_pair_only(self):
        self.add_other_pair()
        self.write_config()
        self.open_conflicts("Tool/logs/server.ndjson", "Tool/logs/client.ndjson")

        suggestion = sync.suggest_rules()[0]
        self.assertEqual(sync.approve_rule_suggestion(suggestion["id"])["errors"], [])

        saved = json.loads(sync.CONFIG.config_path.read_text(encoding="utf-8"))
        filters = {pair["name"]: pair.get("filter", {}) for pair in saved["pairs"]}
        self.assertEqual(filters["Test"].get("exclude"), ["Tool/logs/**"])
        self.assertEqual(filters["Other"], {})
        self.assertNotIn("Tool/logs/**", saved.get("exclude_path_patterns", []))
        self.assertEqual(sync.suggest_rules(), [])

    def test_folders_starting_or_ending_with_a_space_are_never_suggested(self):
        for folder in (" Docs", "Docs ", "Projects/ App"):
            with self.subTest(folder=folder):
                self.write_decisions([])
                self.decide("local", *self.app_files(5, folder=folder))
                self.assertEqual(
                    [s for s in sync.suggest_rules() if s["kind"] == "folder_rule"], []
                )

    def test_open_conflicts_decided_by_an_earlier_rule_are_not_counted(self):
        sync.CONFIG.folder_rules = (sync.FolderRule("Projects/App/src/**", "protect"),)
        self.decide("local", *self.app_files(5))
        self.open_conflicts("Projects/App/new.txt", "Projects/App/src/new.txt")

        suggestion = sync.suggest_rules()[0]

        self.assertEqual(suggestion["open_conflicts"], 1)

    def test_a_removed_approved_rule_is_suggested_again_without_a_notification(self):
        self.write_config(rule_suggestion_min_decisions=5)
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]
        sync.approve_rule_suggestion(suggestion["id"])

        self.write_config(rule_suggestion_min_decisions=5)  # e.g. an older Settings draft saved
        sync.CONFIG = sync.load_config(str(sync.CONFIG.config_path))
        self.notified.reset_mock()

        self.assertEqual([s["id"] for s in sync.update_rule_suggestions()], [suggestion["id"]])
        self.notified.assert_not_called()

    def test_approving_reads_the_current_config(self):
        self.write_config(rule_suggestion_min_decisions=5)
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]
        self.write_config(rule_suggestion_min_decisions=6)  # changed in Settings meanwhile

        result = sync.approve_rule_suggestion(suggestion["id"])

        self.assertTrue(result["errors"])
        saved = json.loads(sync.CONFIG.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("folder_rules", saved)

    def test_a_failed_history_write_still_saves_the_resolution(self):
        self.open_conflicts("Projects/App/a.txt")
        with mock.patch.object(sync, "record_decisions", side_effect=OSError("disk full")):
            result = sync.resolve_conflicts_batch(
                [{"pair": "Test", "file": "Projects/App/a.txt", "keep": "local"}]
            )

        self.assertEqual(result["done"], ["Projects/App/a.txt"])
        self.assertEqual(sync.load_conflicts(), [])
        state = sync.load_state()["pairs"]["Test"]
        self.assertEqual(state["local"]["Projects/App/a.txt"], state["onedrive"]["Projects/App/a.txt"])

    def test_decisions_made_in_the_interactive_dialog_are_recorded(self):
        self.write_both("Projects/App/a.txt", b"base")
        previous = self.baseline()
        (self.local / "Projects/App/a.txt").write_bytes(b"local edit")
        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud edit")

        with mock.patch.object(sync, "show_conflict_dialog", return_value="local"):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        decisions = sync.load_decisions()
        self.assertEqual(
            [(d["pair"], d["file"], d["keep"]) for d in decisions], [("Test", "Projects/App/a.txt", "local")]
        )

    def test_a_resolution_waiting_for_the_lock_uses_the_current_deletion_setting(self):
        self.write_config(deletion_handling="permanent")
        self.open_conflicts("Projects/App/a.txt")
        real_lock = sync.acquire_lock

        def settings_saved_while_waiting(*args, **kwargs):
            self.write_config(deletion_handling="versioning")
            return real_lock(*args, **kwargs)

        argv = ["syncbridge", "--config", str(sync.CONFIG.config_path), "--resolve", "Projects/App/a.txt", "local"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sync, "acquire_lock", settings_saved_while_waiting), mock.patch("builtins.print"):
            sync.main()

        self.assertEqual((self.cloud / "Projects/App/a.txt").read_bytes(), b"local Projects/App/a.txt")
        kept = [path.read_bytes() for path in sync.trash_root().rglob("a.txt")]
        self.assertEqual(kept, [b"cloud Projects/App/a.txt"])

    def plan_a_deletion_in_tool_logs(self):
        self.use_pair()
        sync.CONFIG.exclude_path_patterns = sync.DEFAULT_EXCLUDE_PATH_PATTERNS
        sync.CONFIG.exclude_dirs = set(sync.DEFAULT_EXCLUDE_DIRS)
        self.write_both("Tool/logs/pending.txt", b"log")
        sync.save_state({"Test": self.baseline()})
        (self.local / "Tool/logs/pending.txt").unlink()
        pending, _ = sync.plan_pending_deletions()
        sync.save_pending_deletion_snapshot(pending)
        return pending

    def test_a_confirmed_deletion_in_a_folder_excluded_since_deletes_nothing(self):
        exclusions = {
            "pair filter": lambda: self.use_pair(filter=sync.PairFilter(exclude=("Tool/logs/**",))),
            "pair filter, plain folder": lambda: self.use_pair(filter=sync.PairFilter(exclude=("Tool/logs",))),
            "size filter": lambda: self.use_pair(filter=sync.PairFilter(min_size_bytes=1000)),
            "exclude pattern": lambda: setattr(
                sync.CONFIG, "exclude_path_patterns", (*sync.DEFAULT_EXCLUDE_PATH_PATTERNS, "Tool/logs/**")),
            "folder name": lambda: setattr(sync.CONFIG, "exclude_dirs", {*sync.DEFAULT_EXCLUDE_DIRS, "logs"}),
        }
        for excluded_by, exclude in exclusions.items():
            with self.subTest(excluded_by=excluded_by):
                pending = self.plan_a_deletion_in_tool_logs()
                exclude()

                with self.assertRaises(RuntimeError):
                    sync.apply_approved_deletions(pending, confirmed=True)

                self.assertTrue((self.cloud / "Tool/logs/pending.txt").exists())

    def test_the_deletion_review_dialog_uses_an_exclusion_saved_while_it_was_open(self):
        self.write_config()
        self.plan_a_deletion_in_tool_logs()

        def excluded_while_confirming(*args):
            pairs = [{"name": "Test", "local": str(self.local), "onedrive": str(self.cloud),
                      "filter": {"exclude": ["Tool/logs"]}}]
            self.write_config(pairs=pairs)
            return True

        with mock.patch.object(sync, "choose_deletion_groups_dialog", side_effect=lambda groups: groups), \
                mock.patch.object(sync, "choose_review_action", return_value="delete"), \
                mock.patch.object(sync, "confirm_selected_deletions", side_effect=excluded_while_confirming), \
                mock.patch.object(sync, "_osascript_with_tempfile", return_value=""), \
                mock.patch("builtins.print"):
            sync.review_pending_deletions_interactive()

        self.assertTrue((self.cloud / "Tool/logs/pending.txt").exists())

    def test_the_deletion_review_of_only_a_removed_pair_says_nothing_is_pending(self):
        self.plan_a_deletion_in_tool_logs()
        self.add_other_pair()
        sync.CONFIG.pairs = [sync.CONFIG.pairs[1]]  # "Test" was removed in Settings

        with mock.patch.object(sync, "choose_deletion_groups_dialog") as choose, \
                mock.patch.object(sync, "_osascript_with_tempfile", return_value="") as dialog:
            self.assertEqual(sync.review_pending_deletions_interactive(), 0)

        choose.assert_not_called()
        self.assertIn("no pending deletions", dialog.call_args.args[0])

    def test_a_copy_never_writes_through_a_link_left_at_its_temporary_name(self):
        (self.local / "report.txt").write_bytes(b"the only copy")
        (self.cloud / (".report.txt" + sync.TEMP_COPY_SUFFIX)).symlink_to(self.local / "report.txt")

        self.assertTrue(sync.copy_file(self.local, self.cloud, "report.txt"))

        self.assertEqual((self.local / "report.txt").read_bytes(), b"the only copy")
        self.assertEqual((self.cloud / "report.txt").read_bytes(), b"the only copy")

    def test_a_deletion_selected_before_the_folders_changed_deletes_nothing(self):
        self.plan_a_deletion_in_tool_logs()
        selection = [item for group in sync.deletions_payload() for item in group["items"]]
        moved = self.root / "moved-cloud"
        (moved / "Tool/logs").mkdir(parents=True)
        (moved / "Tool/logs/pending.txt").write_bytes(b"log")
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]
        pending, _ = sync.plan_pending_deletions()  # a later plan for the new folders
        sync.save_pending_deletion_snapshot(
            [sync.PendingDeletion("Test", "delete_onedrive", "Tool/logs/pending.txt",
                                  sync.md5_file(moved / "Tool/logs/pending.txt"), None, tuple(sync.root_identity(sync.CONFIG.pairs[0])))]
        )

        with self.assertRaises(RuntimeError):
            sync.apply_deletion_selection(selection, "delete", confirmed=True)

        self.assertTrue((moved / "Tool/logs/pending.txt").exists())

    def test_a_pair_pointed_at_other_folders_starts_like_a_first_sync(self):
        self.write_both("kept.txt", b"kept")
        sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
        moved = self.root / "moved-cloud"
        moved.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]

        sync.sync_all(no_delete=False, quiet=True)

        self.assertTrue((self.local / "kept.txt").exists())  # missing there is no deletion
        self.assertTrue((moved / "kept.txt").exists())

    def test_a_deletion_through_a_linked_root_deletes_nothing(self):
        pending = self.plan_a_deletion_in_tool_logs()
        outside = self.root / "outside"
        (outside / "Tool/logs").mkdir(parents=True)
        (outside / "Tool/logs/pending.txt").write_bytes(b"log")
        shutil.rmtree(self.cloud)
        self.cloud.symlink_to(outside, target_is_directory=True)

        with self.assertRaises(RuntimeError):
            sync.apply_approved_deletions(pending, confirmed=True)

        self.assertTrue((outside / "Tool/logs/pending.txt").exists())

    def test_a_restore_through_a_linked_folder_writes_nothing(self):
        pending = self.plan_a_deletion_in_tool_logs()
        outside = self.root / "outside"
        outside.mkdir()
        shutil.rmtree(self.local / "Tool/logs")
        (self.local / "Tool/logs").symlink_to(outside, target_is_directory=True)

        restored, failed = sync.restore_pending_deletions(pending)

        self.assertEqual(restored, [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_the_review_dialog_restores_with_the_current_folders(self):
        self.write_config()
        self.plan_a_deletion_in_tool_logs()
        moved = self.root / "moved-local"
        moved.mkdir()

        def folders_changed_while_choosing(groups):
            pairs = [{"name": "Test", "local": str(moved), "onedrive": str(self.cloud)}]
            self.write_config(pairs=pairs)
            return "restore"

        with mock.patch.object(sync, "choose_deletion_groups_dialog", side_effect=lambda groups: groups), \
                mock.patch.object(sync, "choose_review_action", side_effect=folders_changed_while_choosing), \
                mock.patch.object(sync, "_osascript_with_tempfile", return_value=""), \
                mock.patch("builtins.print"):
            sync.review_pending_deletions_interactive()

        self.assertFalse((self.local / "Tool/logs/pending.txt").exists())
        self.assertFalse((moved / "Tool/logs/pending.txt").exists())

    def test_a_kept_side_deleted_during_an_earlier_copy_does_not_count(self):
        self.write_both("Projects/App/a.txt", b"base")
        previous = self.baseline()
        (self.local / "Projects/App/a.txt").write_bytes(b"local edit")
        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud edit")
        (self.local / "Earlier/new.txt").parent.mkdir()
        (self.local / "Earlier/new.txt").write_bytes(b"new")
        real_copy = sync.copy_for_action

        def copy(pair, action, rel_path, *args, **kwargs):
            if rel_path == "Earlier/new.txt":  # a's other copy goes while this one is copied
                (self.cloud / "Projects/App/a.txt").unlink()
            return real_copy(pair, action, rel_path, *args, **kwargs)

        with mock.patch.object(sync, "show_conflict_dialog", return_value="local"), \
                mock.patch.object(sync, "copy_for_action", side_effect=copy):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual(sync.load_decisions(), [])

    def test_a_bad_pattern_after_a_matching_one_is_not_read(self):
        self.assertTrue(sync.matches_any_pattern("x.txt", ("*", "[*-!]")))

    def test_ai_texts_and_checksums_come_from_the_same_reading(self):
        path = self.local / "plan.docx"
        path.write_bytes(office_file(["Scope"]))
        (self.cloud / "plan.docx").write_bytes(office_file(["Scope"]))
        real_paragraphs = sync.document_paragraphs

        def saved_while_reading(target):
            paragraphs = real_paragraphs(target)
            if target == path:
                path.write_bytes(office_file(["Scope", "Saved meanwhile"]))
            return paragraphs

        with mock.patch.object(sync, "document_paragraphs", side_effect=saved_while_reading):
            texts = sync.conflict_texts_payload("Test", "plan.docx")

        self.assertNotEqual(texts["local_checksum"], sync.md5_file(path))

    def test_a_learned_rule_stays_with_the_folder_a_link_pointed_to(self):
        link = self.root / "cloud-link"
        link.symlink_to(self.cloud, target_is_directory=True)
        linked = sync.SyncPair("Test", self.local, link)
        sync.CONFIG.folder_rules = (sync.FolderRule("Docs/**", "keep_local", "Test", tuple(sync.pair_roots(linked))),)
        self.assertEqual(sync.folder_rule_for("Docs/a.txt", linked), "keep_local")
        other = self.root / "other-cloud"
        other.mkdir()
        link.unlink()
        link.symlink_to(other, target_is_directory=True)  # same path, other folder

        self.assertIsNone(sync.folder_rule_for("Docs/a.txt", linked))

    def test_a_file_edited_while_another_conflict_is_asked_is_not_overwritten(self):
        for name in ("Projects/App/a.txt", "Projects/App/b.txt"):
            self.write_both(name, b"base")
        previous = self.baseline()
        for name in ("Projects/App/a.txt", "Projects/App/b.txt"):
            (self.local / name).write_bytes(b"local edit")
            (self.cloud / name).write_bytes(b"cloud edit")

        def answer(pair, conflict, *args, **kwargs):
            if conflict["file"] == "Projects/App/b.txt":  # a was decided; its target is edited now
                (self.cloud / "Projects/App/a.txt").write_bytes(b"edited during the dialog")
            return "local"

        with mock.patch.object(sync, "show_conflict_dialog", side_effect=answer):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual((self.cloud / "Projects/App/a.txt").read_bytes(), b"edited during the dialog")
        self.assertEqual((self.cloud / "Projects/App/b.txt").read_bytes(), b"local edit")

    def test_a_target_deleted_during_its_copy_does_not_count(self):
        self.write_both("Projects/App/a.txt", b"base")
        previous = self.baseline()
        (self.local / "Projects/App/a.txt").write_bytes(b"local edit")
        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud edit")
        real_copy = sync.copy_with_checksum

        def copy(src, dst):
            (self.cloud / "Projects/App/a.txt").unlink()
            return real_copy(src, dst)

        with mock.patch.object(sync, "show_conflict_dialog", return_value="local"), \
                mock.patch.object(sync, "copy_with_checksum", side_effect=copy):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual(sync.load_decisions(), [])

    def test_preview_skips_count_after_a_pair_points_at_other_folders(self):
        sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
        moved = self.root / "moved-cloud"
        moved.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]
        (self.local / "skip-me.txt").write_bytes(b"x")

        sync.sync_all(no_delete=False, quiet=True,
                      overrides=[{"pair": "Test", "file": "skip-me.txt", "action": "skip"}])

        self.assertFalse((moved / "skip-me.txt").exists())
        sync.sync_all(no_delete=False, quiet=True)
        self.assertTrue((self.local / "skip-me.txt").exists())  # skipped, never taken for deleted

    def test_a_missing_replacement_folder_keeps_the_old_baseline(self):
        self.write_both("kept.txt", b"kept")
        sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
        before = sync.load_state()["pairs"]["Test"]
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, self.root / "unavailable")]

        sync.sync_all(no_delete=False, quiet=True)

        self.assertEqual(sync.load_state()["pairs"]["Test"]["local"], before["local"])

    def test_a_folder_linked_to_itself_skips_only_its_pair(self):
        loop = self.root / "loop"
        loop.symlink_to(loop)
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, loop)]

        results, _ = sync.sync_all(no_delete=False, quiet=True)

        self.assertTrue(results[0]["skipped"])

    def test_a_folder_replaced_at_the_same_path_deletes_nothing(self):
        self.write_both("kept.txt", b"kept")
        sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
        self.cloud.rename(self.root / "old-cloud")
        self.cloud.mkdir()  # an empty folder where the synced one was

        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)

        self.assertTrue((self.local / "kept.txt").exists())

    def test_different_drive_at_same_volume_root_deletes_nothing(self):
        self.write_both("kept.txt", b"kept")
        cloud_resolved = self.cloud.resolve()
        real_ismount = os.path.ismount
        uuid_box = ["DRIVE-UUID-A"]

        def fake_ismount(path):
            return Path(path) == cloud_resolved or real_ismount(path)

        def fake_volume_info(mountpoint, *, fresh=False):
            if Path(mountpoint) == cloud_resolved:
                return uuid_box[0], "apfs"
            return "LOCAL-ROOT-UUID", "apfs"

        with mock.patch.object(os.path, "ismount", side_effect=fake_ismount), \
                mock.patch.object(sync, "volume_info", side_effect=fake_volume_info, create=True):
            sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
            # A different drive is mounted at the same path (same inode on disk, new volume UUID, empty).
            (self.cloud / "kept.txt").unlink()
            uuid_box[0] = "DRIVE-UUID-B"

            sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)

        self.assertTrue((self.local / "kept.txt").exists())

    def test_remounted_network_or_cloud_folder_does_not_restart_as_first_sync(self):
        self.write_both("gone.txt", b"bye")
        cloud_resolved = self.cloud.resolve()
        real_ismount = os.path.ismount

        def fake_ismount(path):
            return Path(path) == cloud_resolved or real_ismount(path)

        def no_uuid(mountpoint, *, fresh=False):
            return ("", "") if Path(mountpoint) == cloud_resolved else ("LOCAL-ROOT-UUID", "apfs")

        with mock.patch.object(os.path, "ismount", side_effect=fake_ismount), \
                mock.patch.object(sync, "volume_info", side_effect=no_uuid, create=True):
            sync.save_state({"Test": sync.refresh_pair_state(self.pair, force_full=True)})
            # Simulate remount with a different st_ino on the network share:
            self.cloud.rename(self.root / "old-cloud")
            self.cloud.mkdir()
            (self.cloud / "gone.txt").write_bytes(b"bye")
            (self.local / "gone.txt").unlink()

            sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)

        self.assertFalse((self.cloud / "gone.txt").exists())
        self.assertFalse((self.local / "gone.txt").exists())

    def test_cloud_storage_and_replugged_exfat_drive_ignore_ephemeral_inodes(self):
        cloud_dir = self.root / "Library" / "CloudStorage" / "OneDrive-Personal" / "Work"
        cloud_dir.mkdir(parents=True)
        pair = sync.SyncPair("Test", self.local, cloud_dir)
        with mock.patch.object(sync, "CLOUD_STORAGE_ROOTS", (self.root / "Library" / "CloudStorage",), create=True):
            before = sync.root_identity(pair)
            cloud_dir.rename(cloud_dir.with_name("Work-old"))
            cloud_dir.mkdir()
            after = sync.root_identity(pair)
        self.assertEqual(before, after)

        # Re-plugged exFAT external drive: same VolumeUUID, different subfolder inode -> same identity.
        sub = self.cloud / "Work"
        sub.mkdir()
        exfat_pair = sync.SyncPair("Test", self.local, sub)
        cloud_resolved = self.cloud.resolve()
        real_ismount = os.path.ismount
        with mock.patch.object(os.path, "ismount", side_effect=lambda p: Path(p) == cloud_resolved or real_ismount(p)), \
                mock.patch.object(sync, "volume_info", side_effect=lambda mp, fresh=False: ("EXFAT-UUID", "exfat") if Path(mp) == cloud_resolved else ("LOCAL-UUID", "apfs"), create=True):
            before = sync.root_identity(exfat_pair)
            sub.rename(self.cloud / "Work-old")
            sub.mkdir()
            after = sync.root_identity(exfat_pair)
        self.assertEqual(before, after)

    def test_root_swapped_during_conflict_dialog_skips_pair_and_keeps_old_baseline(self):
        self.write_both("kept.txt", b"kept")
        self.write_both("conflict.txt", b"base")
        before = sync.refresh_pair_state(self.pair, force_full=True)
        sync.save_state({"Test": before})
        (self.local / "conflict.txt").write_bytes(b"local edit")
        (self.cloud / "conflict.txt").write_bytes(b"cloud edit")

        def swap_during_dialog(*args, **kwargs):
            self.cloud.rename(self.root / "old-cloud")
            self.cloud.mkdir()  # replacement empty folder while dialog is open
            return "local"

        with mock.patch.object(sync, "show_conflict_dialog", side_effect=swap_during_dialog):
            results, _ = sync.sync_all(no_delete=False, delete_limit=1000, interactive=True, quiet=True)

        self.assertTrue(results[0]["skipped"])
        self.assertFalse((self.cloud / "conflict.txt").exists())
        self.assertEqual(sync.load_state()["pairs"]["Test"]["roots"], before["roots"])
        self.assertEqual(sync.load_state()["pairs"]["Test"]["local"], before["local"])

        # Next --auto-delete run sees the roots mismatch and starts like a first sync: kept.txt survives.
        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertTrue((self.local / "kept.txt").exists())

    def test_root_swapped_before_post_sync_save_keeps_old_baseline(self):
        self.write_both("kept.txt", b"kept")
        self.write_both("edit.txt", b"v1")
        before = sync.refresh_pair_state(self.pair, force_full=True)
        sync.save_state({"Test": before})
        (self.local / "edit.txt").write_bytes(b"v2")
        real_copy = sync.copy_file

        def copy_then_swap(*args, **kwargs):
            ok = real_copy(*args, **kwargs)
            self.cloud.rename(self.root / "old-cloud")
            self.cloud.mkdir()
            return ok

        with mock.patch.object(sync, "copy_file", side_effect=copy_then_swap):
            results, _ = sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)

        self.assertTrue(results[0]["skipped"])
        self.assertEqual(sync.load_state()["pairs"]["Test"]["roots"], before["roots"])
        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertTrue((self.local / "kept.txt").exists())

    def test_scan_incomplete_after_roots_mismatch_keeps_original_baseline(self):
        self.write_both("kept.txt", b"kept")
        before = sync.refresh_pair_state(self.pair, force_full=True)
        sync.save_state({"Test": before})
        moved = self.root / "moved-cloud"
        moved.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]

        with mock.patch.object(sync, "scan_pair", side_effect=sync.ScanIncompleteError(moved, ["unreadable"])):
            results, _ = sync.sync_all(no_delete=False, quiet=True)

        self.assertTrue(results[0]["skipped"])
        self.assertEqual(sync.load_state()["pairs"]["Test"], before)

    def test_a_deletion_planned_for_other_folders_deletes_nothing(self):
        pending = self.plan_a_deletion_in_tool_logs()
        moved = self.root / "moved-cloud"
        (moved / "Tool/logs").mkdir(parents=True)
        (moved / "Tool/logs/pending.txt").write_bytes(b"log")
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]  # same name, other folder

        with self.assertRaises(RuntimeError):
            sync.apply_approved_deletions(pending, confirmed=True)

        self.assertTrue((moved / "Tool/logs/pending.txt").exists())

    def test_a_deletion_through_a_linked_folder_deletes_nothing(self):
        pending = self.plan_a_deletion_in_tool_logs()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "pending.txt").write_bytes(b"log")
        shutil.rmtree(self.cloud / "Tool/logs")
        (self.cloud / "Tool/logs").symlink_to(outside, target_is_directory=True)

        with self.assertRaises(RuntimeError):
            sync.apply_approved_deletions(pending, confirmed=True)

        self.assertTrue((outside / "pending.txt").exists())

    def test_an_approved_rule_stays_with_the_folders_it_was_learned_for(self):
        self.write_config(rule_suggestion_min_decisions=5)
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]
        self.assertEqual(suggestion["roots"], sync.pair_roots(self.pair))
        self.assertEqual(sync.approve_rule_suggestion(suggestion["id"])["errors"], [])
        saved = json.loads(sync.CONFIG.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["folder_rules"][0]["roots"], sync.pair_roots(self.pair))

        moved = sync.SyncPair("Test", self.local, self.root / "moved-cloud")

        self.assertEqual(sync.folder_rule_for("Projects/App/x.txt", self.pair), "keep_local")
        self.assertIsNone(sync.folder_rule_for("Projects/App/x.txt", moved))

    def test_folder_rule_roots_are_validated(self):
        pairs = [{"name": "Test", "local": str(self.local), "onedrive": str(self.cloud)}]
        for roots in ("x", ["only one"], [1, 2]):
            with self.subTest(roots=roots):
                rules = [{"pattern": "A/**", "rule": "keep_local", "pair": "Test", "roots": roots}]
                errors = sync.validate_config_payload({"pairs": pairs, "folder_rules": rules})
                self.assertTrue(any("roots" in error for error in errors), errors)

    def test_a_kept_side_deleted_before_the_copy_does_not_count(self):
        for name in ("Projects/App/a.txt", "Projects/App/b.txt"):
            self.write_both(name, b"base")
        previous = self.baseline()
        for name in ("Projects/App/a.txt", "Projects/App/b.txt"):
            (self.local / name).write_bytes(b"local edit")
            (self.cloud / name).write_bytes(b"cloud edit")
        answers = iter(["local", "local"])

        def answer(pair, conflict, *args, **kwargs):
            if conflict["file"] == "Projects/App/b.txt":  # a's other copy goes while b is asked
                (self.cloud / "Projects/App/a.txt").unlink()
            return next(answers)

        with mock.patch.object(sync, "show_conflict_dialog", side_effect=answer):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual([d["file"] for d in sync.load_decisions()], ["Projects/App/b.txt"])

    def test_conflict_texts_carry_the_checksums_of_both_versions(self):
        self.open_conflicts("Projects/App/a.txt")

        texts = sync.conflict_texts_payload("Test", "Projects/App/a.txt", max_chars=3)

        self.assertEqual(texts["local_checksum"], sync.md5_file(self.local / "Projects/App/a.txt"))
        self.assertEqual(texts["onedrive_checksum"], sync.md5_file(self.cloud / "Projects/App/a.txt"))

    def test_a_choice_made_for_versions_that_changed_since_is_not_applied(self):
        self.open_conflicts("Projects/App/a.txt")
        seen = {side: sync.md5_file(base / "Projects/App/a.txt") for side, base in
                (("local", self.local), ("onedrive", self.cloud))}
        (self.cloud / "Projects/App/a.txt").write_bytes(b"edited after the AI read it")

        result = sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": "Projects/App/a.txt", "keep": "local", "expected": seen}]
        )

        self.assertEqual(result["done"], [])
        self.assertEqual((self.cloud / "Projects/App/a.txt").read_bytes(), b"edited after the AI read it")
        self.assertEqual(len(sync.load_conflicts()), 1)

        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud Projects/App/a.txt")  # as seen again
        result = sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": "Projects/App/a.txt", "keep": "local", "expected": seen}]
        )
        self.assertEqual(result["done"], ["Projects/App/a.txt"])

    def test_matching_many_patterns_at_once_gives_the_same_answers(self):
        patterns = ("**/.git/**", "Tool/logs", "Tool/logs/**", "*.tmp", "Docs/[ab]*.md", "**/node_modules",
                    "Pro?ects/App/**", "", "Weird (1)/**")
        paths = ["Tool/logs", "Tool/logs/", "Tool/logs/a.txt", "x/.git/config", ".git/HEAD", "a.tmp", "b/a.tmp",
                 "Docs/a1.md", "Docs/c1.md", "node_modules", "x/node_modules/", "Projects/App/s/x.txt",
                 "Weird (1)/f", "Weird 1/f", "plain.txt"]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(
                    sync.matches_any_pattern(path, patterns),
                    any(sync.rel_path_matches_pattern(path, pattern) for pattern in patterns),
                )

    def test_a_number_json_cannot_hold_is_an_unknown_comparison(self):
        (self.local / "data.json").write_text('{"value": 1e999999999999999999999999999999999999}')
        (self.cloud / "data.json").write_text('{"value":1e999999999999999999999999999999999999}')

        self.assertIsNone(sync.json_data(self.local / "data.json"))
        self.assertFalse(sync.same_content({"local": self.local / "data.json", "onedrive": self.cloud / "data.json"}))

    def test_pending_deletions_of_a_removed_pair_do_not_break_the_list(self):
        self.plan_a_deletion_in_tool_logs()
        self.add_other_pair()
        sync.CONFIG.pairs = [sync.CONFIG.pairs[1]]  # "Test" was removed in Settings

        self.assertEqual(sync.deletions_payload(), [])

    def test_a_side_deleted_while_the_dialog_is_open_does_not_count(self):
        self.write_both("Projects/App/a.txt", b"base")
        previous = self.baseline()
        (self.local / "Projects/App/a.txt").write_bytes(b"local edit")
        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud edit")

        def cloud_copy_deleted_meanwhile(*args, **kwargs):
            (self.cloud / "Projects/App/a.txt").unlink()
            return "local"

        with mock.patch.object(sync, "show_conflict_dialog", side_effect=cloud_copy_deleted_meanwhile):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual(sync.load_decisions(), [])

    def test_decisions_count_only_for_the_folders_they_were_made_in(self):
        self.decide("local", *self.app_files(5))
        self.assertEqual(len(sync.suggest_rules()), 1)
        moved = self.root / "moved-cloud"
        moved.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]  # same name, other folder

        self.assertEqual(sync.suggest_rules(), [])

    def test_a_merged_decision_blocks_a_keep_rule(self):
        self.decide("local", *self.app_files(5))
        self.open_conflicts("Projects/App/src/merged.txt")
        sync.resolve_conflicts_batch(
            [{"pair": "Test", "file": "Projects/App/src/merged.txt", "keep": "merged", "merged_text": "both"}]
        )

        self.assertEqual(sync.suggest_rules(), [])

    def test_no_folder_rule_is_suggested_for_an_excluded_folder(self):
        self.decide("local", *self.app_files(5))
        self.use_pair(filter=sync.PairFilter(exclude=("Projects/App",)))

        self.assertEqual(sync.suggest_rules(), [])

    def test_a_refused_approval_exits_with_an_error(self):
        self.write_config()
        argv = ["syncbridge", "--config", str(sync.CONFIG.config_path), "--approve-rule", "unknown"]
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"), \
                self.assertRaises(SystemExit) as stopped:
            sync.main()

        self.assertEqual(stopped.exception.code, 2)

    def test_dialog_texts_with_quotes_reach_the_dialog_as_text(self):
        with mock.patch.object(sync.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="Keep External drive \"Backup\"\n")
            answer = sync._osascript_with_tempfile(
                "Hello", 'Title "x"', ['Keep External drive "Backup"', "Skip"], "Skip")

        command = run.call_args.args[0]
        self.assertNotIn("Backup", command[2])  # not part of the script
        self.assertIn('Keep External drive "Backup"', command)
        self.assertIn('Title "x"', command)
        self.assertEqual(answer, 'Keep External drive "Backup"')

    def test_a_failed_interactive_copy_is_not_recorded(self):
        self.write_both("Projects/App/a.txt", b"base")
        previous = self.baseline()
        (self.local / "Projects/App/a.txt").write_bytes(b"local edit")
        (self.cloud / "Projects/App/a.txt").write_bytes(b"cloud edit")

        with mock.patch.object(sync, "show_conflict_dialog", return_value="local"), \
                mock.patch.object(sync, "copy_file", return_value=False):
            sync.sync_pair(self.pair, previous, "test", no_delete=True, interactive=True)

        self.assertEqual(sync.load_decisions(), [])

    def test_a_side_deleted_before_the_resolution_does_not_count(self):
        for keep in ("local", "onedrive"):
            with self.subTest(keep=keep):
                self.write_decisions([])
                self.open_conflicts("Projects/App/a.txt")
                (self.cloud / "Projects/App/a.txt").unlink()

                sync.resolve_conflicts_batch([{"pair": "Test", "file": "Projects/App/a.txt", "keep": keep}])

                self.assertEqual(sync.load_decisions(), [])
                sync.save_conflicts([])

    def test_command_line_resolve_waits_for_a_running_sync(self):
        self.write_config()
        self.open_conflicts("Projects/App/a.txt")
        running_sync = sync.acquire_lock()
        self.addCleanup(sync.release_lock, running_sync)
        argv = ["syncbridge", "--config", str(sync.CONFIG.config_path), "--resolve", "Projects/App/a.txt", "local"]

        with mock.patch.object(sys, "argv", argv), mock.patch.object(sync, "APP_LOCK_WAIT_SECONDS", 0.2), \
                mock.patch("builtins.print"), self.assertRaises(SystemExit) as stopped:
            sync.main()

        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(len(sync.load_conflicts()), 1)
        self.assertEqual((self.cloud / "Projects/App/a.txt").read_bytes(), b"cloud Projects/App/a.txt")

    def test_empty_expected_checksums_still_checks_both_sides(self):
        self.open_conflicts("Projects/App/a.txt")
        local_before = (self.local / "Projects/App/a.txt").read_bytes()
        cloud_before = (self.cloud / "Projects/App/a.txt").read_bytes()

        # Empty expected dict ({}, e.g. from two nil checksums) must NOT skip the checksum check.
        res_empty = sync.resolve_conflicts_batch([{
            "pair": "Test", "file": "Projects/App/a.txt", "keep": "merged",
            "merged_text": "bad merge", "expected": {},
        }])
        self.assertEqual(res_empty["done"], [])
        self.assertEqual(len(res_empty["failed"]), 1)

        # Missing one side in expected means that side must be missing on disk.
        res_one = sync.resolve_conflicts_batch([{
            "pair": "Test", "file": "Projects/App/a.txt", "keep": "local",
            "expected": {"local": sync.md5_file(self.local / "Projects/App/a.txt")},
        }])
        self.assertEqual(res_one["done"], [])
        self.assertEqual(len(res_one["failed"]), 1)
        self.assertEqual((self.local / "Projects/App/a.txt").read_bytes(), local_before)
        self.assertEqual((self.cloud / "Projects/App/a.txt").read_bytes(), cloud_before)

    def test_set_config_refuses_stale_payload_and_allows_save_while_sync_runs(self):
        self.write_config(rule_suggestion_min_decisions=5, trash_dir=str(self.root / "versions"), run_after_sync="echo hi")
        config_path = sync.CONFIG.config_path

        def run_cmd(*extra):
            out = io.StringIO()
            argv = ["syncbridge", "--config", str(config_path), *extra]
            with mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", out), \
                    self.assertRaises(SystemExit) as exited:
                sync.main()
            return exited.exception.code, json.loads(out.getvalue())

        code, old_payload = run_cmd("--get-config")
        self.assertEqual(code, 0)
        self.assertIn("_config_version", old_payload)

        # Meanwhile a rule is approved and written to disk.
        self.decide("local", *self.app_files(5))
        suggestion = sync.update_rule_suggestions()[0]
        self.assertEqual(sync.approve_rule_suggestion(suggestion["id"])["errors"], [])

        # Submitting the stale payload via --set-config must fail and keep the approved rule.
        stale_file = self.root / "stale.json"
        old_payload["sync_interval_minutes"] = 15
        stale_file.write_text(json.dumps(old_payload), encoding="utf-8")
        code, resp = run_cmd("--set-config", str(stale_file))
        self.assertEqual(code, 2)
        self.assertTrue(resp["errors"])
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(len(on_disk.get("folder_rules", [])), 1)
        self.assertNotIn("_config_version", on_disk)

        # Clearing optional keys via null removes them on disk; _config_version is stripped.
        _, fresh_payload = run_cmd("--get-config")
        fresh_payload["sync_interval_minutes"] = 30
        fresh_payload["trash_dir"] = None
        fresh_payload["run_after_sync"] = None
        fresh_file = self.root / "fresh.json"
        fresh_file.write_text(json.dumps(fresh_payload), encoding="utf-8")
        code, resp = run_cmd("--set-config", str(fresh_file))
        self.assertEqual(code, 0)
        self.assertEqual(resp["errors"], [])
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["sync_interval_minutes"], 30)
        self.assertNotIn("trash_dir", on_disk)
        self.assertNotIn("run_after_sync", on_disk)
        self.assertNotIn("_config_version", on_disk)

        # While the sync lock is held, --set-config still saves immediately (no lock wait).
        _, latest = run_cmd("--get-config")
        latest["sync_interval_minutes"] = 120
        latest_file = self.root / "latest.json"
        latest_file.write_text(json.dumps(latest), encoding="utf-8")
        lock = sync.acquire_lock()
        self.addCleanup(sync.release_lock, lock)
        code, resp = run_cmd("--set-config", str(latest_file))
        self.assertEqual(code, 0)
        self.assertEqual(resp["errors"], [])
        self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["sync_interval_minutes"], 120)

    def test_home_folder_uses_data_volume_uuid_not_root_snapshot(self):
        snapshot_plist = plistlib.dumps({
            "VolumeUUID": "SNAPSHOT-UUID-CHANGES-EVERY-UPDATE",
            "FilesystemType": "apfs",
            "MountPoint": "/",
            "APFSSnapshot": True,
            "APFSSnapshotName": "com.apple.os.update-9A91EDBD140271063B786C536C3AC26E",
        })
        data_plist = plistlib.dumps({
            "VolumeUUID": "DATA-VOLUME-UUID-STABLE",
            "FilesystemType": "apfs",
            "MountPoint": "/System/Volumes/Data",
            "APFSSnapshot": False,
        })
        seen_targets = []

        def fake_run(cmd, **kwargs):
            target = cmd[-1]
            seen_targets.append(target)
            if target == "/":
                return subprocess.CompletedProcess(cmd, 0, stdout=snapshot_plist, stderr=b"")
            if target == "/System/Volumes/Data":
                return subprocess.CompletedProcess(cmd, 0, stdout=data_plist, stderr=b"")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"not found")

        home = Path.home()
        sync._VOLUME_INFO_CACHE.clear()
        self.addCleanup(sync._VOLUME_INFO_CACHE.clear)
        with mock.patch.object(sync.subprocess, "run", side_effect=fake_run):
            token = sync.folder_identity_token(home, fresh=True)
            root_info = sync.volume_info(Path("/"), fresh=True)

        self.assertEqual(token, f"DATA-VOLUME-UUID-STABLE:{home.resolve().stat().st_ino}")
        self.assertNotIn("SNAPSHOT-UUID-CHANGES-EVERY-UPDATE", token)
        self.assertIn("/System/Volumes/Data", seen_targets)
        # Even querying "/" directly must never return the sealed snapshot UUID.
        self.assertEqual(root_info, ("", ""))

    def test_legacy_root_formats_migrate_without_first_sync_and_detect_path_change(self):
        # 1. Commit 811337f format: resolved paths + plain st_ino digits.
        self.write_both("gone.txt", b"bye")
        baseline = sync.refresh_pair_state(self.pair, force_full=True)
        legacy_ino_roots = sync.pair_roots(self.pair) + [
            str(self.local.resolve().stat().st_ino),
            str(self.cloud.resolve().stat().st_ino),
        ]
        legacy_state = {**baseline, "roots": legacy_ino_roots}
        sync.save_state({"Test": legacy_state})
        (self.local / "gone.txt").unlink()

        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertFalse((self.cloud / "gone.txt").exists())
        migrated_roots = sync.load_state()["pairs"]["Test"]["roots"]
        self.assertEqual(migrated_roots, sync.root_identity(self.pair))

        # Path change from legacy st_ino format must still be detected as a folder change.
        self.write_both("kept.txt", b"safe")
        base2 = sync.refresh_pair_state(self.pair, force_full=True)
        sync.save_state({"Test": {**base2, "roots": legacy_ino_roots}})
        moved = self.root / "moved-cloud-legacy"
        moved.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved)]
        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertTrue((self.local / "kept.txt").exists())
        sync.CONFIG.pairs = [self.pair]

        # 2. Older state with no "roots" key at all (and path-only 2-element roots).
        for label, old_roots in (("no_roots", None), ("paths_only", sync.pair_roots(self.pair))):
            with self.subTest(format=label):
                self.write_both("old.txt", b"bye")
                base = sync.refresh_pair_state(self.pair, force_full=True)
                if old_roots is None:
                    base.pop("roots", None)
                else:
                    base["roots"] = old_roots
                sync.save_state({"Test": base})
                (self.local / "old.txt").unlink()
                sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
                self.assertFalse((self.cloud / "old.txt").exists())
                self.assertEqual(sync.load_state()["pairs"]["Test"]["roots"], sync.root_identity(self.pair))

        # Path change from 2-element path-only roots is detected.
        self.write_both("kept2.txt", b"safe")
        base3 = sync.refresh_pair_state(self.pair, force_full=True)
        sync.save_state({"Test": {**base3, "roots": sync.pair_roots(self.pair)}})
        moved2 = self.root / "moved-cloud-paths"
        moved2.mkdir()
        sync.CONFIG.pairs = [sync.SyncPair("Test", self.local, moved2)]
        sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertTrue((self.local / "kept2.txt").exists())

    def test_disk_tool_is_found_with_the_app_search_path(self):
        # The app starts the engine with PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin,
        # which leaves out /usr/sbin where diskutil lives.
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")

        sync._VOLUME_INFO_CACHE.clear()
        self.addCleanup(sync._VOLUME_INFO_CACHE.clear)
        with mock.patch.object(sync.subprocess, "run", side_effect=fake_run):
            sync.volume_info(self.root, fresh=True)
        self.assertEqual(calls[0][0], "/usr/sbin/diskutil")

        if sys.platform != "darwin" or not Path("/usr/sbin/diskutil").exists():
            return
        engine_dir = Path(sync.__file__).resolve().parent
        script = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "import syncbridge; print(syncbridge.folder_identity_token(Path(sys.argv[2])))"
        )
        app_env = {**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
        out = subprocess.run(
            [sys.executable, "-c", script, str(engine_dir), str(self.root)],
            capture_output=True, text=True, env=app_env, check=True,
        )
        self.assertTrue(out.stdout.strip(), out.stderr)

    def test_disk_tool_error_code_is_not_cached(self):
        good = plistlib.dumps({"VolumeUUID": "VOL-UUID", "FilesystemType": "apfs"})
        answers = [
            subprocess.CompletedProcess(["diskutil"], 1, stdout=b"", stderr=b"busy"),
            subprocess.CompletedProcess(["diskutil"], 0, stdout=good, stderr=b""),
        ]
        sync._VOLUME_INFO_CACHE.clear()
        self.addCleanup(sync._VOLUME_INFO_CACHE.clear)
        with mock.patch.object(sync.subprocess, "run", side_effect=answers):
            self.assertEqual(sync.volume_info(self.root), ("", ""))
            self.assertEqual(sync.volume_info(self.root), ("VOL-UUID", "apfs"))

    def test_failed_diskutil_is_not_cached_and_does_not_trigger_first_sync_or_midrun_skip(self):
        self.write_both("gone.txt", b"bye")
        self.write_both("edit.txt", b"v1")
        sync._VOLUME_INFO_CACHE.clear()
        self.addCleanup(sync._VOLUME_INFO_CACHE.clear)
        saved = sync.refresh_pair_state(self.pair, force_full=True)
        saved_roots = list(saved["roots"])
        self.assertTrue(saved_roots[2] and saved_roots[3])
        sync.save_state({"Test": saved})

        (self.local / "gone.txt").unlink()
        (self.local / "edit.txt").write_bytes(b"v2")

        # diskutil times out / fails for the whole run: must compare by resolved path only,
        # keep the saved identity unchanged, not skip mid-run, and never cache the failure.
        sync._VOLUME_INFO_CACHE.clear()
        with mock.patch.object(
            sync.subprocess, "run", side_effect=subprocess.TimeoutExpired(["diskutil"], 5)
        ):
            results, _ = sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)

        self.assertFalse(results[0]["skipped"])
        self.assertFalse((self.cloud / "gone.txt").exists())
        self.assertEqual((self.cloud / "edit.txt").read_bytes(), b"v2")
        self.assertEqual(sync.load_state()["pairs"]["Test"]["roots"], saved_roots)

        # After diskutil recovers in the same process, volume_info succeeds (failure was not cached).
        recovered = sync.root_identity(self.pair, fresh=True)
        self.assertEqual(recovered, saved_roots)

        # Mid-run diskutil failure on a non-root mount must not skip the pair either.
        cloud_resolved = self.cloud.resolve()
        real_ismount = os.path.ismount
        self.write_both("edit.txt", b"v3")
        calls = [0]
        drive_plist = plistlib.dumps({
            "VolumeUUID": "EXT-DRIVE-UUID",
            "FilesystemType": "apfs",
            "MountPoint": str(cloud_resolved),
            "APFSSnapshot": False,
        })
        real_run = sync.subprocess.run

        def fail_midrun(cmd, **kwargs):
            if cmd[-1] == str(cloud_resolved):
                calls[0] += 1
                if calls[0] <= 2:
                    return subprocess.CompletedProcess(cmd, 0, stdout=drive_plist, stderr=b"")
                raise subprocess.TimeoutExpired(cmd, 5)
            return real_run(cmd, **kwargs)

        sync._VOLUME_INFO_CACHE.clear()
        with mock.patch.object(os.path, "ismount", side_effect=lambda p: Path(p) == cloud_resolved or real_ismount(p)), \
                mock.patch.object(sync.subprocess, "run", side_effect=fail_midrun):
            ext_saved = sync.refresh_pair_state(self.pair, force_full=True)
            ext_roots = list(ext_saved["roots"])
            sync.save_state({"Test": ext_saved})
            (self.local / "edit.txt").write_bytes(b"v4")
            mid_results, _ = sync.sync_all(no_delete=False, delete_limit=1000, quiet=True)
        self.assertFalse(mid_results[0]["skipped"])
        self.assertEqual((self.cloud / "edit.txt").read_bytes(), b"v4")
        self.assertEqual(sync.load_state()["pairs"]["Test"]["roots"], ext_roots)

    def test_sync_pair_attaches_scan_only_for_dry_run(self):
        self.write_both("a.txt", b"hello")
        live = sync.sync_pair(self.pair, None, "test", dry_run=False, no_delete=True)
        self.assertEqual(live["scan"], {})
        dry = sync.sync_pair(self.pair, None, "test", dry_run=True, no_delete=True)
        self.assertIn("a.txt", dry["scan"].get("local", {}))
