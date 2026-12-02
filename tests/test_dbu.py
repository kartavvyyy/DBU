import hashlib
import gzip
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import dbu


class SafeComponentTests(unittest.TestCase):
    def test_component_is_safe_and_deterministic(self) -> None:
        first = dbu.safe_component("service/with spaces")
        self.assertEqual(first, dbu.safe_component("service/with spaces"))
        self.assertNotIn("/", first)
        self.assertNotIn(" ", first)

    def test_different_names_do_not_collide(self) -> None:
        self.assertNotEqual(dbu.safe_component("api"), dbu.safe_component("api/"))

    def test_backup_filename_label_contains_container_names(self) -> None:
        label = dbu.archive_name_label(["web", "postgres"])
        self.assertIn("web", label)
        self.assertIn("postgres", label)

    def test_backup_filename_label_summarizes_long_container_lists(self) -> None:
        label = dbu.archive_name_label(["one", "two", "three", "four", "five"])
        self.assertIn("one", label)
        self.assertIn("plus-2-more", label)


class MountTests(unittest.TestCase):
    def test_persistent_mounts_include_bind_and_volume_only(self) -> None:
        inspect = {
            "Mounts": [
                {"Type": "volume", "Name": "dbdata", "Source": "/var/lib/docker/volumes/dbdata/_data", "Destination": "/var/lib/db", "RW": True},
                {"Type": "bind", "Source": "/srv/app/config", "Destination": "/etc/app", "RW": False},
                {"Type": "tmpfs", "Source": "", "Destination": "/tmp"},
            ]
        }
        result = dbu.persistent_mounts(inspect)
        self.assertEqual([item["type"] for item in result], ["volume", "bind"])
        self.assertEqual(result[0]["source"], "dbdata")
        self.assertFalse(result[1]["read_write"])

    def test_mount_source_with_comma_is_rejected(self) -> None:
        inspect = {
            "Mounts": [
                {"Type": "bind", "Source": "/srv/a,b", "Destination": "/data"}
            ]
        }
        with self.assertRaises(dbu.DBUError):
            dbu.persistent_mounts(inspect)

    def test_pseudo_filesystem_bind_mounts_are_skipped(self) -> None:
        inspect = {
            "Mounts": [
                {"Type": "bind", "Source": "/proc", "Destination": "/host/proc"},
                {"Type": "bind", "Source": "/srv/app/procurement", "Destination": "/data"},
            ]
        }
        result = dbu.persistent_mounts(inspect)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source"], "/srv/app/procurement")

    @patch("dbu.run_command")
    def test_missing_bind_source_fails_before_backup_with_actionable_message(self, run_command) -> None:
        run_command.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=b"",
            stderr=b"invalid mount config: bind source path does not exist: /opt/db.dev.local",
        )
        mount = {
            "type": "bind",
            "source": "/opt/db.dev.local",
            "destination": "/etc/bind/db.dev.local",
        }
        with self.assertRaisesRegex(dbu.DBUError, "Контейнеры не остановлены"):
            dbu.preflight_bind_mount("dns", mount)


class ArchivePathTests(unittest.TestCase):
    def test_parent_traversal_is_rejected(self) -> None:
        with self.assertRaises(dbu.DBUError):
            dbu.safe_archive_path("containers/../../etc/passwd")

    def test_absolute_path_is_rejected(self) -> None:
        with self.assertRaises(dbu.DBUError):
            dbu.safe_archive_path("/etc/passwd")

    def test_safe_relative_path_is_accepted(self) -> None:
        self.assertEqual(dbu.safe_archive_path("containers/app/inspect.json").as_posix(), "containers/app/inspect.json")

    def test_data_tar_rejects_parent_traversal(self) -> None:
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            member = tarfile.TarInfo("../outside")
            member.type = tarfile.DIRTYPE
            archive.addfile(member)
        stream.seek(0)
        with self.assertRaises(dbu.DBUError):
            dbu.validate_data_tar(stream)


