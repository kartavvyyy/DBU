#!/usr/bin/env python3
"""DBU — local backup and restore for Docker containers."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Sequence


FORMAT_VERSION = 1
HELPER_IMAGE = os.environ.get("DBU_HELPER_IMAGE", "dbu-helper:1")
BACKUP_PREFIX = "dbu-backup-"
DEFAULT_STATE_HOME = Path(
    os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
)
BACKUP_DIR = Path(
    os.environ.get("DBU_BACKUP_DIR", str(DEFAULT_STATE_HOME / "dbu" / "backups"))
).expanduser()
MOUNT_TARGET = "/dbu-data"


class DBUError(Exception):
    """An expected operational or validation error."""


def log(message: str) -> None:
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}")


def run_command(
    args: Sequence[str], *, check: bool = True, input_data: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            list(args),
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DBUError(f"Не найдена команда: {args[0]}") from exc
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DBUError(detail or f"Команда завершилась с кодом {result.returncode}: {args[0]}")
    return result


def docker_json(*args: str) -> Any:
    result = run_command(["docker", *args])
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise DBUError(f"Docker вернул некорректный JSON для команды: {' '.join(args)}") from exc


def docker_inspect(name: str) -> dict[str, Any]:
    result = docker_json("container", "inspect", name)
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        raise DBUError(f"Контейнер не найден или недоступен: {name}")
    return result[0]


def safe_component(value: str) -> str:
    """Make a short, collision-resistant path component."""
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-") or "container"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    return f"{base[:48]}-{digest}"


def persistent_mounts(inspect: dict[str, Any]) -> list[dict[str, Any]]:
    mounts = inspect.get("Mounts") or []
    selected: list[dict[str, Any]] = []
    for mount in mounts:
        mount_type = mount.get("Type")
        if mount_type not in {"volume", "bind"}:
            continue
        source = mount.get("Name") if mount_type == "volume" else mount.get("Source")
        destination = mount.get("Destination")
        if not source or not destination:
            continue
        if "," in str(source):
            raise DBUError(
                f"Mount source contains a comma and cannot be passed safely to Docker --mount: {source}"
            )
        selected.append(
            {
                "type": mount_type,
                "source": str(source),
                "destination": str(destination),
                "read_write": bool(mount.get("RW", True)),
            }
        )
    return selected


def mount_argument(mount: dict[str, Any], *, readonly: bool) -> str:
    source = mount["source"]
    mount_type = mount["type"]
    if mount_type not in {"volume", "bind"} or "," in source:
        raise DBUError(f"Неподдерживаемый Docker mount: {mount_type} {source}")
    value = f"type={mount_type},source={source},target={MOUNT_TARGET}"
    if readonly:
        value += ",readonly"
    return value


def safe_archive_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise DBUError(f"Небезопасный путь в архиве: {name}")
    return path


def validate_link(member: tarfile.TarInfo) -> None:
    link = member.linkname
    if not link or PurePosixPath(link).is_absolute():
        raise DBUError(f"Небезопасная ссылка в архиве: {member.name} -> {link}")
    if member.issym():
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member.name), link))
    else:
        resolved = posixpath.normpath(link)
    if resolved == ".." or resolved.startswith("../"):
        raise DBUError(f"Ссылка выходит за границы архива: {member.name} -> {link}")


def validate_data_tar(stream: BinaryIO) -> None:
    try:
        with tarfile.open(fileobj=stream, mode="r:*") as data_tar:
            for member in data_tar:
                safe_archive_path(member.name)
                if member.issym() or member.islnk():
                    validate_link(member)
                elif not (member.isfile() or member.isdir()):
                    raise DBUError(f"Недопустимый тип файла в снимке: {member.name}")
    except (tarfile.TarError, OSError) as exc:
        raise DBUError(f"Повреждён tar-архив данных: {exc}") from exc
    finally:
        stream.seek(0)


def sha256_stream(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


def ensure_backup_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def ensure_docker() -> None:
    run_command(["docker", "info", "--format", "{{.ServerVersion}}"])


def ensure_helper_image() -> None:
    result = run_command(["docker", "image", "inspect", HELPER_IMAGE], check=False)
    if result.returncode:
        raise DBUError(
            f"Не найден образ-помощник {HELPER_IMAGE}. Соберите его: "
            "docker build -f Dockerfile.helper -t dbu-helper:1 ."
        )


def confirm(prompt: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise DBUError("Нужен интерактивный терминал или явный флаг --yes")
    try:
        answer = input(f"{prompt} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes", "д", "да"}


def list_container_names() -> list[str]:
    result = run_command(["docker", "container", "ls", "-a", "--format", "{{.Names}}"])
    return [line for line in result.stdout.decode().splitlines() if line]


def stop_containers(inspects: dict[str, dict[str, Any]], timeout: int) -> list[str]:
    stopped: list[str] = []
    try:
        for name, inspect in inspects.items():
            if not (inspect.get("State") or {}).get("Running"):
                continue
            log(f"Останавливаю {name} для согласованного снимка")
            run_command(["docker", "container", "stop", "-t", str(timeout), name])
            stopped.append(name)
    except DBUError:
        restart_containers(stopped)
        raise
    return stopped


def restart_containers(names: Sequence[str]) -> list[str]:
    failures: list[str] = []
    for name in reversed(names):
        result = run_command(["docker", "container", "start", name], check=False)
        if result.returncode:
            failures.append(name)
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            log(f"ОШИБКА: не удалось запустить {name}: {detail}")
        else:
            log(f"Запущен {name}")
    return failures


def run_streaming_command(
    args: Sequence[str], *, stdout: BinaryIO | None = None, source: BinaryIO | None = None
) -> None:
    with tempfile.TemporaryFile() as error_file:
        try:
            process = subprocess.Popen(
                list(args),
                stdin=subprocess.PIPE if source is not None else subprocess.DEVNULL,
                stdout=stdout if stdout is not None else subprocess.DEVNULL,
                stderr=error_file,
            )
        except FileNotFoundError as exc:
            raise DBUError(f"Не найдена команда: {args[0]}") from exc

        try:
            if source is not None:
                assert process.stdin is not None
                shutil.copyfileobj(source, process.stdin, length=1024 * 1024)
                process.stdin.close()
            return_code = process.wait()
        except (BrokenPipeError, OSError):
            process.kill()
            process.wait()
            error_file.seek(0)
            detail = error_file.read().decode("utf-8", errors="replace").strip()
            raise DBUError(detail or "Ошибка потоковой передачи данных в Docker")
        if return_code:
            error_file.seek(0)
            detail = error_file.read().decode("utf-8", errors="replace").strip()
            raise DBUError(detail or f"Docker helper завершился с кодом {return_code}")


def snapshot_mount(mount: dict[str, Any], output: Path) -> None:
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--mount",
        mount_argument(mount, readonly=True),
        HELPER_IMAGE,
        "--numeric-owner",
        "--acls",
        "--xattrs",
        "-czpf",
        "-",
        "-C",
        MOUNT_TARGET,
        ".",
    ]
    with output.open("wb") as stream:
        run_streaming_command(command, stdout=stream)


def commit_container(name: str, image_path: Path, backup_id: str, slug: str) -> str:
    image_ref = f"dbu-snapshot:{backup_id}-{slug[-10:]}"
    run_command(["docker", "container", "commit", name, image_ref])
    try:
        run_command(["docker", "image", "save", "--output", str(image_path), image_ref])
    finally:
        run_command(["docker", "image", "rm", image_ref], check=False)
    return image_ref


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return sha256_stream(stream)


def create_backup(
    names: Sequence[str],
    backup_dir: Path,
    *,
    timeout: int,
    include_images: bool,
    assume_yes: bool,
) -> Path:
    ensure_docker()
    ensure_helper_image()
    ensure_backup_dir(backup_dir)
    if not names:
        raise DBUError("Не выбраны контейнеры")

    unique_names = list(dict.fromkeys(names))
    inspects = {name: docker_inspect(name) for name in unique_names}
    running = [
        name for name, item in inspects.items() if (item.get("State") or {}).get("Running")
    ]
    if running and not confirm(
        f"Для полного снимка будут остановлены: {', '.join(running)}. Продолжить?",
        assume_yes=assume_yes,
    ):
        raise DBUError("Бэкап отменён")

    stopped: list[str] = []
    operation_failed = False
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}Z"
    backup_id = stamp
    output = backup_dir / f"{BACKUP_PREFIX}{stamp}.tar"
    suffix = 1
    while output.exists():
        output = backup_dir / f"{BACKUP_PREFIX}{stamp}-{suffix}.tar"
        suffix += 1

    temporary_archive: Path | None = None
    try:
        stopped = stop_containers(inspects, timeout)
        with tempfile.TemporaryDirectory(prefix=".dbu-stage-", dir=backup_dir) as temp:
            stage = Path(temp)
            container_records: list[dict[str, Any]] = []
            checksums: dict[str, str] = {}

            for name, inspect in inspects.items():
                slug = safe_component(name)
                container_dir = stage / "containers" / slug
                mounts_dir = container_dir / "mounts"
                mounts_dir.mkdir(parents=True, mode=0o700)
                inspect_path = container_dir / "inspect.json"
                inspect_path.write_text(
                    json.dumps(inspect, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                inspect_path.chmod(0o600)
                checksums[inspect_path.relative_to(stage).as_posix()] = file_hash(inspect_path)

                mount_records: list[dict[str, Any]] = []
                for index, mount in enumerate(persistent_mounts(inspect)):
                    archive_name = f"mount-{index:03d}.tar"
                    mount_path = mounts_dir / archive_name
                    log(f"Сохраняю {name}:{mount['destination']} ({mount['type']})")
                    snapshot_mount(mount, mount_path)
                    mount_path.chmod(0o600)
                    relative = mount_path.relative_to(stage).as_posix()
                    checksums[relative] = file_hash(mount_path)
                    mount_records.append({**mount, "archive": relative})

                image_ref: str | None = None
                image_relative: str | None = None
                if include_images:
                    image_path = container_dir / "image.tar"
                    log(f"Сохраняю writable layer образа {name}")
                    image_ref = commit_container(name, image_path, backup_id, slug)
                    image_path.chmod(0o600)
                    image_relative = image_path.relative_to(stage).as_posix()
                    checksums[image_relative] = file_hash(image_path)

                container_records.append(
                    {
                        "name": name,
                        "slug": slug,
                        "image_ref": image_ref,
                        "image_archive": image_relative,
                        "mounts": mount_records,
                    }
                )

            manifest = {
                "format_version": FORMAT_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "backup_id": backup_id,
                "source_host": os.uname().nodename if hasattr(os, "uname") else None,
                "helper_image": HELPER_IMAGE,
                "containers": container_records,
                "files": checksums,
                "notes": [
                    "inspect.json and image metadata may contain credentials and secrets.",
                    "tmpfs and other non-persistent mounts are not included.",
                ],
            }
            manifest_path = stage / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            manifest_path.chmod(0o600)

            root_name = f"dbu_backup_{backup_id}"
            temporary_archive = output.with_suffix(".tar.part")
            with tarfile.open(temporary_archive, mode="w", format=tarfile.PAX_FORMAT) as archive:
                archive.add(manifest_path, arcname=f"{root_name}/manifest.json")
                for relative in checksums:
                    archive.add(stage / relative, arcname=f"{root_name}/{relative}")
            temporary_archive.chmod(0o600)
            verify_archive(temporary_archive)
            os.replace(temporary_archive, output)
            output.chmod(0o600)
    except BaseException:
        operation_failed = True
        if temporary_archive is not None:
            temporary_archive.unlink(missing_ok=True)
        raise
    finally:
        failed_restarts = restart_containers(stopped)
        if failed_restarts:
            message = "Не удалось автоматически запустить: " + ", ".join(failed_restarts)
            if operation_failed:
                log("КРИТИЧНО: " + message)
            else:
                raise DBUError(message)

    log(f"Бэкап создан: {output} ({output.stat().st_size} bytes)")
    return output


def _archive_members(archive: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    members: dict[str, tarfile.TarInfo] = {}
    for member in archive.getmembers():
        path = safe_archive_path(member.name)
        if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
            raise DBUError(f"Недопустимый элемент в резервной копии: {member.name}")
        normalized = path.as_posix().rstrip("/")
        if normalized in members:
            raise DBUError(f"Дублирующийся путь в архиве: {member.name}")
        members[normalized] = member
    return members


def verify_archive(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise DBUError(f"Архив не найден: {path}")
    try:
        with tarfile.open(path, mode="r:") as archive:
            members = _archive_members(archive)
            manifests = [
                name for name in members if name.endswith("/manifest.json") and members[name].isfile()
            ]
            if len(manifests) != 1:
                raise DBUError("Архив должен содержать ровно один manifest.json")
            manifest_name = manifests[0]
            root = manifest_name.rsplit("/", 1)[0]
            stream = archive.extractfile(members[manifest_name])
            if stream is None:
                raise DBUError("Не удалось прочитать manifest.json")
            with stream:
                manifest = json.load(stream)
            if manifest.get("format_version") != FORMAT_VERSION:
                raise DBUError(f"Неподдерживаемая версия DBU: {manifest.get('format_version')}")
            if not isinstance(manifest.get("containers"), list):
                raise DBUError("Некорректный список контейнеров в manifest.json")

            checksums = manifest.get("files")
            if not isinstance(checksums, dict):
                raise DBUError("В manifest.json отсутствует таблица контрольных сумм")
            for relative, expected in checksums.items():
                relative_path = safe_archive_path(relative)
                full_name = f"{root}/{relative_path.as_posix()}"
                member = members.get(full_name)
                if member is None or not member.isfile():
                    raise DBUError(f"Файл из manifest отсутствует: {relative}")
                data = archive.extractfile(member)
                if data is None:
                    raise DBUError(f"Не удалось прочитать файл: {relative}")
                with data:
                    actual = sha256_stream(data)
                if actual != expected:
                    raise DBUError(f"SHA-256 не совпадает: {relative}")

            expected_members = {f"{root}/manifest.json"} | {
                f"{root}/{safe_archive_path(item).as_posix()}" for item in checksums
            }
            actual_files = {name for name, member in members.items() if member.isfile()}
            if actual_files != expected_members:
                raise DBUError("Архив содержит файлы, не перечисленные в manifest.json")

            for container in manifest["containers"]:
                for mount in container.get("mounts", []):
                    mount_name = f"{root}/{safe_archive_path(mount['archive']).as_posix()}"
                    nested = archive.extractfile(members[mount_name])
                    if nested is None:
                        raise DBUError(f"Не удалось прочитать снимок {mount_name}")
                    with nested:
                        validate_data_tar(nested)
            return manifest
    except (tarfile.TarError, OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        if isinstance(exc, DBUError):
            raise
        raise DBUError(f"Не удалось проверить архив {path}: {exc}") from exc


def container_record(manifest: dict[str, Any], requested: str | None) -> dict[str, Any]:
    containers = manifest["containers"]
    if requested:
        matches = [
            item for item in containers if item.get("name") == requested or item.get("slug") == requested
        ]
        if not matches:
            available = ", ".join(str(item.get("name")) for item in containers)
            raise DBUError(f"В архиве нет контейнера {requested}. Доступны: {available}")
        return matches[0]
    if len(containers) != 1:
        available = ", ".join(str(item.get("name")) for item in containers)
        raise DBUError(f"Укажите --container. В архиве несколько контейнеров: {available}")
    return containers[0]


def restore_mount(
    target_mount: dict[str, Any], source: BinaryIO, *, clear_first: bool
) -> None:
    mount_option = mount_argument(target_mount, readonly=False)
    if clear_first:
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--mount",
            mount_option,
            "--entrypoint",
            "/bin/sh",
            HELPER_IMAGE,
            "-c",
            f"find {MOUNT_TARGET} -mindepth 1 -maxdepth 1 -exec rm -rf -- {{}} + && "
            f"exec tar --numeric-owner --same-owner --acls --xattrs -xzpf - -C {MOUNT_TARGET}",
        ]
    else:
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--mount",
            mount_option,
            "--entrypoint",
            "tar",
            HELPER_IMAGE,
            "--numeric-owner",
            "--same-owner",
            "--acls",
            "--xattrs",
            "-xzpf",
            "-",
            "-C",
            MOUNT_TARGET,
        ]
    run_streaming_command(command, source=source)


def restore_backup(
    archive_path: Path,
    backup_dir: Path,
    *,
    selected_container: str | None,
    target_name: str | None,
    scope: str,
    assume_yes: bool,
) -> None:
    ensure_docker()
    manifest = verify_archive(archive_path)
    record = container_record(manifest, selected_container)
    target = target_name or record["name"]
    restore_data = scope in {"all", "data"}
    restore_image = scope in {"all", "image"}
    ensure_backup_dir(backup_dir)
    if restore_data and record.get("mounts"):
        ensure_helper_image()
    target_inspect: dict[str, Any] | None = None
    matched_mounts: list[tuple[dict[str, Any], dict[str, Any]]] = []
    running = False

    if restore_data and record.get("mounts"):
        target_inspect = docker_inspect(target)
        target_mounts = {
            item.get("Destination"): item for item in persistent_mounts(target_inspect)
        }
        for saved_mount in record["mounts"]:
            target_mount = target_mounts.get(saved_mount.get("destination"))
            if target_mount is None:
                raise DBUError(
                    f"У целевого контейнера {target} нет mount {saved_mount.get('destination')}; "
                    "сначала создайте его с исходной конфигурацией"
                )
            matched_mounts.append((saved_mount, target_mount))
        running = bool((target_inspect.get("State") or {}).get("Running"))

    actions: list[str] = []
    if restore_data:
        actions.append("перезаписаны данные выбранных mounts (с временным rollback-снимком)")
        if running:
            actions.append(f"остановлен и затем запущен {target}")
    if restore_image and record.get("image_archive"):
        actions.append("загружен snapshot-образ")
    if not confirm("Будут выполнены действия: " + "; ".join(actions) + ". Продолжить?", assume_yes=assume_yes):
        raise DBUError("Восстановление отменено")

    stopped: list[str] = []
    operation_failed = False
    try:
        if running:
            run_command(["docker", "container", "stop", "-t", "30", target])
            stopped.append(target)

        with tarfile.open(archive_path, mode="r:") as outer:
            members = _archive_members(outer)
            manifest_name = next(
                name for name in members if name.endswith("/manifest.json")
            )
            root = manifest_name.rsplit("/", 1)[0]

            if restore_image:
                image_relative = record.get("image_archive")
                if image_relative:
                    image_name = f"{root}/{safe_archive_path(image_relative).as_posix()}"
                    image_member = members[image_name]
                    image_stream = outer.extractfile(image_member)
                    if image_stream is None:
                        raise DBUError("Не удалось прочитать snapshot-образ")
                    image_temp: Path | None = None
                    try:
                        with image_stream, tempfile.NamedTemporaryFile(
                            prefix="dbu-image-", suffix=".tar", dir=backup_dir, delete=False
                        ) as image_file:
                            image_temp = Path(image_file.name)
                            shutil.copyfileobj(image_stream, image_file, length=1024 * 1024)
                        image_temp.chmod(0o600)
                        run_command(["docker", "image", "load", "--input", str(image_temp)])
                    finally:
                        if image_temp is not None:
                            image_temp.unlink(missing_ok=True)
                else:
                    log("В архиве нет snapshot-образа; image пропущен")

            if restore_data:
                with tempfile.TemporaryDirectory(
                    prefix=".dbu-rollback-", dir=backup_dir
                ) as rollback_dir:
                    rollback_files: list[Path] = []
                    for index, (_, target_mount) in enumerate(matched_mounts):
                        snapshot_path = Path(rollback_dir) / f"mount-{index:03d}.tar"
                        log(
                            f"Создаю точку отката для "
                            f"{target}:{target_mount['destination']}"
                        )
                        snapshot_mount(target_mount, snapshot_path)
                        rollback_files.append(snapshot_path)

                    try:
                        for saved_mount, target_mount in matched_mounts:
                            member_name = (
                                f"{root}/{safe_archive_path(saved_mount['archive']).as_posix()}"
                            )
                            stream = outer.extractfile(members[member_name])
                            if stream is None:
                                raise DBUError(
                                    f"Не удалось прочитать mount: {saved_mount['destination']}"
                                )
                            log(
                                f"Восстанавливаю {target}:{saved_mount['destination']} "
                                "(с полной заменой данных)"
                            )
                            with stream:
                                restore_mount(target_mount, stream, clear_first=True)
                    except BaseException:
                        log("Ошибка восстановления — пытаюсь вернуть исходное состояние mounts")
                        for (_, target_mount), rollback_path in zip(
                            matched_mounts, rollback_files
                        ):
                            try:
                                with rollback_path.open("rb") as rollback_stream:
                                    restore_mount(target_mount, rollback_stream, clear_first=True)
                            except (DBUError, OSError) as rollback_error:
                                log(
                                    "КРИТИЧНО: не удалось откатить mount "
                                    f"{target_mount['destination']}: {rollback_error}"
                                )
                        raise
    except BaseException:
        operation_failed = True
        raise
    finally:
        failed_restarts = restart_containers(stopped)
        if failed_restarts:
            message = "Не удалось автоматически запустить: " + ", ".join(failed_restarts)
            if operation_failed:
                log("КРИТИЧНО: " + message)
            else:
                raise DBUError(message)

    log("Восстановление завершено. Конфигурация контейнера не пересоздавалась; "
        "при необходимости используйте Compose/исходный docker run.")


def list_backups(backup_dir: Path) -> None:
    files = sorted(backup_dir.glob(f"{BACKUP_PREFIX}*.tar"), key=lambda path: path.stat().st_mtime)
    if not files:
        print(f"Резервных копий в {backup_dir} пока нет")
        return
    for path in files:
        stat = path.stat()
        created = datetime.fromtimestamp(stat.st_mtime).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{created}  {stat.st_size:>12} bytes  {path}")


def prune_backups(backup_dir: Path, keep_days: int, *, assume_yes: bool) -> None:
    if keep_days < 1:
        raise DBUError("--keep-days должен быть не меньше 1")
    cutoff = datetime.now().timestamp() - timedelta(days=keep_days).total_seconds()
    old_files = [
        path
        for path in backup_dir.glob(f"{BACKUP_PREFIX}*.tar")
        if path.is_file() and path.stat().st_mtime < cutoff
    ]
    if not old_files:
        log("Нет архивов старше срока хранения")
        return
    for path in old_files:
        log(f"К удалению: {path}")
    if not confirm(f"Удалить {len(old_files)} архив(а/ов)?", assume_yes=assume_yes):
        log("Очистка отменена")
        return
    for path in old_files:
        path.unlink()
        log(f"Удалён {path}")


def _render_tui(title: str, options: Sequence[str], selected: int, marked: set[int] | None = None) -> None:
    cyan, green, bold, dim, reset = "\033[36m", "\033[32m", "\033[1m", "\033[90m", "\033[0m"
    highlight, clear = "\033[42;97m", "\033[2J\033[H"
    show_marks = marked is not None
    marked = marked or set()
    print(clear, end="")
    print(f"{cyan}{bold}◆ DBU  /  Docker Backup Util{reset}")
    print(f"{dim}{title}{reset}\n")
    for index, label in enumerate(options):
        cursor = f"{green}{bold}▸{reset}" if index == selected else " "
        checkbox = f"[{ 'x' if index in marked else ' ' }] " if show_marks else ""
        number = f"{index + 1:>2}."
        if index == selected:
            print(f" {cursor} {highlight} {number} {checkbox}{label} {reset}")
        else:
            print(f"   {number} {checkbox}{label}")
    print(f"\n{dim}↑/↓ перемещение · Enter выбор · Esc назад{reset}")
    if show_marks:
        print(f"{dim}Пробел — отметить · A — выбрать всё · C — снять отметки{reset}")


def choose_menu(title: str, options: Sequence[str]) -> int | None:
    if not options:
        return None
    if not sys.stdin.isatty() or not sys.stdout.isatty() or sys.platform == "win32":
        print(f"\n{title}")
        for index, option in enumerate(options, start=1):
            print(f"{index}) {option}")
        try:
            value = input("Выберите пункт (0 — назад): ").strip()
        except EOFError:
            return None
        if value == "0":
            return None
        if value.isdigit() and 1 <= int(value) <= len(options):
            return int(value) - 1
        print("Некорректный выбор")
        return None

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    selected = 0
    try:
        tty.setcbreak(fd)
        while True:
            _render_tui(title, options, selected, None)
            key = os.read(fd, 1)
            if key == b"\x1b":
                if select.select([fd], [], [], 0.08)[0]:
                    sequence = os.read(fd, 2)
                    if sequence == b"[A":
                        selected = (selected - 1) % len(options)
                    elif sequence == b"[B":
                        selected = (selected + 1) % len(options)
                else:
                    return None
            elif key in {b"\r", b"\n"}:
                return selected
            elif key in {b"q", b"Q", b"0"}:
                return None
            elif key.isdigit() and key != b"0":
                index = int(key) - 1
                if index < len(options):
                    return index
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        sys.stdout.write("\033[0m\033[?25h\033[2J\033[H")
        sys.stdout.flush()


def choose_multiple(title: str, options: Sequence[str]) -> list[int]:
    if not options:
        return []
    if not sys.stdin.isatty() or not sys.stdout.isatty() or sys.platform == "win32":
        print(f"\n{title}")
        for index, option in enumerate(options, start=1):
            print(f"{index}) {option}")
        print("Введите номера через запятую, 'all' — все, пусто — назад")
        try:
            answer = input("> ").strip().lower()
        except EOFError:
            return []
        if not answer:
            return []
        if answer == "all":
            return list(range(len(options)))
        chosen: list[int] = []
        try:
            for value in answer.split(","):
                index = int(value.strip()) - 1
                if not 0 <= index < len(options):
                    raise ValueError
                if index not in chosen:
                    chosen.append(index)
            return chosen
        except ValueError:
            print("Некорректный выбор")
            return []

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    selected = 0
    marked: set[int] = set()
    try:
        tty.setcbreak(fd)
        while True:
            _render_tui(title, options, selected, marked)
            key = os.read(fd, 1)
            if key == b"\x1b":
                if select.select([fd], [], [], 0.08)[0]:
                    sequence = os.read(fd, 2)
                    if sequence == b"[A":
                        selected = (selected - 1) % len(options)
                    elif sequence == b"[B":
                        selected = (selected + 1) % len(options)
                else:
                    return []
            elif key in {b"\r", b"\n"}:
                return sorted(marked)
            elif key == b" ":
                if selected in marked:
                    marked.remove(selected)
                else:
                    marked.add(selected)
            elif key in {b"a", b"A"}:
                marked = set(range(len(options)))
            elif key in {b"c", b"C"}:
                marked.clear()
            elif key in {b"q", b"Q", b"0"}:
                return []
            elif key.isdigit() and key != b"0":
                index = int(key) - 1
                if index < len(options):
                    selected = index
                    if selected in marked:
                        marked.remove(selected)
                    else:
                        marked.add(selected)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        sys.stdout.write("\033[0m\033[?25h\033[2J\033[H")
        sys.stdout.flush()


def pause() -> None:
    if sys.stdin.isatty():
        try:
            input("\nНажмите Enter, чтобы продолжить...")
        except EOFError:
            pass


def interactive_backup(backup_dir: Path) -> None:
    names = list_container_names()
    if not names:
        print("Docker-контейнеры не найдены")
        pause()
        return
    selected = choose_multiple("Выберите контейнеры для бэкапа", names)
    if not selected:
        return
    create_backup(
        [names[index] for index in selected],
        backup_dir,
        timeout=30,
        include_images=True,
        assume_yes=False,
    )
    pause()


def interactive_restore(backup_dir: Path) -> None:
    archives = sorted(
        backup_dir.glob(f"{BACKUP_PREFIX}*.tar"), key=lambda path: path.stat().st_mtime, reverse=True
    )
    if not archives:
        print("Архивы DBU не найдены")
        pause()
        return
    archive_index = choose_menu("Выберите резервную копию", [path.name for path in archives])
    if archive_index is None:
        return
    archive_path = archives[archive_index]
    manifest = verify_archive(archive_path)
    records = manifest["containers"]
    if len(records) == 1:
        record_index = 0
    else:
        record_index = choose_menu("Выберите контейнер из архива", [item["name"] for item in records])
        if record_index is None:
            return
    record = records[record_index]
    scope_index = choose_menu(
        f"Что восстановить для {record['name']}",
        ["Данные mounts (с заменой содержимого)", "Только snapshot-образ", "Данные и snapshot-образ"],
    )
    if scope_index is None:
        return
    scope = ("data", "image", "all")[scope_index]
    target = input(f"Целевой контейнер [{record['name']}]: ").strip() or record["name"]
    restore_backup(
        archive_path,
        backup_dir,
        selected_container=record["name"],
        target_name=target,
        scope=scope,
        assume_yes=False,
    )
    pause()


def doctor(backup_dir: Path) -> None:
    ensure_docker()
    print("Docker daemon: доступен")
    helper = run_command(["docker", "image", "inspect", HELPER_IMAGE], check=False)
    if helper.returncode:
        print(f"DBU helper: отсутствует ({HELPER_IMAGE})")
        print("Сборка: docker build -f Dockerfile.helper -t dbu-helper:1 .")
    else:
        print(f"DBU helper: {HELPER_IMAGE}")
    print(f"Каталог резервных копий: {backup_dir}")
    print(f"Контейнеров обнаружено: {len(list_container_names())}")


def manage_installation(action: str) -> None:
    installer = Path(__file__).resolve().parent / "install.sh"
    if not installer.is_file():
        raise DBUError("install.sh не найден; переустановите DBU из официального репозитория")
    try:
        result = subprocess.run(["bash", str(installer), f"--{action}"], check=False)
    except FileNotFoundError as exc:
        raise DBUError("Для управления установкой требуется bash") from exc
    if result.returncode:
        raise DBUError(
            f"Операция {action} завершилась с кодом {result.returncode}; "
            "для системной установки используйте sudo"
        )


def menu(backup_dir: Path) -> None:
    while True:
        choice = choose_menu(
            "Главное меню",
            [
                "Создать бэкап контейнеров",
                "Восстановить из бэкапа",
                "Список резервных копий",
                "Проверить архив",
                "Хранение и очистка старых архивов",
                "Проверить Docker и настройки",
                "Обновить DBU с GitHub",
                "Выход",
            ],
        )
        if choice is None or choice == 7:
            return
        try:
            if choice == 0:
                interactive_backup(backup_dir)
            elif choice == 1:
                interactive_restore(backup_dir)
            elif choice == 2:
                list_backups(backup_dir)
                pause()
            elif choice == 3:
                archive = Path(input("Путь к архиву: ").strip()).expanduser()
                verify_archive(archive)
                print("Архив прошёл проверку")
                pause()
            elif choice == 4:
                days = int(input("Хранить дней [7]: ").strip() or "7")
                prune_backups(backup_dir, days, assume_yes=False)
                pause()
            elif choice == 5:
                doctor(backup_dir)
                pause()
            elif choice == 6:
                if confirm("Скачать и установить актуальную версию DBU с GitHub?", assume_yes=False):
                    manage_installation("update")
                    print("Обновление завершено. Перезапускаю меню...")
                    os.execv(
                        sys.executable,
                        [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                    )
        except (DBUError, OSError, ValueError) as exc:
            print(f"DBU: ошибка: {exc}")
            pause()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Локальные бэкапы и восстановление Docker-контейнеров")
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=BACKUP_DIR,
        help="каталог для архивов (по умолчанию DBU_BACKUP_DIR или ./dbu-backups)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup = subparsers.add_parser("backup", help="создать резервную копию")
    backup.add_argument("containers", nargs="*", help="имена контейнеров")
    backup.add_argument("--all", action="store_true", help="сохранить все контейнеры")
    backup.add_argument("--yes", action="store_true", help="подтвердить остановку контейнеров")
    backup.add_argument("--timeout", type=int, default=30, help="таймаут остановки, секунд")
    backup.add_argument("--skip-images", action="store_true", help="не сохранять writable layer как образ")

    subparsers.add_parser("list", help="показать локальные архивы")
    verify = subparsers.add_parser("verify", help="проверить архив и контрольные суммы")
    verify.add_argument("archive", type=Path)

    restore = subparsers.add_parser("restore", help="восстановить данные и/или snapshot-образ")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--container", help="имя контейнера из архива")
    restore.add_argument("--target", help="существующий целевой контейнер (по умолчанию исходное имя)")
    restore.add_argument("--scope", choices=("all", "data", "image"), default="all")
    restore.add_argument("--yes", action="store_true", help="подтвердить перезапись mount data")

    prune = subparsers.add_parser("prune", help="удалить архивы по сроку хранения")
    prune.add_argument("--keep-days", type=int, default=7)
    prune.add_argument("--yes", action="store_true", help="подтвердить удаление")

    subparsers.add_parser("doctor", help="проверить Docker и helper image")
    subparsers.add_parser("menu", help="интерактивное меню")
    subparsers.add_parser("update", help="обновить DBU до последней версии")
    subparsers.add_parser("remove", help="удалить DBU, не трогая архивы")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        arguments = ["menu"]
    args = parser.parse_args(arguments)
    backup_dir = args.backup_dir.expanduser()
    try:
        if args.command == "backup":
            if args.timeout < 1:
                raise DBUError("--timeout должен быть не меньше 1 секунды")
            if args.all and args.containers:
                raise DBUError("Используйте либо --all, либо список контейнеров")
            names = list_container_names() if args.all else args.containers
            if not names:
                raise DBUError("Укажите имена контейнеров или --all")
            create_backup(
                names,
                backup_dir,
                timeout=args.timeout,
                include_images=not args.skip_images,
                assume_yes=args.yes,
            )
        elif args.command == "list":
            list_backups(backup_dir)
        elif args.command == "verify":
            manifest = verify_archive(args.archive.expanduser())
            names = ", ".join(item["name"] for item in manifest["containers"])
            print(f"Архив проверен: {names}")
        elif args.command == "restore":
            restore_backup(
                args.archive.expanduser(),
                backup_dir,
                selected_container=args.container,
                target_name=args.target,
                scope=args.scope,
                assume_yes=args.yes,
            )
        elif args.command == "prune":
            prune_backups(backup_dir, args.keep_days, assume_yes=args.yes)
        elif args.command == "doctor":
            doctor(backup_dir)
        elif args.command == "menu":
            menu(backup_dir)
        elif args.command == "update":
            manage_installation("update")
        elif args.command == "remove":
            manage_installation("remove")
        return 0
    except (DBUError, OSError, ValueError) as exc:
        print(f"DBU: ошибка: {exc}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
