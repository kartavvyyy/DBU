import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

import dbu


class SafeComponentTests(unittest.TestCase):
    def test_component_is_safe_and_deterministic(self) -> None:
        first = dbu.safe_component("service/with spaces")
        self.assertEqual(first, dbu.safe_component("service/with spaces"))
        self.assertNotIn("/", first)
        self.assertNotIn(" ", first)

    def test_different_names_do_not_collide(self) -> None:
        self.assertNotEqual(dbu.safe_component("api"), dbu.safe_component("api/"))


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


if __name__ == "__main__":
    unittest.main()