class ArchiveVerificationTests(unittest.TestCase):
    def _write_archive(self, path: Path, *, tamper_hash: bool = False) -> None:
        artifact_name = "containers/app/inspect.json"
        artifact = b'{"Name":"app"}'
        checksum = hashlib.sha256(artifact).hexdigest()
        if tamper_hash:
            checksum = "0" * 64
        manifest = {
            "format_version": dbu.FORMAT_VERSION,
            "containers": [{"name": "app", "mounts": []}],
            "files": {artifact_name: checksum},
        }
        with tarfile.open(path, "w") as archive:
            manifest_data = json.dumps(manifest).encode()
            manifest_info = tarfile.TarInfo("dbu_backup_test/manifest.json")
            manifest_info.size = len(manifest_data)
            archive.addfile(manifest_info, io.BytesIO(manifest_data))
            artifact_info = tarfile.TarInfo(f"dbu_backup_test/{artifact_name}")
            artifact_info.size = len(artifact)
            archive.addfile(artifact_info, io.BytesIO(artifact))

    def test_valid_manifest_and_sha256_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "backup.tar"
            self._write_archive(path)
            manifest = dbu.verify_archive(path)
            self.assertEqual(manifest["containers"][0]["name"], "app")

    def test_checksum_mismatch_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "backup.tar"
            self._write_archive(path, tamper_hash=True)
            with self.assertRaises(dbu.DBUError):
                dbu.verify_archive(path)

    def test_restore_picker_label_includes_container_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "backup.tar"
            self._write_archive(path)
            label = dbu.backup_display_name(path)
            self.assertIn("app", label)

    def test_interactive_verify_has_storage_path_and_back_choice(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "dbu-backup-example-app.tar"
            self._write_archive(path)
            with patch("dbu.choose_menu", return_value=1) as choose_menu:
                with patch("dbu.verify_archive") as verify_archive:
                    dbu.interactive_verify_archive(Path(temp_dir))
            title, labels = choose_menu.call_args.args
            self.assertIn(temp_dir, title)
            self.assertEqual(labels[-1], "Назад")
            verify_archive.assert_not_called()

    def test_encrypted_archive_verification_uses_identity_without_persisting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            encrypted = Path(temp_dir) / "backup.tar.age"
            identity = Path(temp_dir) / "identity.txt"
            encrypted.write_bytes(b"mock age ciphertext")
            identity.write_text("AGE-SECRET-KEY-TEST", encoding="utf-8")

            def fake_decrypt(source: Path, destination: Path, provided_identity: Path | None) -> None:
                self.assertEqual(source, encrypted)
                self.assertEqual(provided_identity, identity)
                self._write_archive(destination)

            with patch("dbu.age_decrypt", side_effect=fake_decrypt):
                manifest = dbu.verify_archive(encrypted, age_identity=identity)
            self.assertEqual(manifest["containers"][0]["name"], "app")
            self.assertNotIn("identity", dbu.default_settings()["encryption"])


class SettingsAndScheduleTests(unittest.TestCase):
    def test_ctrl_c_exits_cleanly_without_traceback(self) -> None:
        stderr = StringIO()
        with patch("dbu.load_settings", return_value=dbu.default_settings()):
            with patch("dbu.menu", side_effect=KeyboardInterrupt):
                with redirect_stderr(stderr):
                    result = dbu.main(["menu"])
        self.assertEqual(result, 130)
        self.assertIn("Работа завершена принудительно", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_age_recipient_is_validated(self) -> None:
        self.assertEqual(dbu.validate_age_recipient("age1examplepublicrecipient"), "age1examplepublicrecipient")
        with self.assertRaises(dbu.DBUError):
            dbu.validate_age_recipient("AGE-SECRET-KEY-TEST")

    def test_schedule_time_is_validated(self) -> None:
        self.assertEqual(dbu.validate_schedule_time("03:45"), (3, 45))
        with self.assertRaises(dbu.DBUError):
            dbu.validate_schedule_time("25:00")

    def test_daily_cron_includes_backup_and_retention_jobs(self) -> None:
        settings = dbu.default_settings()
        settings["backup_dir"] = "/srv/dbu copies"
        settings["retention_days"] = 14
        settings["schedule"] = {
            "enabled": True,
            "frequency": "daily",
            "time": "03:20",
            "weekday": 0,
        }
        lines = dbu.schedule_cron_lines(
            settings,
            python_path="/usr/bin/python3",
            script_path="/opt/dbu/dbu.py",
        )
        self.assertIn("20 3 * * *", lines[0])
        self.assertIn("--backup-dir '/srv/dbu copies' backup --all --yes", lines[0])
        self.assertIn("30 3 * * *", lines[1])
        self.assertIn("--keep-days 14", lines[1])

    def test_weekly_cron_maps_monday_to_cron_day_one(self) -> None:
        settings = dbu.default_settings()
        settings["schedule"] = {
            "enabled": True,
            "frequency": "weekly",
            "time": "01:05",
            "weekday": 0,
        }
        lines = dbu.schedule_cron_lines(settings)
        self.assertIn("5 1 * * 1", lines[0])

    def test_schedule_can_target_only_selected_containers(self) -> None:
        settings = dbu.default_settings()
        settings["schedule"] = {
            "enabled": True,
            "frequency": "daily",
            "time": "02:15",
            "weekday": 0,
            "containers": ["api", "postgres"],
        }
        line = dbu.schedule_cron_lines(settings)[0]
        self.assertIn("backup api postgres --yes", line)
        self.assertNotIn("--all", line)

    def test_crontab_update_preserves_unmanaged_lines(self) -> None:
        current = "@reboot /usr/local/bin/service\n"
        managed = ["PATH=/usr/bin:/bin", "0 3 * * * command"]
        updated = dbu.replace_cron_block(current, managed)
        self.assertIn("@reboot /usr/local/bin/service", updated)
        self.assertIn(dbu.CRON_BEGIN, updated)
        self.assertIn(dbu.CRON_END, updated)
        cleared = dbu.replace_cron_block(updated, [])
        self.assertIn("@reboot /usr/local/bin/service", cleared)
        self.assertNotIn(dbu.CRON_BEGIN, cleared)
        self.assertEqual(cleared, current)

    def test_crontab_update_rejects_malformed_managed_block(self) -> None:
        with self.assertRaises(dbu.DBUError):
            dbu.replace_cron_block(dbu.CRON_BEGIN + "\n0 3 * * * command\n", [])

    def test_settings_are_saved_and_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original_path = dbu.SETTINGS_FILE
            try:
                dbu.SETTINGS_FILE = Path(temp_dir) / "dbu" / "settings.json"
                settings = dbu.default_settings()
                settings["backup_dir"] = "/srv/dbu"
                settings["retention_days"] = 21
                settings["encryption"] = {
                    "enabled": True,
                    "recipient": "age1examplepublicrecipient",
                }
                dbu.save_settings(settings)
                self.assertEqual(dbu.load_settings(), settings)
                self.assertNotIn("identity", dbu.load_settings()["encryption"])
            finally:
                dbu.SETTINGS_FILE = original_path

    def test_s3_upload_command_uses_cli_profile_without_embedding_credentials(self) -> None:
        settings = {
            "bucket": "backups-bucket",
            "prefix": "dbu/nightly",
            "endpoint_url": "https://s3.example.test",
            "profile": "offsite",
            "region": "us-east-1",
        }
        command = dbu.build_s3_upload_command(Path("backup.tar.age"), settings)
        self.assertIn("s3://backups-bucket/dbu/nightly/backup.tar.age", command)
        self.assertEqual(command[command.index("--profile") + 1], "offsite")
        self.assertEqual(command[command.index("--region") + 1], "us-east-1")
        self.assertEqual(command[command.index("--endpoint-url") + 1], "https://s3.example.test")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", command)

    def test_s3_prefix_rejects_parent_traversal(self) -> None:
        settings = {"bucket": "backups-bucket", "prefix": "safe/../outside"}
        with self.assertRaises(dbu.DBUError):
            dbu.build_s3_upload_command(Path("backup.tar"), settings)

    def test_s3_endpoint_rejects_embedded_credentials(self) -> None:
        with self.assertRaisesRegex(dbu.DBUError, "credentials"):
            dbu.validate_s3_endpoint("https://user:secret@s3.example.test")

    def test_postgres_preset_uses_pg_dumpall(self) -> None:
        command = dbu.build_database_dump_command(
            "db-main", {"engine": "postgresql", "username": "dbuser"}
        )
        self.assertIn("pg_dumpall", command)
        self.assertIn("dbuser", command)
        self.assertIn("--clean", command)

    def test_mysql_preset_reads_password_from_container_environment(self) -> None:
        command = dbu.build_database_dump_command(
            "db-main", {"engine": "mysql", "username": "root"}
        )
        self.assertIn("MYSQL_ROOT_PASSWORD", " ".join(command))
        self.assertNotIn("MYSQL_ROOT_PASSWORD=", " ".join(command))
        self.assertIn("mysqldump", " ".join(command))

    def test_compose_project_name_is_validated(self) -> None:
        self.assertEqual(dbu.compose_project_name(" My-Stack "), "my-stack")
        with self.assertRaises(dbu.DBUError):
            dbu.compose_project_name("-bad name")

    def test_compose_restore_relocates_binds_and_snapshot_images(self) -> None:
        config = {
            "services": {
                "app": {
                    "image": "registry/app:1",
                    "container_name": "fixed-name",
                    "build": "./app",
                    "volumes": [
                        {"type": "bind", "source": "/srv/app", "target": "/config"},
                        {"type": "volume", "source": "dbdata", "target": "/var/lib/data"},
                    ],
                }
            },
            "volumes": {"dbdata": {"name": "orig_dbdata"}},
            "networks": {"default": {"name": "orig_default"}},
        }
        project = {"containers": [{"name": "orig-app-1", "service": "app", "number": "1"}]}
        records = [
            {
                "name": "orig-app-1",
                "image_ref": "dbu-snapshot:orig",
                "mounts": [
                    {
                        "type": "bind",
                        "source": "/srv/app",
                        "destination": "/config",
                        "source_kind": "directory",
                    }
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            prepared, images, warnings = dbu.prepare_compose_restore_config(
                config,
                project,
                records,
                Path(temp_dir),
                "orig-restored",
            )
            service = prepared["services"]["app"]
            self.assertEqual(images["app"], "dbu-snapshot:orig")
            self.assertEqual(service["image"], "dbu-snapshot:orig")
            self.assertNotIn("build", service)
            self.assertNotIn("container_name", service)
            bind_source = service["volumes"][0]["source"]
            self.assertTrue(bind_source.startswith(temp_dir))
            self.assertEqual(prepared["name"], "orig-restored")
            self.assertEqual(warnings, [])

    def test_compose_restore_rejects_unsafe_bind_target(self) -> None:
        config = {
            "services": {
                "app": {
                    "volumes": [
                        {"type": "bind", "source": "/srv/app", "target": "/../escape"}
                    ]
                }
            }
        }
        records = [{"name": "app-1", "mounts": []}]
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(dbu.DBUError):
                dbu.prepare_compose_restore_config(
                    config,
                    {"containers": [{"name": "app-1", "service": "app", "number": "1"}]},
                    records,
                    Path(temp_dir),
                    "app-restored",
                )

    @patch("dbu.run_streaming_command")
    def test_database_restore_decompresses_dump_stream(self, run_streaming_command) -> None:
        raw_dump = b"SELECT 1;\n"
        compressed = io.BytesIO(gzip.compress(raw_dump))
        received: list[bytes] = []

        def capture(command, *, source=None) -> None:
            self.assertIn("psql", " ".join(command))
            self.assertIsNotNone(source)
            received.append(source.read())

        run_streaming_command.side_effect = capture
        dbu.restore_database_dump(
            "db-main",
            {"engine": "postgresql", "username": "dbuser"},
            compressed,
        )
        self.assertEqual(received, [raw_dump])


class RestoreRehearsalTests(unittest.TestCase):
    def _write_archive(self, path: Path) -> None:
        mount_buffer = io.BytesIO()
        with tarfile.open(fileobj=mount_buffer, mode="w:gz") as mount_tar:
            payload = b"hello\n"
            info = tarfile.TarInfo("config.txt")
            info.size = len(payload)
            mount_tar.addfile(info, io.BytesIO(payload))
        mount_bytes = mount_buffer.getvalue()

        sql = gzip.compress(b"CREATE TABLE t (id int);\n")
        manifest = {
            "format_version": dbu.FORMAT_VERSION,
            "created_at": "2026-01-01T00:00:00+00:00",
            "encryption": {"algorithm": "none"},
            "containers": [
                {
                    "name": "app",
                    "slug": "app",
                    "image_ref": None,
                    "image_archive": None,
                    "mounts": [
                        {
                            "type": "volume",
                            "source": "appdata",
                            "destination": "/data",
                            "archive": "containers/app/mount-000.tar",
                        }
                    ],
                    "database_dump": {
                        "engine": "postgresql",
                        "username": "postgres",
                        "archive": "containers/app/database.sql.gz",
                    },
                }
            ],
            "files": {
                "containers/app/mount-000.tar": hashlib.sha256(mount_bytes).hexdigest(),
                "containers/app/database.sql.gz": hashlib.sha256(sql).hexdigest(),
            },
        }
        with tarfile.open(path, "w") as archive:
            manifest_bytes = json.dumps(manifest).encode()
            info = tarfile.TarInfo("dbu_backup_test/manifest.json")
            info.size = len(manifest_bytes)
            archive.addfile(info, io.BytesIO(manifest_bytes))
            for name, payload in (
                ("containers/app/mount-000.tar", mount_bytes),
                ("containers/app/database.sql.gz", sql),
            ):
                info = tarfile.TarInfo(f"dbu_backup_test/{name}")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))

    def test_rehearsal_reads_mounts_and_database_dump(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "backup.tar"
            self._write_archive(path)
            with patch("dbu.docker_inspect", side_effect=dbu.DBUError("not found")):
                with redirect_stdout(StringIO()) as output:
                    problems = dbu.dry_run_restore(path, Path(temp_dir))
            self.assertEqual(problems, 0)
            text = output.getvalue()
            self.assertIn("1 файлов", text)
            self.assertIn("SQL после распаковки", text)
            self.assertIn("не найден на этом Docker-хосте", text)

    def test_rehearsal_reports_mount_mismatch_for_live_container(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "backup.tar"
            self._write_archive(path)
            inspect = {
                "State": {"Running": True},
                "Mounts": [
                    {"Type": "bind", "Source": "/srv/other", "Destination": "/data"}
                ],
            }
            with patch("dbu.docker_inspect", return_value=inspect):
                with redirect_stdout(StringIO()) as output:
                    problems = dbu.dry_run_restore(path, Path(temp_dir))
            self.assertGreater(problems, 0)
            self.assertIn("не совпадает", output.getvalue())


class NotificationTests(unittest.TestCase):
    def _settings(self, **notifications) -> dict:
        settings = dbu.default_settings()
        settings["notifications"].update(notifications)
        return settings

    def test_webhook_payload_is_slack_compatible(self) -> None:
        payload = dbu.build_webhook_payload("backup_success", "ok")
        self.assertEqual(payload["text"], "ok")
        self.assertEqual(payload["content"], "ok")
        self.assertEqual(payload["event"], "backup_success")

    @patch("dbu.post_json")
    @patch("dbu.load_settings")
    def test_disabled_notifications_do_not_send(self, load_settings, post_json) -> None:
        load_settings.return_value = self._settings(enabled=False)
        self.assertFalse(dbu.send_notification("backup_failure", "boom"))
        post_json.assert_not_called()

    @patch("dbu.post_json")
    @patch("dbu.notification_secret", return_value="https://hooks.example.test/x")
    @patch("dbu.load_settings")
    def test_failure_is_sent_when_enabled(self, load_settings, _secret, post_json) -> None:
        load_settings.return_value = self._settings(enabled=True, channel="webhook")
        self.assertTrue(dbu.send_notification("backup_failure", "boom"))
        post_json.assert_called_once()
        self.assertIn("hooks.example.test", post_json.call_args.args[0])

    @patch("dbu.post_json")
    @patch("dbu.notification_secret", return_value="https://hooks.example.test/x")
    @patch("dbu.load_settings")
    def test_success_is_optional(self, load_settings, _secret, post_json) -> None:
        load_settings.return_value = self._settings(
            enabled=True, on_success=False, channel="webhook"
        )
        dbu.notify_backup_result(True, "archive.tar")
        post_json.assert_not_called()

        load_settings.return_value = self._settings(
            enabled=True, on_success=True, channel="webhook"
        )
        dbu.notify_backup_result(True, "archive.tar")
        post_json.assert_called_once()

    @patch("dbu.post_json", side_effect=dbu.DBUError("network down"))
    @patch("dbu.notification_secret", return_value="https://hooks.example.test/x")
    @patch("dbu.load_settings")
    def test_notification_failure_never_raises(self, load_settings, _secret, _post) -> None:
        load_settings.return_value = self._settings(enabled=True, channel="webhook")
        self.assertFalse(dbu.send_notification("backup_failure", "boom"))

    def test_secrets_file_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original = dbu.SECRETS_FILE
            try:
                dbu.SECRETS_FILE = Path(temp_dir) / "dbu" / "secrets.json"
                dbu.save_secrets({"webhook_url": "https://hooks.example.test/x"})
                mode = dbu.SECRETS_FILE.stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)
                self.assertEqual(dbu.load_secrets()["webhook_url"], "https://hooks.example.test/x")
            finally:
                dbu.SECRETS_FILE = original


if __name__ == "__main__":
    unittest.main()
