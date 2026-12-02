#!/usr/bin/env python3
"""DBU — local backup and restore for Docker containers."""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import os
import posixpath
import re
import shlex
import signal
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterator, Sequence
from urllib.parse import urlparse


FORMAT_VERSION = 1
HELPER_IMAGE = os.environ.get("DBU_HELPER_IMAGE", "dbu-helper:1")
BACKUP_PREFIX = "dbu-backup-"
DEFAULT_STATE_HOME = Path(
    os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
)
BACKUP_DIR = Path(
    os.environ.get("DBU_BACKUP_DIR", str(DEFAULT_STATE_HOME / "dbu" / "backups"))
).expanduser()
DEFAULT_CONFIG_HOME = Path(
    os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
).expanduser()
SETTINGS_FILE = Path(
    os.environ.get("DBU_CONFIG_FILE", str(DEFAULT_CONFIG_HOME / "dbu" / "settings.json"))
).expanduser()
SECRETS_FILE = Path(
    os.environ.get("DBU_SECRETS_FILE", str(DEFAULT_CONFIG_HOME / "dbu" / "secrets.json"))
).expanduser()
CRON_BEGIN = "# BEGIN DBU MANAGED"
CRON_END = "# END DBU MANAGED"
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


def archive_name_label(names: Sequence[str]) -> str:
    parts = [
        (re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("._-") or "container")[:24]
        for name in names
    ]
    if len(parts) > 3:
        parts = [*parts[:3], f"plus-{len(parts) - 3}-more"]
    return "-".join(parts) or "containers"


def is_pseudo_filesystem_path(value: str) -> bool:
    normalized = posixpath.normpath(value)
    return re.search(r"(?:^|/)(?:proc|sys|dev|run)(?:/|$)", normalized) is not None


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
        if mount_type == "bind" and (
            is_pseudo_filesystem_path(str(source))
            or is_pseudo_filesystem_path(str(destination))
        ):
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
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created:
        try:
            path.chmod(0o700)
        except OSError:
            pass


def default_settings() -> dict[str, Any]:
    return {
        "backup_dir": str(BACKUP_DIR),
        "retention_days": 7,
        "schedule": {
            "enabled": False,
            "frequency": "daily",
            "time": "03:00",
            "weekday": 0,
            "containers": [],
        },
        "encryption": {"enabled": False, "recipient": ""},
        "s3": {
            "enabled": False,
            "bucket": "",
            "prefix": "dbu",
            "endpoint_url": "",
            "profile": "",
            "region": "",
        },
        "database_presets": {},
        "notifications": {
            "enabled": False,
            "on_success": False,
            "channel": "webhook",
        },
    }


def load_settings() -> dict[str, Any]:
    settings = default_settings()
    if not SETTINGS_FILE.exists():
        return settings
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DBUError(f"Не удалось прочитать настройки {SETTINGS_FILE}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise DBUError(f"Некорректный формат настроек: {SETTINGS_FILE}")

    backup_dir = loaded.get("backup_dir", settings["backup_dir"])
    retention_days = loaded.get("retention_days", settings["retention_days"])
    schedule = loaded.get("schedule", settings["schedule"])
    encryption = loaded.get("encryption", settings["encryption"])
    s3 = loaded.get("s3", settings["s3"])
    database_presets = loaded.get("database_presets", settings["database_presets"])
    notifications = loaded.get("notifications", settings["notifications"])
    if not isinstance(backup_dir, str) or not backup_dir.strip():
        raise DBUError("В настройках DBU неверно задан backup_dir")
    if not isinstance(retention_days, int) or isinstance(retention_days, bool) or retention_days < 1:
        raise DBUError("В настройках DBU retention_days должен быть целым числом >= 1")
    if not isinstance(schedule, dict):
        raise DBUError("В настройках DBU неверно задан schedule")
    if not isinstance(encryption, dict):
        raise DBUError("В настройках DBU неверно задан encryption")
    if not isinstance(s3, dict):
        raise DBUError("В настройках DBU неверно задан s3")
    if not isinstance(database_presets, dict):
        raise DBUError("В настройках DBU неверно задан database_presets")
    if not isinstance(notifications, dict):
        raise DBUError("В настройках DBU неверно задан notifications")

    merged_schedule = {**settings["schedule"], **schedule}
    if not isinstance(merged_schedule["enabled"], bool):
        raise DBUError("В настройках DBU schedule.enabled должен быть boolean")
    if not isinstance(merged_schedule["frequency"], str) or merged_schedule["frequency"] not in {
        "daily",
        "weekly",
    }:
        raise DBUError("В настройках DBU frequency должна быть daily или weekly")
    validate_schedule_time(str(merged_schedule["time"]))
    if (
        not isinstance(merged_schedule["weekday"], int)
        or isinstance(merged_schedule["weekday"], bool)
        or not 0 <= merged_schedule["weekday"] <= 6
    ):
        raise DBUError("В настройках DBU weekday должен быть числом от 0 до 6")
    containers = merged_schedule.get("containers", [])
    if not isinstance(containers, list) or any(
        not isinstance(name, str) or not name.strip() for name in containers
    ):
        raise DBUError("В настройках DBU schedule.containers должен быть списком имён контейнеров")
    merged_schedule["containers"] = list(dict.fromkeys(containers))

    merged_encryption = {**settings["encryption"], **encryption}
    if not isinstance(merged_encryption["enabled"], bool):
        raise DBUError("В настройках DBU encryption.enabled должен быть boolean")
    if not isinstance(merged_encryption["recipient"], str):
        raise DBUError("В настройках DBU encryption.recipient должен быть строкой")
    if merged_encryption["enabled"]:
        validate_age_recipient(merged_encryption["recipient"])
    elif merged_encryption["recipient"]:
        validate_age_recipient(merged_encryption["recipient"])

    merged_s3 = {**settings["s3"], **s3}
    if not isinstance(merged_s3["enabled"], bool):
        raise DBUError("В настройках DBU s3.enabled должен быть boolean")
    for field in ("bucket", "prefix", "endpoint_url", "profile", "region"):
        if not isinstance(merged_s3[field], str):
            raise DBUError(f"В настройках DBU s3.{field} должен быть строкой")
    merged_s3["prefix"] = merged_s3["prefix"].strip("/")
    if any(part == ".." for part in merged_s3["prefix"].split("/")):
        raise DBUError("S3 prefix не может содержать сегмент '..'")
    if merged_s3["bucket"]:
        validate_s3_bucket(merged_s3["bucket"])
    if merged_s3["enabled"] and not merged_s3["bucket"]:
        raise DBUError("Для S3 загрузок укажите bucket в настройках DBU")
    if merged_s3["endpoint_url"]:
        merged_s3["endpoint_url"] = validate_s3_endpoint(merged_s3["endpoint_url"])

    normalized_presets: dict[str, dict[str, str]] = {}
    for container_name, preset in database_presets.items():
        if not isinstance(container_name, str) or not container_name.strip() or not isinstance(preset, dict):
            raise DBUError("Некорректная запись database_presets")
        engine = preset.get("engine")
        username = preset.get("username", "")
        if not isinstance(engine, str) or engine not in {"postgresql", "mysql"} or not isinstance(username, str):
            raise DBUError(f"Некорректный preset базы данных для {container_name}")
        normalized_presets[container_name] = {"engine": engine, "username": username}

    merged_notifications = {**settings["notifications"], **notifications}
    for field in ("enabled", "on_success"):
        if not isinstance(merged_notifications[field], bool):
            raise DBUError(f"В настройках DBU notifications.{field} должен быть boolean")
    if merged_notifications["channel"] not in {"webhook", "telegram"}:
        raise DBUError("В настройках DBU notifications.channel должен быть webhook или telegram")

    settings["backup_dir"] = backup_dir
    settings["retention_days"] = retention_days
    settings["schedule"] = merged_schedule
    settings["encryption"] = merged_encryption
    settings["notifications"] = merged_notifications
    settings["s3"] = merged_s3
    settings["database_presets"] = normalized_presets
    return settings


def save_settings(settings: dict[str, Any]) -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if SETTINGS_FILE.parent.exists():
        try:
            SETTINGS_FILE.parent.chmod(0o700)
        except OSError:
            pass
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".settings-",
            suffix=".json",
            dir=SETTINGS_FILE.parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(settings, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        temporary.chmod(0o600)
        os.replace(temporary, SETTINGS_FILE)
    except OSError as exc:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise DBUError(f"Не удалось сохранить настройки DBU: {exc}") from exc


def validate_schedule_time(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value)
    if not match:
        raise DBUError("Введите время в формате HH:MM, например 03:30")
    return int(match.group(1)), int(match.group(2))


def validate_age_recipient(value: str) -> str:
    recipient = value.strip()
    if not re.fullmatch(r"age1[0-9a-z]+", recipient):
        raise DBUError("Некорректный age recipient; ожидается публичный ключ вида age1…")
    return recipient


def validate_s3_bucket(value: str) -> str:
    bucket = value.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise DBUError("Введите имя S3 bucket из 3–63 символов: строчные буквы, цифры, точка или дефис")
    if ".." in bucket or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", bucket):
        raise DBUError("Это имя не подходит для S3 bucket")
    return bucket


def validate_s3_endpoint(value: str) -> str:
    endpoint = value.strip()
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise DBUError("S3 endpoint должен быть URL вида https://s3.example.com")
    if parsed.username or parsed.password:
        raise DBUError("Не помещайте credentials в endpoint URL; используйте AWS profile/env/role")
    if parsed.query or parsed.fragment:
        raise DBUError("S3 endpoint URL не должен содержать query или fragment")
    return endpoint.rstrip("/")


def require_age() -> None:
    if shutil.which("age") is None:
        raise DBUError("Для age-шифрования нужна команда age. Установите age на сервере.")


def resolve_age_identity(identity: Path | None) -> Path:
    selected = identity or (Path(os.environ["DBU_AGE_IDENTITY"]) if os.environ.get("DBU_AGE_IDENTITY") else None)
    if selected is None:
        raise DBUError(
            "Архив зашифрован age. Укажите --identity PATH или задайте DBU_AGE_IDENTITY; "
            "приватный ключ не хранится в настройках DBU."
        )
    selected = selected.expanduser()
    if not selected.is_file():
        raise DBUError(f"Файл age identity не найден: {selected}")
    return selected


def age_encrypt(source: Path, destination: Path, recipient: str) -> None:
    require_age()
    run_command(
        [
            "age",
            "--encrypt",
            "--recipient",
            validate_age_recipient(recipient),
            "--output",
            str(destination),
            str(source),
        ]
    )
    if not destination.is_file() or destination.stat().st_size == 0:
        raise DBUError("age не создал зашифрованный архив")


def age_decrypt(source: Path, destination: Path, identity: Path | None) -> None:
    require_age()
    key_path = resolve_age_identity(identity)
    run_command(
        [
            "age",
            "--decrypt",
            "--identity",
            str(key_path),
            "--output",
            str(destination),
            str(source),
        ]
    )
    if not destination.is_file() or destination.stat().st_size == 0:
        raise DBUError("age не создал расшифрованный архив")


def build_s3_upload_command(path: Path, settings: dict[str, Any]) -> list[str]:
    bucket = validate_s3_bucket(settings["bucket"])
    prefix = settings.get("prefix", "").strip("/")
    if any(part == ".." for part in prefix.split("/")):
        raise DBUError("S3 prefix не может содержать сегмент '..'")
    key = f"{prefix}/{path.name}" if prefix else path.name
    destination = f"s3://{bucket}/{key}"
    command = ["aws", "s3", "cp", str(path), destination, "--only-show-errors", "--no-progress"]
    endpoint = settings.get("endpoint_url", "").strip()
    profile = settings.get("profile", "").strip()
    region = settings.get("region", "").strip()
    if endpoint:
        command.extend(["--endpoint-url", endpoint])
    if profile:
        command.extend(["--profile", profile])
    if region:
        command.extend(["--region", region])
    return command


def upload_to_s3(path: Path, settings: dict[str, Any]) -> str:
    if shutil.which("aws") is None:
        raise DBUError("Для S3 загрузок нужна команда aws (AWS CLI v2)")
    command = build_s3_upload_command(path, settings)
    run_command(command)
    return command[4]


def load_secrets() -> dict[str, str]:
    if not SECRETS_FILE.exists():
        return {}
    try:
        loaded = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"ПРЕДУПРЕЖДЕНИЕ: не удалось прочитать {SECRETS_FILE}: {exc}")
        return {}
    if not isinstance(loaded, dict):
        log(f"ПРЕДУПРЕЖДЕНИЕ: {SECRETS_FILE} имеет некорректный формат")
        return {}
    return {str(key): str(value) for key, value in loaded.items() if isinstance(value, str)}


def save_secrets(secrets: dict[str, str]) -> None:
    SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".secrets-",
            suffix=".json",
            dir=SECRETS_FILE.parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(secrets, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        temporary.chmod(0o600)
        os.replace(temporary, SECRETS_FILE)
    except OSError as exc:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise DBUError(f"Не удалось сохранить секреты уведомлений: {exc}") from exc


def notification_secret(name: str) -> str:
    env_name = {
        "webhook_url": "DBU_WEBHOOK_URL",
        "telegram_bot_token": "DBU_TELEGRAM_BOT_TOKEN",
        "telegram_chat_id": "DBU_TELEGRAM_CHAT_ID",
    }[name]
    return os.environ.get(env_name) or load_secrets().get(name, "")


def build_webhook_payload(event: str, message: str) -> dict[str, str]:
    return {
        "text": message,
        "content": message,
        "event": event,
        "source": "dbu",
    }


def post_json(url: str, payload: dict[str, Any], timeout: int = 10) -> None:
    import urllib.error
    import urllib.request

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "dbu-backup",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise DBUError(f"HTTP-уведомление не отправлено: {exc}") from exc


def send_notification(event: str, message: str) -> bool:
    """Best-effort notification. Never raises."""
    try:
        settings = load_settings()["notifications"]
        if not settings["enabled"]:
            return False
        text = message[:3800]
        channel = settings["channel"]
        if channel == "telegram":
            token = notification_secret("telegram_bot_token")
            chat_id = notification_secret("telegram_chat_id")
            if not token or not chat_id:
                log("ПРЕДУПРЕЖДЕНИЕ: уведомления включены, но Telegram token/chat_id не заданы")
                return False
            post_json(
                f"https://api.telegram.org/bot{token}/sendMessage",
                {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            )
        else:
            url = notification_secret("webhook_url")
            if not url:
                log("ПРЕДУПРЕЖДЕНИЕ: уведомления включены, но webhook URL не задан")
                return False
            post_json(url, build_webhook_payload(event, text))
        return True
    except DBUError as exc:
        log(f"ПРЕДУПРЕЖДЕНИЕ: {exc}")
        return False
    except Exception as exc:  # noqa: BLE001 - notifications must never break backup
        log(f"ПРЕДУПРЕЖДЕНИЕ: уведомление не отправлено: {exc}")
        return False


def notify_backup_result(success: bool, detail: str) -> None:
    settings = load_settings()["notifications"]
    if not settings["enabled"]:
        return
    if success and not settings["on_success"]:
        return
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    host = os.uname().nodename if hasattr(os, "uname") else "host"
    if success:
        message = f"✅ DBU: резервная копия создана\n{host}\n{stamp}\n{detail}"
    else:
        message = f"❌ DBU: резервная копия не создана\n{host}\n{stamp}\n{detail}"
    send_notification("backup_success" if success else "backup_failure", message)


def build_database_dump_command(
    container: str, preset: dict[str, str]
) -> list[str]:
    engine = preset["engine"]
    username = preset.get("username", "").strip()
    if engine == "postgresql":
        return [
            "docker",
            "exec",
            container,
            "pg_dumpall",
            "--clean",
            "--if-exists",
            "--username",
            username or "postgres",
        ]
    if engine == "mysql":
        return [
            "docker",
            "exec",
            "-e",
            f"DBU_MYSQL_USER={username or 'root'}",
            container,
            "sh",
            "-c",
            'MYSQL_PWD="${MYSQL_ROOT_PASSWORD:-${MYSQL_PASSWORD:-}}" '
            'exec mysqldump --all-databases --single-transaction --routines --events '
            '--triggers --user="${DBU_MYSQL_USER}"',
        ]
    raise DBUError(f"Неизвестный DB engine: {engine}")


def create_database_dump(container: str, preset: dict[str, str], output: Path) -> None:
    command = build_database_dump_command(container, preset)
    with tempfile.TemporaryFile() as error_file:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=error_file,
            )
        except FileNotFoundError as exc:
            raise DBUError("Команда docker не найдена") from exc

        try:
            assert process.stdout is not None
            with process.stdout, gzip.open(output, "wb", compresslevel=6) as compressed:
                shutil.copyfileobj(process.stdout, compressed, length=1024 * 1024)
            return_code = process.wait()
        except KeyboardInterrupt:
            if process.poll() is None:
                try:
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            output.unlink(missing_ok=True)
            raise
        if return_code:
            error_file.seek(0)
            detail = error_file.read().decode("utf-8", errors="replace").strip()
            output.unlink(missing_ok=True)
            raise DBUError(
                f"Логический дамп {preset['engine']} из {container} не удался: "
                f"{detail or f'exit code {return_code}'}"
            )
        if output.stat().st_size <= 20:
            output.unlink(missing_ok=True)
            raise DBUError(f"Логический дамп из {container} пуст")


def restore_database_dump(container: str, dump: dict[str, Any], compressed_sql: BinaryIO) -> None:
    engine = dump.get("engine")
    username = str(dump.get("username") or ("postgres" if engine == "postgresql" else "root"))
    if engine == "postgresql":
        command = [
            "docker",
            "exec",
            "-i",
            "-e",
            f"DBU_PG_USER={username}",
            container,
            "sh",
            "-c",
            'PGPASSWORD="${POSTGRES_PASSWORD:-}" exec psql --username "${DBU_PG_USER}" '
            "--dbname postgres --set ON_ERROR_STOP=on",
        ]
    elif engine == "mysql":
        command = [
            "docker",
            "exec",
            "-i",
            "-e",
            f"DBU_MYSQL_USER={username}",
            container,
            "sh",
            "-c",
            'MYSQL_PWD="${MYSQL_ROOT_PASSWORD:-${MYSQL_PASSWORD:-}}" '
            'exec mysql --user="${DBU_MYSQL_USER}"',
        ]
    else:
        raise DBUError(f"Неизвестный DB engine в архиве: {engine}")
    try:
        with gzip.GzipFile(fileobj=compressed_sql, mode="rb") as sql_stream:
            run_streaming_command(command, source=sql_stream)
    except (OSError, EOFError) as exc:
        raise DBUError(f"Не удалось прочитать gzip logical dump: {exc}") from exc


def replace_cron_block(current: str, managed_lines: Sequence[str]) -> str:
    output: list[str] = []
    inside = False
    saw_begin = False
    saw_end = False
    for line in current.splitlines():
        if line == CRON_BEGIN:
            if inside:
                raise DBUError("Повреждён DBU-блок в crontab: повторный BEGIN")
            inside = True
            saw_begin = True
            continue
        if line == CRON_END:
            if not inside:
                raise DBUError("Повреждён DBU-блок в crontab: END без BEGIN")
            inside = False
            saw_end = True
            if output and not output[-1].strip():
                output.pop()
            continue
        if not inside:
            output.append(line)
    if inside or saw_begin != saw_end:
        raise DBUError("Повреждён DBU-блок в crontab; ручные записи не изменены")
    if not saw_begin and not managed_lines:
        return current

    if managed_lines:
        while output and not output[-1].strip():
            output.pop()
        if output:
            output.append("")
        output.extend([CRON_BEGIN, *managed_lines, CRON_END])
        return "\n".join(output) + "\n"
    updated = "\n".join(output)
    if current.endswith(("\n", "\r")) and updated:
        updated += "\n"
    return updated


def schedule_cron_lines(
    settings: dict[str, Any], *, python_path: str | None = None, script_path: str | None = None
) -> list[str]:
    schedule = settings["schedule"]
    if not schedule["enabled"]:
        return []
    hour, minute = validate_schedule_time(schedule["time"])
    frequency = schedule["frequency"]
    if frequency == "daily":
        day_of_week = "*"
    elif frequency == "weekly":
        day_of_week = str((schedule["weekday"] + 1) % 7)
    else:
        raise DBUError("Неподдерживаемая частота расписания")

    backup_dir = Path(settings["backup_dir"]).expanduser().resolve()
    quoted_dir = shlex.quote(str(backup_dir))
    executable = shlex.quote(python_path or sys.executable)
    script = shlex.quote(script_path or str(Path(__file__).resolve()))
    log_path = shlex.quote(str(backup_dir / "dbu-cron.log"))
    backup_command = (
        f"{executable} {script} --backup-dir {quoted_dir} backup "
        f"{'--all' if not schedule.get('containers') else ' '.join(shlex.quote(name) for name in schedule['containers'])} "
        "--yes"
    )
    retention_command = (
        f"{executable} {script} --backup-dir {quoted_dir} "
        f"prune --keep-days {settings['retention_days']} --yes"
    )
    cron_path = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    prune_minutes = (hour * 60 + minute + 10) % (24 * 60)
    prune_hour, prune_minute = divmod(prune_minutes, 60)
    return [
        f"{minute} {hour} * * {day_of_week} {cron_path} {backup_command} >> {log_path} 2>&1",
        f"{prune_minute} {prune_hour} * * * {cron_path} {retention_command} >> {log_path} 2>&1",
    ]


def apply_crontab(settings: dict[str, Any]) -> None:
    if shutil.which("crontab") is None:
        raise DBUError("Команда crontab не найдена. Установите cron/cronie и повторите настройку.")
    existing = run_command(["crontab", "-l"], check=False)
    current = existing.stdout.decode("utf-8", errors="replace")
    if existing.returncode:
        detail = existing.stderr.decode("utf-8", errors="replace").strip()
        if "no crontab" not in detail.lower():
            raise DBUError(detail or "Не удалось прочитать текущий crontab")
        current = ""
    block = schedule_cron_lines(settings)
    updated = replace_cron_block(current, block)
    if updated == current:
        return
    result = run_command(["crontab", "-"], check=False, input_data=updated.encode("utf-8"))
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DBUError(detail or "Не удалось обновить crontab")


def update_settings(settings: dict[str, Any], *, sync_cron: bool) -> None:
    previous = load_settings()
    save_settings(settings)
    if not sync_cron:
        return
    try:
        apply_crontab(settings)
    except DBUError:
        save_settings(previous)
        raise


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
            stopped.append(name)
            try:
                run_command(["docker", "container", "stop", "-t", str(timeout), name])
            except BaseException:
                try:
                    if (docker_inspect(name).get("State") or {}).get("Running"):
                        stopped.remove(name)
                except DBUError:
                    pass
                raise
    except BaseException:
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
        except KeyboardInterrupt:
            if process.poll() is None:
                try:
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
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
    tar_options = "--numeric-owner --acls --xattrs -czpf -"
    snapshot_script = (
        f"if [ -d {MOUNT_TARGET} ]; then "
        f"exec tar --one-file-system {tar_options} -C {MOUNT_TARGET} .; "
        f"elif [ -f {MOUNT_TARGET} ]; then "
        f"exec tar {tar_options} -C / dbu-data; "
        "else echo 'mount source is neither a file nor a directory' >&2; exit 1; fi"
    )
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--mount",
        mount_argument(mount, readonly=True),
        "--entrypoint",
        "/bin/sh",
        HELPER_IMAGE,
        "-c",
        snapshot_script,
    ]
    with output.open("wb") as stream:
        run_streaming_command(command, stdout=stream)


def preflight_bind_mount(container: str, mount: dict[str, Any]) -> str:
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--mount",
        mount_argument(mount, readonly=True),
        "--entrypoint",
        "/bin/sh",
        HELPER_IMAGE,
        "-c",
        f"if [ -d {MOUNT_TARGET} ]; then printf directory; "
        f"elif [ -f {MOUNT_TARGET} ]; then printf file; else exit 3; fi",
    ]
    result = run_command(command, check=False)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        if "bind source path does not exist" in detail.lower():
            raise DBUError(
                f"Bind source для {container}:{mount['destination']} отсутствует на Docker-хосте: "
                f"{mount['source']}. Контейнеры не остановлены; восстановите путь и повторите бэкап."
            )
        raise DBUError(
            f"Не удалось проверить bind mount {container}:{mount['destination']} "
            f"({mount['source']}): {detail}"
        )
    kind = result.stdout.decode("utf-8", errors="replace").strip()
    if kind not in {"directory", "file"}:
        raise DBUError(
            f"Неизвестный тип bind source {mount['source']} для "
            f"{container}:{mount['destination']}"
        )
    return kind


def preflight_bind_mounts(inspects: dict[str, dict[str, Any]]) -> dict[tuple[str, str], str]:
    kinds: dict[tuple[str, str], str] = {}
    for container, inspect in inspects.items():
        for mount in persistent_mounts(inspect):
            if mount["type"] == "bind":
                log(f"Проверяю bind mount {container}:{mount['destination']}")
                kinds[(container, mount["destination"])] = preflight_bind_mount(container, mount)
    return kinds


def capture_compose_projects(
    inspects: dict[str, dict[str, Any]], stage: Path, checksums: dict[str, str]
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, tuple[str, ...]], list[dict[str, Any]]] = {}
    for container_name, inspect in inspects.items():
        labels = (inspect.get("Config") or {}).get("Labels") or {}
        project = labels.get("com.docker.compose.project")
        working_dir = labels.get("com.docker.compose.project.working_dir")
        config_files = labels.get("com.docker.compose.project.config_files")
        service = labels.get("com.docker.compose.service")
        if not (project and working_dir and config_files and service):
            continue
        files = tuple(
            str(
                (Path(value.strip()).expanduser() if Path(value.strip()).is_absolute() else Path(working_dir) / value.strip()).resolve()
            )
            for value in config_files.split(",")
            if value.strip()
        )
        if not files:
            continue
        key = (str(project), str(Path(working_dir).expanduser().resolve()), files)
        groups.setdefault(key, []).append(
            {
                "name": container_name,
                "service": str(service),
                "number": str(labels.get("com.docker.compose.container-number", "1")),
            }
        )

    projects: list[dict[str, Any]] = []
    for (project, working_dir, config_files), containers in groups.items():
        command = ["docker", "compose", "--project-directory", working_dir]
        for config_file in config_files:
            command.extend(["--file", config_file])
        command.extend(["config", "--format", "json"])
        result = run_command(command, check=False)
        if result.returncode:
            log(f"ПРЕДУПРЕЖДЕНИЕ: Compose-конфиг проекта {project} не сохранён")
            continue
        try:
            resolved_config = json.loads(result.stdout)
        except json.JSONDecodeError:
            log(f"ПРЕДУПРЕЖДЕНИЕ: Compose вернул некорректный config для {project}")
            continue
        if not isinstance(resolved_config, dict) or not isinstance(
            resolved_config.get("services"), dict
        ):
            log(f"ПРЕДУПРЕЖДЕНИЕ: Compose config проекта {project} не содержит services")
            continue

        project_slug = safe_component(project)
        config_path = stage / "compose" / project_slug / "compose.json"
        config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        config_path.write_text(json.dumps(resolved_config, indent=2), encoding="utf-8")
        config_path.chmod(0o600)
        relative = config_path.relative_to(stage).as_posix()
        checksums[relative] = file_hash(config_path)

        all_names_result = run_command(
            [
                "docker",
                "container",
                "ls",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--format",
                "{{.Names}}",
            ],
            check=False,
        )
        project_names = set(
            all_names_result.stdout.decode("utf-8", errors="replace").splitlines()
        )
        saved_names = {item["name"] for item in containers}
        projects.append(
            {
                "name": project,
                "working_dir": working_dir,
                "config_archive": relative,
                "complete": not all_names_result.returncode and project_names <= saved_names,
                "containers": containers,
            }
        )
    return projects


def prepare_compose_restore_config(
    config: dict[str, Any],
    project: dict[str, Any],
    container_records: Sequence[dict[str, Any]],
    restore_dir: Path,
    target_project: str,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    config = copy.deepcopy(config)
    services = config.get("services")
    if not isinstance(services, dict):
        raise DBUError("Compose config не содержит services")
    records_by_name = {record.get("name"): record for record in container_records}
    bind_kinds: dict[tuple[str, str], str] = {}
    services_by_name: dict[str, list[dict[str, Any]]] = {}
    for saved in project.get("containers", []):
        service_name = saved.get("service")
        record = records_by_name.get(saved.get("name"))
        if not service_name or not record:
            continue
        services_by_name.setdefault(service_name, []).append(record)
        for mount in record.get("mounts", []):
            if mount.get("type") == "bind":
                bind_kinds[(service_name, mount.get("destination", ""))] = mount.get(
                    "source_kind", "directory"
                )

    image_overrides: dict[str, str] = {}
    warnings: list[str] = []
    for service_name, records in services_by_name.items():
        refs = {record.get("image_ref") for record in records if record.get("image_ref")}
        if len(records) == 1 and len(refs) == 1:
            image_overrides[service_name] = next(iter(refs))
        elif len(refs) > 1:
            warnings.append(
                f"Для replicated service {service_name} snapshot images различаются; будет использован исходный image."
            )

    for service_name, service in services.items():
        if not isinstance(service, dict):
            raise DBUError(f"Некорректная Compose service: {service_name}")
        service.pop("container_name", None)
        # docker compose config already resolves env_file values into environment.
        service.pop("env_file", None)
        if service_name in image_overrides:
            service["image"] = image_overrides[service_name]
            service.pop("build", None)

        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            raise DBUError(f"Неподдерживаемый формат volumes для service {service_name}")
        for volume in volumes:
            if not isinstance(volume, dict) or volume.get("type") != "bind":
                continue
            target = str(volume.get("target") or "")
            target_path = PurePosixPath(target)
            if not target_path.is_absolute() or any(part == ".." for part in target_path.parts):
                raise DBUError(f"Небезопасный Compose bind target: {target}")
            path_parts = target_path.parts[1:] or ("root",)
            host_source = restore_dir / "binds" / safe_component(service_name) / Path(*path_parts)
            kind = bind_kinds.get((service_name, target), "directory")
            if kind == "file":
                host_source.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                host_source.touch(exist_ok=True)
            else:
                host_source.mkdir(parents=True, exist_ok=True, mode=0o700)
            volume["source"] = str(host_source)

    for resource_group in ("volumes", "networks"):
        resources = config.get(resource_group, {})
        if isinstance(resources, dict):
            for resource in resources.values():
                if isinstance(resource, dict):
                    resource.pop("external", None)
                    resource.pop("name", None)
    config["name"] = target_project
    return config, image_overrides, warnings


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
    settings = load_settings()
    encryption = settings["encryption"]
    s3_settings = settings["s3"]
    recipient = validate_age_recipient(encryption["recipient"]) if encryption["enabled"] else ""
    if encryption["enabled"]:
        require_age()
    if s3_settings["enabled"] and shutil.which("aws") is None:
        raise DBUError("S3 uploads включены, но AWS CLI не найден; установите AWS CLI v2")

    unique_names = list(dict.fromkeys(names))
    inspects = {name: docker_inspect(name) for name in unique_names}
    bind_mount_kinds = preflight_bind_mounts(inspects)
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
    archive_label = archive_name_label(unique_names)
    archive_stem = f"{BACKUP_PREFIX}{stamp}-{archive_label}"
    output_suffix = ".tar.age" if encryption["enabled"] else ".tar"
    output = backup_dir / f"{archive_stem}{output_suffix}"
    suffix = 1
    while output.exists():
        output = backup_dir / f"{archive_stem}-{suffix}{output_suffix}"
        suffix += 1

    temporary_archive: Path | None = backup_dir / f".{archive_stem}.tar.part"
    encrypted_temporary: Path | None = (
        backup_dir / f".{output.name}.part" if encryption["enabled"] else None
    )
    database_stage = Path(tempfile.mkdtemp(prefix=".dbu-database-", dir=backup_dir))
    database_dumps: dict[str, Path] = {}
    try:
        for name, inspect in inspects.items():
            preset = settings["database_presets"].get(name)
            if not preset:
                continue
            if not (inspect.get("State") or {}).get("Running"):
                raise DBUError(
                    f"Для logical dump {preset['engine']} контейнер {name} должен быть запущен"
                )
            dump_path = database_stage / f"{safe_component(name)}.sql.gz"
            log(f"Создаю logical dump {preset['engine']} для {name}")
            create_database_dump(name, preset, dump_path)
            database_dumps[name] = dump_path

        stopped = stop_containers(inspects, timeout)
        with tempfile.TemporaryDirectory(prefix=".dbu-stage-", dir=backup_dir) as temp:
            stage = Path(temp)
            container_records: list[dict[str, Any]] = []
            checksums: dict[str, str] = {}
            compose_projects = capture_compose_projects(inspects, stage, checksums)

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
                all_mounts = inspect.get("Mounts") or []
                mounts = persistent_mounts(inspect)
                persistent_mount_count = sum(
                    1 for mount in all_mounts if mount.get("Type") in {"volume", "bind"}
                )
                if persistent_mount_count > len(mounts):
                    log(
                        f"Пропущено виртуальных/неподдерживаемых mounts: "
                        f"{persistent_mount_count - len(mounts)}"
                    )
                database_dump_record: dict[str, str] | None = None
                if name in database_dumps:
                    database_relative = f"containers/{slug}/database.sql.gz"
                    database_path = stage / database_relative
                    shutil.copyfile(database_dumps[name], database_path)
                    database_path.chmod(0o600)
                    checksums[database_relative] = file_hash(database_path)
                    database_dump_record = {
                        "engine": settings["database_presets"][name]["engine"],
                        "username": settings["database_presets"][name]["username"],
                        "archive": database_relative,
                    }
                for index, mount in enumerate(mounts):
                    archive_name = f"mount-{index:03d}.tar"
                    mount_path = mounts_dir / archive_name
                    log(f"Сохраняю {name}:{mount['destination']} ({mount['type']})")
                    snapshot_mount(mount, mount_path)
                    mount_path.chmod(0o600)
                    relative = mount_path.relative_to(stage).as_posix()
                    checksums[relative] = file_hash(mount_path)
                    mount_record = {**mount, "archive": relative}
                    if mount["type"] == "bind":
                        mount_record["source_kind"] = bind_mount_kinds.get(
                            (name, mount["destination"]), "directory"
                        )
                    mount_records.append(mount_record)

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
                        "database_dump": database_dump_record,
                    }
                )

            manifest = {
                "format_version": FORMAT_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "backup_id": backup_id,
                "source_host": os.uname().nodename if hasattr(os, "uname") else None,
                "helper_image": HELPER_IMAGE,
                "encryption": {
                    "algorithm": "age",
                    "recipient": recipient,
                }
                if encryption["enabled"]
                else {"algorithm": "none"},
                "containers": container_records,
                "compose_projects": compose_projects,
                "files": checksums,
                "notes": [
                    "inspect.json and image metadata may contain credentials and secrets.",
                    "resolved Compose configs may contain interpolated environment secrets.",
                    "tmpfs and other non-persistent mounts are not included.",
                    "bind mounts under proc, sys, dev, or run are excluded; tar does not cross device boundaries.",
                    "configured PostgreSQL/MySQL logical dumps are stored as gzip-compressed SQL files.",
                ],
            }
            manifest_path = stage / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            manifest_path.chmod(0o600)

            root_name = f"dbu_backup_{backup_id}"
            assert temporary_archive is not None
            with tarfile.open(temporary_archive, mode="w", format=tarfile.PAX_FORMAT) as archive:
                archive.add(manifest_path, arcname=f"{root_name}/manifest.json")
                for relative in checksums:
                    archive.add(stage / relative, arcname=f"{root_name}/{relative}")
            temporary_archive.chmod(0o600)
            verify_archive(temporary_archive)
            if encryption["enabled"]:
                assert encrypted_temporary is not None
                log("Шифрую архив age")
                age_encrypt(temporary_archive, encrypted_temporary, recipient)
                encrypted_temporary.chmod(0o600)
                os.replace(encrypted_temporary, output)
                temporary_archive.unlink()
            else:
                os.replace(temporary_archive, output)
            output.chmod(0o600)
    except BaseException:
        operation_failed = True
        if temporary_archive is not None:
            temporary_archive.unlink(missing_ok=True)
        if encrypted_temporary is not None:
            encrypted_temporary.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(database_stage, ignore_errors=True)
        failed_restarts = restart_containers(stopped)
        if failed_restarts:
            message = "Не удалось автоматически запустить: " + ", ".join(failed_restarts)
            if operation_failed:
                log("КРИТИЧНО: " + message)
            else:
                raise DBUError(message)

    log(f"Бэкап создан: {output} ({output.stat().st_size} bytes)")
    if s3_settings["enabled"]:
        try:
            destination = upload_to_s3(output, s3_settings)
        except DBUError as exc:
            raise DBUError(
                f"Локальная копия сохранена ({output}), но отправка в S3 не удалась: {exc}"
            ) from exc
        log(f"Архив отправлен в {destination}")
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


def verify_archive(
    path: Path,
    age_identity: Path | None = None,
    temp_dir: Path | None = None,
) -> dict[str, Any]:
    if not path.is_file():
        raise DBUError(f"Архив не найден: {path}")
    if path.suffix == ".age":
        temporary_parent = temp_dir if temp_dir is not None and temp_dir.is_dir() else None
        with tempfile.TemporaryDirectory(prefix=".dbu-decrypt-", dir=temporary_parent) as temp:
            decrypted = Path(temp) / "backup.tar"
            age_decrypt(path, decrypted, age_identity)
            decrypted.chmod(0o600)
            return verify_archive(decrypted)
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
                database_dump = container.get("database_dump")
                if database_dump:
                    dump_name = (
                        f"{root}/{safe_archive_path(database_dump['archive']).as_posix()}"
                    )
                    dump_member = members.get(dump_name)
                    if dump_member is None or not dump_member.isfile():
                        raise DBUError(f"Логический DB dump отсутствует: {dump_name}")
                    compressed = archive.extractfile(dump_member)
                    if compressed is None:
                        raise DBUError(f"Не удалось прочитать logical dump: {dump_name}")
                    with compressed, gzip.GzipFile(fileobj=compressed, mode="rb") as sql_stream:
                        while sql_stream.read(1024 * 1024):
                            pass
            return manifest
    except (tarfile.TarError, OSError, EOFError, json.JSONDecodeError, KeyError, TypeError) as exc:
        if isinstance(exc, DBUError):
            raise
        raise DBUError(f"Не удалось проверить архив {path}: {exc}") from exc


@contextmanager
def plaintext_archive(
    archive_path: Path, backup_dir: Path, age_identity: Path | None
) -> Iterator[Path]:
    if archive_path.suffix != ".age":
        yield archive_path
        return
    ensure_backup_dir(backup_dir)
    with tempfile.TemporaryDirectory(prefix=".dbu-compose-decrypt-", dir=backup_dir) as temp:
        decrypted = Path(temp) / "backup.tar"
        age_decrypt(archive_path, decrypted, age_identity)
        decrypted.chmod(0o600)
        yield decrypted


def extract_archive_member(archive_path: Path, relative: str, destination: Path) -> None:
    safe_relative = safe_archive_path(relative)
    with tarfile.open(archive_path, mode="r:") as archive:
        members = _archive_members(archive)
        manifest_names = [
            name for name, member in members.items()
            if name.endswith("/manifest.json") and member.isfile()
        ]
        if len(manifest_names) != 1:
            raise DBUError("В архиве отсутствует корректный manifest.json")
        root = manifest_names[0].rsplit("/", 1)[0]
        member = members.get(f"{root}/{safe_relative.as_posix()}")
        if member is None or not member.isfile():
            raise DBUError(f"Файл в архиве не найден: {relative}")
        source = archive.extractfile(member)
        if source is None:
            raise DBUError(f"Не удалось прочитать файл из архива: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with source, destination.open("wb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        destination.chmod(0o600)


def scan_tar_stream(stream: BinaryIO, label: str) -> tuple[int, int]:
    """Fully read a tar stream and return (file_count, total_bytes)."""
    files = 0
    total = 0
    try:
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            for member in archive:
                safe_archive_path(member.name)
                if member.issym() or member.islnk():
                    validate_link(member)
                elif not (member.isfile() or member.isdir()):
                    raise DBUError(f"{label}: недопустимый тип файла {member.name}")
                if not member.isfile():
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    raise DBUError(f"{label}: не удалось прочитать {member.name}")
                with handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                files += 1
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise DBUError(f"{label}: повреждённый tar: {exc}") from exc
    finally:
        stream.seek(0)
    return files, total


def human_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def dry_run_restore(
    archive_path: Path,
    backup_dir: Path,
    *,
    age_identity: Path | None = None,
    selected_container: str | None = None,
) -> int:
    """Read-only restore rehearsal. Returns the number of problems found."""
    problems: list[str] = []
    with plaintext_archive(archive_path, backup_dir, age_identity) as plain_archive:
        manifest = verify_archive(plain_archive)
        records = manifest["containers"]
        if selected_container:
            records = [container_record(manifest, selected_container)]
        print(f"Архив: {archive_path.name}")
        print(f"Создан: {manifest.get('created_at', 'неизвестно')}")
        encryption = manifest.get("encryption") or {}
        print(f"Шифрование: {encryption.get('algorithm', 'none')}")
        print(f"Контейнеров: {len(records)}")
        if manifest.get("compose_projects"):
            print(f"Compose-проектов: {len(manifest['compose_projects'])}")
        print("")

        with tarfile.open(plain_archive, mode="r:") as outer:
            members = _archive_members(outer)
            root = next(
                name for name in members if name.endswith("/manifest.json")
            ).rsplit("/", 1)[0]

            for record in records:
                name = record["name"]
                print(f"[{name}]")
                live_inspect: dict[str, Any] | None = None
                try:
                    live_inspect = docker_inspect(name)
                except DBUError:
                    print("  контейнер: не найден на этом Docker-хосте")
                    print("  при восстановлении потребуется сначала создать его")

                live_mounts = (
                    {item["destination"]: item for item in persistent_mounts(live_inspect)}
                    if live_inspect
                    else {}
                )
                for mount in record.get("mounts", []):
                    label = f"{mount['type']} {mount['destination']}"
                    member_name = f"{root}/{safe_archive_path(mount['archive']).as_posix()}"
                    handle = outer.extractfile(members[member_name])
                    if handle is None:
                        problems.append(f"{name}: не читается снимок {label}")
                        print(f"  {label}: ОШИБКА чтения")
                        continue
                    try:
                        with handle:
                            files, total = scan_tar_stream(handle, f"{name} {label}")
                    except DBUError as exc:
                        problems.append(str(exc))
                        print(f"  {label}: ОШИБКА — {exc}")
                    else:
                        print(f"  {label}: {files} файлов, {human_size(total)}")

                    target = live_mounts.get(mount["destination"])
                    if live_inspect is None:
                        continue
                    if target is None:
                        problems.append(
                            f"{name}: у целевого контейнера нет mount {mount['destination']}"
                        )
                        print(f"    ВНИМАНИЕ: у живого контейнера нет этого mount")
                    elif target["type"] != mount["type"]:
                        problems.append(
                            f"{name}: тип mount {mount['destination']} не совпадает "
                            f"({target['type']} вместо {mount['type']})"
                        )

                image_relative = record.get("image_archive")
                if image_relative:
                    member_name = f"{root}/{safe_archive_path(image_relative).as_posix()}"
                    handle = outer.extractfile(members[member_name])
                    if handle is None:
                        problems.append(f"{name}: не читается snapshot-образ")
                    else:
                        try:
                            with handle:
                                files, total = scan_tar_stream(handle, f"{name} image")
                        except DBUError as exc:
                            problems.append(str(exc))
                            print(f"  snapshot-образ: ОШИБКА — {exc}")
                        else:
                            print(f"  snapshot-образ: {files} слоёв/файлов, {human_size(total)}")
                else:
                    print("  snapshot-образ: отсутствует")

                database_dump = record.get("database_dump")
                if database_dump:
                    member_name = (
                        f"{root}/{safe_archive_path(database_dump['archive']).as_posix()}"
                    )
                    handle = outer.extractfile(members[member_name])
                    if handle is None:
                        problems.append(f"{name}: не читается logical DB dump")
                    else:
                        try:
                            with handle, gzip.GzipFile(fileobj=handle, mode="rb") as sql:
                                total = 0
                                while True:
                                    chunk = sql.read(1024 * 1024)
                                    if not chunk:
                                        break
                                    total += len(chunk)
                        except (OSError, EOFError) as exc:
                            problems.append(f"{name}: повреждён logical DB dump: {exc}")
                            print(f"  DB dump ({database_dump['engine']}): ОШИБКА — {exc}")
                        else:
                            print(
                                f"  DB dump ({database_dump['engine']}): "
                                f"{human_size(total)} SQL после распаковки"
                            )
                if not record.get("mounts") and not image_relative and not database_dump:
                    print("  нет данных для восстановления")
                print("")

    if problems:
        print(f"Найдено проблем: {len(problems)}")
        for problem in problems:
            print(f"  - {problem}")
    else:
        print("Тест восстановления пройден: архивы читаются, mounts совместимы.")
    return len(problems)


def load_compose_snapshot_image(
    archive_path: Path, relative: str, backup_dir: Path
) -> None:
    with tempfile.NamedTemporaryFile(
        prefix="dbu-compose-image-", suffix=".tar", dir=backup_dir, delete=False
    ) as stream:
        image_path = Path(stream.name)
    try:
        extract_archive_member(archive_path, relative, image_path)
        run_command(["docker", "image", "load", "--input", str(image_path)])
    finally:
        image_path.unlink(missing_ok=True)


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
    tar_command = "tar --numeric-owner --same-owner --acls --xattrs -xzpf -"
    if clear_first:
        directory_restore = (
            f"find {MOUNT_TARGET} -mindepth 1 -maxdepth 1 -exec rm -rf -- {{}} + && "
            f"exec {tar_command} -C {MOUNT_TARGET}"
        )
    else:
        directory_restore = f"exec {tar_command} -C {MOUNT_TARGET}"
    file_restore = f"exec {tar_command} -C /"
    script = (
        f"if [ -d {MOUNT_TARGET} ]; then {directory_restore}; "
        f"elif [ -f {MOUNT_TARGET} ]; then {file_restore}; "
        "else echo 'mount target is neither a file nor a directory' >&2; exit 1; fi"
    )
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
        script,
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
    age_identity: Path | None = None,
) -> None:
    if archive_path.suffix == ".age":
        ensure_backup_dir(backup_dir)
        with tempfile.TemporaryDirectory(prefix=".dbu-decrypt-", dir=backup_dir) as temp:
            decrypted = Path(temp) / "backup.tar"
            age_decrypt(archive_path, decrypted, age_identity)
            decrypted.chmod(0o600)
            return restore_backup(
                decrypted,
                backup_dir,
                selected_container=selected_container,
                target_name=target_name,
                scope=scope,
                assume_yes=assume_yes,
            )
    ensure_docker()
    manifest = verify_archive(archive_path)
    record = container_record(manifest, selected_container)
    target = target_name or record["name"]
    restore_data = scope in {"all", "data"}
    restore_image = scope in {"all", "image"}
    restore_database = scope == "database"
    database_dump = record.get("database_dump")
    if restore_database and not database_dump:
        raise DBUError(f"В архиве для {record['name']} нет логического DB dump")
    ensure_backup_dir(backup_dir)
    if restore_data and record.get("mounts"):
        ensure_helper_image()
    target_inspect: dict[str, Any] | None = None
    matched_mounts: list[tuple[dict[str, Any], dict[str, Any]]] = []
    running = False

    if (restore_data and record.get("mounts")) or restore_database:
        target_inspect = docker_inspect(target)
        if restore_data and record.get("mounts"):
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
        if restore_database and not running:
            raise DBUError(
                f"Для импорта logical dump целевой контейнер {target} должен быть запущен"
            )

    actions: list[str] = []
    if restore_data:
        actions.append("перезаписаны данные выбранных mounts (с временным rollback-снимком)")
        if running:
            actions.append(f"остановлен и затем запущен {target}")
    if restore_image and record.get("image_archive"):
        actions.append("загружен snapshot-образ")
    if restore_database:
        actions.append(f"импортирован {database_dump['engine']} dump в {target} (данные БД будут заменены)")
    if not confirm("Будут выполнены действия: " + "; ".join(actions) + ". Продолжить?", assume_yes=assume_yes):
        raise DBUError("Восстановление отменено")

    stopped: list[str] = []
    operation_failed = False
    try:
        if running and restore_data:
            assert target_inspect is not None
            stopped = stop_containers({target: target_inspect}, timeout=30)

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
            if restore_database:
                member_name = f"{root}/{safe_archive_path(database_dump['archive']).as_posix()}"
                compressed = outer.extractfile(members[member_name])
                if compressed is None:
                    raise DBUError("Не удалось прочитать logical DB dump")
                log(f"Импортирую {database_dump['engine']} dump в {target}")
                with compressed:
                    restore_database_dump(target, database_dump, compressed)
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
    files = sorted(
        {*backup_dir.glob(f"{BACKUP_PREFIX}*.tar"), *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age")},
        key=lambda path: path.stat().st_mtime,
    )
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
        for path in {
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar"),
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age"),
        }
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
    width = shutil.get_terminal_size((100, 24)).columns
    max_label_width = max(16, width - 18)
    show_marks = marked is not None
    marked = marked or set()
    print(clear, end="")
    print(f"{cyan}{bold}◆ DBU  /  Docker Backup Util{reset}")
    print(f"{dim}{title}{reset}\n")
    for index, label in enumerate(options):
        display_label = "".join(character if character.isprintable() else " " for character in label)
        if len(display_label) > max_label_width:
            display_label = display_label[: max_label_width - 1] + "…"
        cursor = f"{green}{bold}▸{reset}" if index == selected else " "
        checkbox = f"[{ 'x' if index in marked else ' ' }] " if show_marks else ""
        number = f"{index + 1:>2}."
        if index == selected:
            print(f" {cursor} {highlight} {number} {checkbox}{display_label} {reset}")
        else:
            print(f"   {number} {checkbox}{display_label}")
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


def choose_multiple(
    title: str, options: Sequence[str], initial_selected: Sequence[int] = ()
) -> list[int]:
    if not options:
        return []
    initial = sorted({index for index in initial_selected if 0 <= index < len(options)})
    if not sys.stdin.isatty() or not sys.stdout.isatty() or sys.platform == "win32":
        print(f"\n{title}")
        for index, option in enumerate(options, start=1):
            marker = "x" if index - 1 in initial else " "
            print(f"[{marker}] {index}) {option}")
        print("Введите номера через запятую, 'all' — все, 'none' — ничего, Enter — оставить выбор")
        try:
            answer = input("> ").strip().lower()
        except EOFError:
            return []
        if not answer:
            return initial
        if answer == "all":
            return list(range(len(options)))
        if answer == "none":
            return []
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
    marked: set[int] = set(initial)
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


def pick_backup_directory(initial: Path) -> Path | None:
    current = initial.expanduser()
    if not current.is_dir():
        current = Path.home()
    while True:
        try:
            children = sorted(
                (path for path in current.iterdir() if path.is_dir() and not path.is_symlink()),
                key=lambda path: path.name.casefold(),
            )[:40]
        except OSError as exc:
            raise DBUError(f"Не удалось просмотреть {current}: {exc}") from exc
        options = [
            f"Выбрать этот каталог: {current}",
            "Ввести путь вручную",
            f"Перейти выше: {current.parent}",
            *[f"[каталог] {path.name}/" for path in children],
            "Отмена",
        ]
        choice = choose_menu("Выбор каталога для резервных копий", options)
        if choice is None or choice == len(options) - 1:
            return None
        if choice == 0:
            return current.resolve()
        if choice == 1:
            value = input(f"Путь [{current}]: ").strip()
            return Path(value).expanduser().resolve() if value else current.resolve()
        if choice == 2:
            current = current.parent
        else:
            current = children[choice - 3]


def schedule_label(schedule: dict[str, Any]) -> str:
    if not schedule["enabled"]:
        timing = "выключено"
    elif schedule["frequency"] == "daily":
        timing = f"ежедневно в {schedule['time']}"
    else:
        weekday_names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        timing = f"каждый {weekday_names[schedule['weekday']]} в {schedule['time']}"
    containers = schedule.get("containers", [])
    if not containers:
        container_scope = "все контейнеры"
    elif len(containers) <= 2:
        container_scope = ", ".join(containers)
    else:
        container_scope = f"{', '.join(containers[:2])} +{len(containers) - 2}"
    return f"{timing}; {container_scope}"


def configure_schedule(settings: dict[str, Any], backup_dir: Path) -> dict[str, Any]:
    choice = choose_menu(
        "Автоматический бэкап",
        ["Ежедневно", "Еженедельно", "Отключить расписание", "Назад"],
    )
    if choice is None or choice == 3:
        return settings

    candidate = copy.deepcopy(settings)
    if choice == 2:
        candidate["schedule"]["enabled"] = False
        update_settings(candidate, sync_cron=settings["schedule"]["enabled"])
        print("Автоматическое выполнение отключено")
        pause()
        return candidate

    frequency = "daily" if choice == 0 else "weekly"
    weekday = 0
    if frequency == "weekly":
        weekday = choose_menu(
            "День недели",
            ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"],
        )
        if weekday is None:
            return settings

    default_time = candidate["schedule"].get("time", "03:00")
    time_value = input(f"Время запуска по локальному времени сервера [{default_time}]: ").strip()
    time_value = time_value or default_time
    validate_schedule_time(time_value)

    candidate["backup_dir"] = str(backup_dir.expanduser().resolve())
    candidate["schedule"] = {
        "enabled": True,
        "frequency": frequency,
        "time": time_value,
        "weekday": weekday,
        "containers": candidate["schedule"].get("containers", []),
    }
    print(f"Будет запускаться: {schedule_label(candidate['schedule'])}")
    print("Запущенные выбранные контейнеры будут остановлены на время снимка и затем перезапущены.")
    print(f"Просроченные копии будут удаляться через {candidate['retention_days']} дней.")
    if not confirm("Установить это расписание в crontab?", assume_yes=False):
        return settings
    ensure_backup_dir(backup_dir)
    update_settings(candidate, sync_cron=True)
    print("Расписание сохранено в crontab")
    pause()
    return candidate


def configure_scheduled_containers(
    settings: dict[str, Any], backup_dir: Path
) -> dict[str, Any]:
    names = list_container_names()
    if not names:
        raise DBUError("Docker-контейнеры не найдены")
    saved_names = settings["schedule"].get("containers", [])
    if saved_names:
        selected_names = set(saved_names)
        initial = [index for index, name in enumerate(names) if name in selected_names]
        missing = sorted(selected_names - set(names))
        if missing:
            print("Не найдены сохранённые контейнеры: " + ", ".join(missing))
    else:
        initial = list(range(len(names)))

    selected = choose_multiple(
        "Контейнеры для расписания",
        names,
        initial_selected=initial,
    )
    if not selected:
        print("Выбор отменён: для расписания нужен хотя бы один контейнер")
        pause()
        return settings

    selected_names = [names[index] for index in selected]
    container_scope = [] if len(selected_names) == len(names) else selected_names
    candidate = copy.deepcopy(settings)
    candidate["backup_dir"] = str(backup_dir.expanduser().resolve())
    candidate["schedule"]["containers"] = container_scope
    if candidate["schedule"]["enabled"]:
        summary = "все контейнеры" if not container_scope else ", ".join(container_scope)
        if not confirm(
            f"Обновить расписание: теперь будут копироваться {summary}?",
            assume_yes=False,
        ):
            return settings
    update_settings(candidate, sync_cron=candidate["schedule"]["enabled"])
    if container_scope:
        print("Для расписания выбраны: " + ", ".join(container_scope))
    else:
        print("Для расписания выбраны все контейнеры")
    pause()
    return candidate


def configure_encryption(settings: dict[str, Any]) -> dict[str, Any]:
    current = settings["encryption"]
    state = "включено" if current["enabled"] else "выключено"
    choice = choose_menu(
        f"Шифрование архивов age ({state})",
        ["Включить или сменить публичный recipient", "Отключить для новых архивов", "Назад"],
    )
    if choice is None or choice == 2:
        return settings

    candidate = copy.deepcopy(settings)
    if choice == 1:
        candidate["encryption"]["enabled"] = False
        update_settings(candidate, sync_cron=False)
        print("Шифрование отключено для новых архивов; созданные .age архивы не изменены.")
        pause()
        return candidate

    require_age()
    previous_recipient = current.get("recipient", "")
    recipient = input(f"Публичный age recipient [{previous_recipient}]: ").strip()
    recipient = validate_age_recipient(recipient or previous_recipient)
    print("Приватный identity не сохраняется в DBU или на сервере.")
    print("Для восстановления потребуется файл identity, соответствующий этому recipient.")
    if not confirm("Шифровать все новые архивы этим recipient?", assume_yes=False):
        return settings
    candidate["encryption"] = {"enabled": True, "recipient": recipient}
    update_settings(candidate, sync_cron=False)
    print("Шифрование включено для новых архивов; старые архивы не изменены.")
    pause()
    return candidate


def configure_s3(settings: dict[str, Any]) -> dict[str, Any]:
    current = settings["s3"]
    state = "включено" if current["enabled"] else "выключено"
    choice = choose_menu(
        f"S3-копирование ({state})",
        ["Настроить bucket/endpoint/profile", "Включить отправку новых архивов", "Отключить отправку", "Назад"],
    )
    if choice is None or choice == 3:
        return settings

    candidate = copy.deepcopy(settings)
    if choice == 0:
        bucket_input = input(f"S3 bucket [{current['bucket']}]: ").strip()
        bucket = validate_s3_bucket(bucket_input or current["bucket"])
        prefix_input = input(f"Prefix внутри bucket [{current['prefix']}]: ").strip()
        prefix = current["prefix"] if not prefix_input else ("" if prefix_input == "-" else prefix_input.strip("/"))
        if any(part == ".." for part in prefix.split("/")):
            raise DBUError("S3 prefix не может содержать сегмент '..'")
        endpoint_input = input(
            f"S3 endpoint URL, пусто для AWS [{current['endpoint_url']}]: "
        ).strip()
        endpoint = current["endpoint_url"] if not endpoint_input else ("" if endpoint_input == "-" else endpoint_input)
        if endpoint:
            endpoint = validate_s3_endpoint(endpoint)
        profile_input = input(f"AWS CLI profile [{current['profile']}]: ").strip()
        profile = current["profile"] if not profile_input else ("" if profile_input == "-" else profile_input)
        region_input = input(f"AWS region [{current['region']}]: ").strip()
        region = current["region"] if not region_input else ("" if region_input == "-" else region_input)
        candidate["s3"] = {
            "enabled": current["enabled"],
            "bucket": bucket,
            "prefix": prefix,
            "endpoint_url": endpoint,
            "profile": profile,
            "region": region,
        }
        update_settings(candidate, sync_cron=False)
        print("S3 destination сохранён. Credentials DBU не хранит; используется AWS CLI profile/env/role.")
        pause()
        return candidate

    if choice == 1:
        bucket = validate_s3_bucket(current["bucket"])
        if shutil.which("aws") is None:
            raise DBUError("Установите AWS CLI v2 перед включением S3 загрузок")
        if not confirm(
            f"Загружать каждый новый архив в s3://{bucket}/{current['prefix']}?",
            assume_yes=False,
        ):
            return settings
        candidate["s3"]["enabled"] = True
        update_settings(candidate, sync_cron=False)
        print("S3 upload включён. Существующие архивы автоматически не загружаются.")
        pause()
        return candidate

    candidate["s3"]["enabled"] = False
    update_settings(candidate, sync_cron=False)
    print("S3 upload отключён для новых архивов; remote objects не удалены.")
    pause()
    return candidate


def container_environment(inspect: dict[str, Any], key: str) -> str:
    for item in (inspect.get("Config") or {}).get("Env") or []:
        name, separator, value = str(item).partition("=")
        if separator and name == key:
            return value
    return ""


def configure_database_presets(settings: dict[str, Any]) -> dict[str, Any]:
    presets = copy.deepcopy(settings["database_presets"])
    choice = choose_menu(
        "Логические дампы БД",
        [
            "Добавить/изменить DB preset",
            "Удалить DB preset",
            "Назад",
        ],
    )
    if choice is None or choice == 2:
        return settings

    candidate = copy.deepcopy(settings)
    if choice == 1:
        names = sorted(presets)
        if not names:
            print("DB presets ещё не настроены")
            pause()
            return settings
        selected = choose_menu("Выберите preset для удаления", names + ["Назад"])
        if selected is None or selected == len(names):
            return settings
        presets.pop(names[selected], None)
        candidate["database_presets"] = presets
        update_settings(candidate, sync_cron=False)
        print(f"DB preset удалён: {names[selected]}")
        pause()
        return candidate

    containers = list_container_names()
    if not containers:
        raise DBUError("Docker-контейнеры не найдены")
    selected = choose_menu("Выберите контейнер базы данных", containers + ["Назад"])
    if selected is None or selected == len(containers):
        return settings
    container_name = containers[selected]
    engine_index = choose_menu("Тип базы данных", ["PostgreSQL", "MySQL / MariaDB", "Назад"])
    if engine_index is None or engine_index == 2:
        return settings

    inspect = docker_inspect(container_name)
    if engine_index == 0:
        engine = "postgresql"
        default_user = container_environment(inspect, "POSTGRES_USER") or "postgres"
    else:
        engine = "mysql"
        default_user = (
            container_environment(inspect, "MYSQL_ROOT_USER")
            or container_environment(inspect, "MYSQL_USER")
            or "root"
        )
    username = input(f"Пользователь БД [{default_user}]: ").strip() or default_user
    candidate["database_presets"][container_name] = {
        "engine": engine,
        "username": username,
    }
    update_settings(candidate, sync_cron=False)
    print(
        f"Для {container_name} настроен {engine} logical dump. "
        "Пароль DBU не сохраняет; используется окружение контейнера."
    )
    pause()
    return candidate


def configure_notifications(settings: dict[str, Any]) -> dict[str, Any]:
    current = settings["notifications"]
    while True:
        choice = choose_menu(
            "Уведомления",
            [
                f"Уведомления: {'включены' if current['enabled'] else 'выключены'}",
                f"Сообщать об успехе: {'да' if current['on_success'] else 'нет'}",
                f"Канал: {'Telegram' if current['channel'] == 'telegram' else 'Webhook'}",
                "Настроить webhook URL",
                "Настроить Telegram token и chat_id",
                "Отправить тестовое уведомление",
                "Назад",
            ],
        )
        if choice is None or choice == 6:
            return settings

        candidate = copy.deepcopy(settings)
        if choice == 0:
            candidate["notifications"]["enabled"] = not current["enabled"]
            update_settings(candidate, sync_cron=False)
            current = candidate["notifications"]
            print("Уведомления включены" if current["enabled"] else "Уведомления выключены")
            pause()
        elif choice == 1:
            candidate["notifications"]["on_success"] = not current["on_success"]
            update_settings(candidate, sync_cron=False)
            current = candidate["notifications"]
            print(
                "Успешные бэкапы будут сопровождаться уведомлением"
                if current["on_success"]
                else "Уведомления об успехе отключены"
            )
            pause()
        elif choice == 2:
            channel = choose_menu("Канал уведомлений", ["Webhook", "Telegram", "Назад"])
            if channel is None or channel == 2:
                continue
            candidate["notifications"]["channel"] = "webhook" if channel == 0 else "telegram"
            update_settings(candidate, sync_cron=False)
            current = candidate["notifications"]
            print(f"Канал: {current['channel']}")
            pause()
        elif choice == 3:
            secrets = load_secrets()
            value = input(
                f"Webhook URL (Slack-compatible JSON) [{secrets.get('webhook_url', '')}]: "
            ).strip()
            if value:
                parsed = urlparse(value)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    raise DBUError("Webhook URL должен быть http(s) URL")
                if parsed.username or parsed.password:
                    raise DBUError("Не помещайте credentials в webhook URL")
                secrets["webhook_url"] = value
                save_secrets(secrets)
                print("Webhook URL сохранён в secrets.json (0600)")
            else:
                print("Webhook URL не изменён")
            pause()
        elif choice == 4:
            secrets = load_secrets()
            token = input("Telegram bot token (Enter — оставить текущий): ").strip()
            if token:
                secrets["telegram_bot_token"] = token
            chat_id = input(
                f"Telegram chat_id [{secrets.get('telegram_chat_id', '')}]: "
            ).strip()
            if chat_id:
                secrets["telegram_chat_id"] = chat_id
            save_secrets(secrets)
            print("Telegram credentials сохранены в secrets.json (0600)")
            pause()
        elif choice == 5:
            ok = send_notification("test", "🔔 DBU: тестовое уведомление")
            print("Уведомление отправлено" if ok else "Уведомление не отправлено; смотрите предупреждение выше")
            pause()
    return settings


def configure_storage_and_schedule(backup_dir: Path) -> Path:
    settings = load_settings()
    settings["backup_dir"] = str(backup_dir.expanduser().resolve())
    while True:
        choice = choose_menu(
            "Хранение и расписание",
            [
                f"Выбрать каталог копий ({backup_dir})",
                f"Расписание: {schedule_label(settings['schedule'])}",
                f"Контейнеры расписания: {schedule_label(settings['schedule']).split('; ', 1)[1]}",
                f"Срок хранения: {settings['retention_days']} дней",
                f"S3 upload: {'включён' if settings['s3']['enabled'] else 'выключен'}",
                f"Шифрование age: {'включено' if settings['encryption']['enabled'] else 'выключено'}",
                f"DB logical dumps: {len(settings['database_presets'])} preset(s)",
                f"Уведомления: {'включены' if settings['notifications']['enabled'] else 'выключены'}",
                "Назад",
            ],
        )
        if choice is None or choice == 8:
            return backup_dir

        if choice == 0:
            selected = pick_backup_directory(backup_dir)
            if selected is None:
                continue
            if selected.exists() and not selected.is_dir():
                raise DBUError(f"Это не каталог: {selected}")
            if not selected.exists() and not confirm(
                f"Создать каталог {selected}?", assume_yes=False
            ):
                continue
            ensure_backup_dir(selected)
            candidate = copy.deepcopy(settings)
            candidate["backup_dir"] = str(selected)
            update_settings(candidate, sync_cron=settings["schedule"]["enabled"])
            settings = candidate
            backup_dir = selected
            print(f"Каталог резервных копий: {backup_dir}")
            pause()
        elif choice == 1:
            settings = configure_schedule(settings, backup_dir)
        elif choice == 2:
            settings = configure_scheduled_containers(settings, backup_dir)
        elif choice == 3:
            current_days = settings["retention_days"]
            value = input(f"Хранить архивы (дней) [{current_days}]: ").strip()
            days = current_days if not value else int(value)
            if days < 1:
                raise DBUError("Срок хранения должен быть не меньше одного дня")
            candidate = copy.deepcopy(settings)
            candidate["retention_days"] = days
            update_settings(candidate, sync_cron=settings["schedule"]["enabled"])
            settings = candidate
            print(f"Срок хранения установлен: {days} дней")
            pause()
        elif choice == 4:
            settings = configure_s3(settings)
        elif choice == 5:
            settings = configure_encryption(settings)
        elif choice == 6:
            settings = configure_database_presets(settings)
        elif choice == 7:
            settings = configure_notifications(settings)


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
    try:
        archive = create_backup(
            [names[index] for index in selected],
            backup_dir,
            timeout=30,
            include_images=True,
            assume_yes=False,
        )
    except DBUError as exc:
        notify_backup_result(False, str(exc))
        raise
    notify_backup_result(True, f"{archive.name} ({human_size(archive.stat().st_size)})")
    pause()


def backup_display_name(path: Path) -> str:
    try:
        with tarfile.open(path, mode="r:") as archive:
            for member in archive:
                if not member.isfile() or not member.name.endswith("/manifest.json"):
                    continue
                if member.size > 1024 * 1024:
                    break
                stream = archive.extractfile(member)
                if stream is None:
                    break
                with stream:
                    manifest = json.load(stream)
                if not isinstance(manifest, dict):
                    break
                names = [
                    str(item["name"])
                    for item in manifest.get("containers", [])
                    if isinstance(item, dict) and item.get("name")
                ]
                if names:
                    timestamp = datetime.fromtimestamp(path.stat().st_mtime).astimezone().strftime(
                        "%Y-%m-%d %H:%M"
                    )
                    container_names = ", ".join(names)
                    return f"{timestamp} · {container_names}"
                break
    except (
        OSError,
        tarfile.TarError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        pass
    return path.name


def prompt_age_identity(identity: Path | None = None) -> Path:
    if identity is not None or os.environ.get("DBU_AGE_IDENTITY"):
        return resolve_age_identity(identity)
    if not sys.stdin.isatty():
        return resolve_age_identity(None)
    value = input("Путь к приватному age identity (ключ в DBU не сохраняется): ").strip()
    return resolve_age_identity(Path(value) if value else None)


def interactive_restore(backup_dir: Path) -> None:
    archives = sorted(
        {
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar"),
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age"),
        },
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not archives:
        print("Архивы DBU не найдены")
        pause()
        return
    archive_index = choose_menu(
        "Выберите резервную копию",
        [backup_display_name(path) for path in archives],
    )
    if archive_index is None:
        return
    archive_path = archives[archive_index]
    identity = prompt_age_identity() if archive_path.suffix == ".age" else None
    manifest = verify_archive(archive_path, age_identity=identity, temp_dir=backup_dir)
    records = manifest["containers"]
    if len(records) == 1:
        record_index = 0
    else:
        record_index = choose_menu("Выберите контейнер из архива", [item["name"] for item in records])
        if record_index is None:
            return
    record = records[record_index]
    scope_labels = [
        "Данные mounts (с заменой содержимого)",
        "Только snapshot-образ",
        "Данные и snapshot-образ",
    ]
    scopes = ["data", "image", "all"]
    if record.get("database_dump"):
        scope_labels.append(
            f"Logical dump {record['database_dump']['engine']} (перезапишет базы данных)"
        )
        scopes.append("database")
    scope_index = choose_menu(f"Что восстановить для {record['name']}", scope_labels)
    if scope_index is None:
        return
    scope = scopes[scope_index]
    target = input(f"Целевой контейнер [{record['name']}]: ").strip() or record["name"]
    restore_backup(
        archive_path,
        backup_dir,
        selected_container=record["name"],
        target_name=target,
        scope=scope,
        assume_yes=False,
        age_identity=identity,
    )
    pause()


def compose_restore_targets(project_name: str) -> dict[tuple[str, str], str]:
    result = run_command(
        [
            "docker",
            "container",
            "ls",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
        ]
    )
    ids = result.stdout.decode("utf-8", errors="replace").splitlines()
    if not ids:
        raise DBUError(f"Compose-проект {project_name} не создал контейнеры")
    targets: dict[tuple[str, str], str] = {}
    for inspect in docker_json("container", "inspect", *ids):
        labels = (inspect.get("Config") or {}).get("Labels") or {}
        service = labels.get("com.docker.compose.service")
        if not service:
            continue
        number = str(labels.get("com.docker.compose.container-number", "1"))
        targets[(str(service), number)] = str(inspect.get("Id") or "")
    return targets


def compose_project_name(value: str) -> str:
    name = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name):
        raise DBUError("Compose project name: lowercase буквы, цифры, '-' и '_' (первый символ — буква/цифра)")
    return name


def restore_compose_project(
    archive_path: Path,
    manifest: dict[str, Any],
    project: dict[str, Any],
    backup_dir: Path,
) -> None:
    if not project.get("complete"):
        raise DBUError(
            f"Бэкап содержит не все контейнеры Compose-проекта {project['name']}. "
            "Создайте новый архив, выбрав все контейнеры проекта."
        )
    if shutil.which("docker") is None:
        raise DBUError("Docker CLI не найден")
    run_command(["docker", "compose", "version"])

    base_dir = pick_backup_directory(Path.home())
    if base_dir is None:
        return
    original_name = str(project["name"])
    default_name = re.sub(r"[^a-z0-9_-]+", "-", original_name.lower()).strip("-_")
    default_name = (default_name[:42] or "compose") + "-restored"
    timestamp = datetime.now().strftime("%y%m%d%H%M%S")
    default_name = f"{default_name}-{timestamp}"
    target_project = input(f"Новое имя Compose-проекта [{default_name}]: ").strip() or default_name
    target_project = compose_project_name(target_project)
    if target_project == original_name:
        raise DBUError("Для side-by-side восстановления нужно новое имя Compose-проекта")

    existing = run_command(
        [
            "docker",
            "container",
            "ls",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={target_project}",
        ],
        check=False,
    )
    if existing.returncode:
        detail = existing.stderr.decode("utf-8", errors="replace").strip()
        raise DBUError(detail or "Не удалось проверить существующий Compose project")
    if existing.stdout.strip():
        raise DBUError(f"Compose-проект {target_project} уже существует; выберите другое имя")

    restore_dir = base_dir / f"dbu-compose-{target_project}"
    if restore_dir.exists():
        raise DBUError(f"Каталог восстановления уже существует: {restore_dir}")
    container_count = len(project.get("containers", []))
    print(f"Будет создан отдельный Compose-проект {target_project} в {restore_dir}.")
    print(f"Будет восстановлено контейнеров: {container_count}; bind mounts будут изолированы в этой папке.")
    print("Проверьте host ports и внешние secrets/configs; они могут потребовать ручной настройки.")
    if not confirm("Создать проект, восстановить данные и запустить сервисы?", assume_yes=False):
        return

    restore_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    try:
        compose_path = restore_dir / "compose.yaml"
        extract_archive_member(archive_path, project["config_archive"], compose_path)
        try:
            config = json.loads(compose_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DBUError(f"Compose config в архиве некорректен: {exc}") from exc

        config, image_overrides, warnings = prepare_compose_restore_config(
            config,
            project,
            manifest["containers"],
            restore_dir,
            target_project,
        )
        compose_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
        compose_path.chmod(0o600)
        for warning in warnings:
            log("ПРЕДУПРЕЖДЕНИЕ: " + warning)

        records_by_name = {item["name"]: item for item in manifest["containers"]}
        image_records: dict[str, dict[str, Any]] = {}
        for saved in project["containers"]:
            record = records_by_name.get(saved["name"])
            if record and record.get("image_ref") in image_overrides.values():
                image_records.setdefault(record["image_ref"], record)
        for image_ref, record in image_records.items():
            if record.get("image_archive"):
                log(f"Загружаю snapshot image {image_ref}")
                load_compose_snapshot_image(archive_path, record["image_archive"], backup_dir)

        profiles: set[str] = set()
        for saved in project["containers"]:
            service = config["services"].get(saved["service"], {})
            profiles.update(service.get("profiles", []) if isinstance(service, dict) else [])
        compose_base = ["docker", "compose", "--project-name", target_project]
        for profile in sorted(profiles):
            compose_base.extend(["--profile", str(profile)])
        compose_base.extend(["--file", str(compose_path)])

        log("Создаю Compose-контейнеры без запуска")
        run_command([*compose_base, "create"])
        targets = compose_restore_targets(target_project)
        targets_by_source: dict[str, str] = {}
        for saved in project["containers"]:
            key = (str(saved["service"]), str(saved.get("number", "1")))
            target_id = targets.get(key)
            if not target_id:
                raise DBUError(f"Не найден target для Compose service {key[0]} container #{key[1]}")
            targets_by_source[saved["name"]] = target_id

        for saved in project["containers"]:
            record = records_by_name[saved["name"]]
            if record.get("mounts"):
                restore_backup(
                    archive_path,
                    backup_dir,
                    selected_container=saved["name"],
                    target_name=targets_by_source[saved["name"]],
                    scope="data",
                    assume_yes=True,
                )

        database_services = sorted(
            {
                str(saved["service"])
                for saved in project["containers"]
                if records_by_name[saved["name"]].get("database_dump")
            }
        )
        if database_services:
            log("Запускаю DB services для импорта logical dumps")
            run_command([*compose_base, "up", "-d", "--no-build", *database_services])
            targets = compose_restore_targets(target_project)
            for saved in project["containers"]:
                record = records_by_name[saved["name"]]
                if not record.get("database_dump"):
                    continue
                key = (str(saved["service"]), str(saved.get("number", "1")))
                target_id = targets.get(key)
                if target_id:
                    restore_backup(
                        archive_path,
                        backup_dir,
                        selected_container=saved["name"],
                        target_name=target_id,
                        scope="database",
                        assume_yes=True,
                    )

        log(f"Запускаю Compose-проект {target_project}")
        run_command([*compose_base, "up", "-d", "--no-build"])
    except (DBUError, OSError, ValueError) as exc:
        raise DBUError(
            f"Compose restore не завершён; проект может быть создан частично. "
            f"Каталог и config сохранены в {restore_dir}: {exc}"
        ) from exc
    print(f"Compose-проект запущен: {target_project}")
    print(f"Compose config: {compose_path}")


def interactive_restore_compose(backup_dir: Path) -> None:
    archives = sorted(
        {*backup_dir.glob(f"{BACKUP_PREFIX}*.tar"), *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age")},
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not archives:
        print("Архивы DBU не найдены")
        pause()
        return
    archive_index = choose_menu("Архив для Compose restore", [backup_display_name(path) for path in archives])
    if archive_index is None:
        return
    archive = archives[archive_index]
    identity = prompt_age_identity() if archive.suffix == ".age" else None
    with plaintext_archive(archive, backup_dir, identity) as plain_archive:
        manifest = verify_archive(plain_archive)
        projects = manifest.get("compose_projects", [])
        if not projects:
            print("В архиве нет сохранённой Compose-конфигурации")
            pause()
            return
        project_index = choose_menu(
            "Выберите Compose-проект",
            [
                f"{item['name']} ({len(item.get('containers', []))} контейнеров; "
                f"{'полный' if item.get('complete') else 'частичный'} архив)"
                for item in projects
            ],
        )
        if project_index is None:
            return
        restore_compose_project(plain_archive, manifest, projects[project_index], backup_dir)
    pause()


def interactive_verify_archive(backup_dir: Path) -> None:
    archives = sorted(
        {
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar"),
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age"),
        },
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not archives:
        print(f"Архивы DBU в {backup_dir} не найдены")
        pause()
        return

    labels = [backup_display_name(path) for path in archives]
    labels.append("Назад")
    selected = choose_menu(f"Архивы в {backup_dir}", labels)
    if selected is None or selected == len(archives):
        return

    archive = archives[selected]
    identity = prompt_age_identity() if archive.suffix == ".age" else None
    manifest = verify_archive(archive, age_identity=identity, temp_dir=backup_dir)
    names = ", ".join(item["name"] for item in manifest["containers"])
    print(f"Архив проверен: {names}")
    pause()


def interactive_test_restore(backup_dir: Path) -> None:
    archives = sorted(
        {
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar"),
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age"),
        },
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not archives:
        print(f"Архивы DBU в {backup_dir} не найдены")
        pause()
        return
    labels = [backup_display_name(path) for path in archives]
    labels.append("Назад")
    selected = choose_menu(f"Тест восстановления — архивы в {backup_dir}", labels)
    if selected is None or selected == len(archives):
        return
    archive = archives[selected]
    identity = prompt_age_identity() if archive.suffix == ".age" else None
    problems = dry_run_restore(archive, backup_dir, age_identity=identity)
    if problems:
        print("Архив формально читается, но есть замечания выше.")
    pause()


def interactive_upload_to_s3(backup_dir: Path) -> None:
    settings = load_settings()
    s3_settings = settings["s3"]
    if not s3_settings["enabled"]:
        raise DBUError("Сначала настройте и включите S3 upload в разделе хранения")
    archives = sorted(
        {
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar"),
            *backup_dir.glob(f"{BACKUP_PREFIX}*.tar.age"),
        },
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not archives:
        print("Локальные архивы DBU не найдены")
        pause()
        return
    index = choose_menu("Выберите архив для отправки в S3", [backup_display_name(path) for path in archives])
    if index is None:
        return
    archive = archives[index]
    if settings["encryption"]["enabled"] and archive.suffix != ".age":
        print("Внимание: выбран старый plaintext-архив; age включён только для новых копий.")
        if not confirm("Отправить этот незашифрованный архив в S3?", assume_yes=False):
            return
    destination = build_s3_upload_command(archive, s3_settings)[4]
    if not confirm(f"Загрузить {archive.name} в {destination}?", assume_yes=False):
        return
    uploaded_to = upload_to_s3(archive, s3_settings)
    log(f"Архив отправлен в {uploaded_to}")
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
                "Восстановить Compose-проект",
                "Список резервных копий",
                "Проверить архив",
                "Тест восстановления",
                "Проверить Docker и настройки",
                "Каталог копий и расписание",
                "Отправить архив в S3",
                "Обновить DBU с GitHub",
                "Выход",
            ],
        )
        if choice is None or choice == 10:
            return
        try:
            if choice == 0:
                interactive_backup(backup_dir)
            elif choice == 1:
                interactive_restore(backup_dir)
            elif choice == 2:
                interactive_restore_compose(backup_dir)
            elif choice == 3:
                list_backups(backup_dir)
                pause()
            elif choice == 4:
                interactive_verify_archive(backup_dir)
            elif choice == 5:
                interactive_test_restore(backup_dir)
            elif choice == 6:
                doctor(backup_dir)
                pause()
            elif choice == 7:
                backup_dir = configure_storage_and_schedule(backup_dir)
            elif choice == 8:
                interactive_upload_to_s3(backup_dir)
            elif choice == 9:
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
        default=None,
        help="каталог для этой операции (по умолчанию используется настройка DBU)",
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
    verify.add_argument("--identity", type=Path, help="путь к приватному age identity для .age архива")

    dry_run = subparsers.add_parser(
        "test", help="прочитать архив и показать, что восстановится, без записи в Docker"
    )
    dry_run.add_argument("archive", type=Path)
    dry_run.add_argument("--container", help="проверить только один контейнер из архива")
    dry_run.add_argument("--identity", type=Path, help="путь к приватному age identity для .age архива")

    restore = subparsers.add_parser("restore", help="восстановить данные и/или snapshot-образ")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--container", help="имя контейнера из архива")
    restore.add_argument("--target", help="существующий целевой контейнер (по умолчанию исходное имя)")
    restore.add_argument("--scope", choices=("all", "data", "image", "database"), default="all")
    restore.add_argument("--yes", action="store_true", help="подтвердить перезапись mount data")
    restore.add_argument("--identity", type=Path, help="путь к приватному age identity для .age архива")

    prune = subparsers.add_parser("prune", help="удалить архивы по сроку хранения")
    prune.add_argument("--keep-days", type=int, default=None)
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
    try:
        settings = load_settings()
        backup_dir = (
            args.backup_dir.expanduser()
            if args.backup_dir
            else Path(settings["backup_dir"]).expanduser()
        )
        if args.command == "backup":
            if args.timeout < 1:
                raise DBUError("--timeout должен быть не меньше 1 секунды")
            if args.all and args.containers:
                raise DBUError("Используйте либо --all, либо список контейнеров")
            names = list_container_names() if args.all else args.containers
            if not names:
                raise DBUError("Укажите имена контейнеров или --all")
            archive = create_backup(
                names,
                backup_dir,
                timeout=args.timeout,
                include_images=not args.skip_images,
                assume_yes=args.yes,
            )
            notify_backup_result(
                True,
                f"{archive.name} ({human_size(archive.stat().st_size)})",
            )
        elif args.command == "list":
            list_backups(backup_dir)
        elif args.command == "verify":
            manifest = verify_archive(
                args.archive.expanduser(),
                age_identity=args.identity,
                temp_dir=backup_dir,
            )
            names = ", ".join(item["name"] for item in manifest["containers"])
            print(f"Архив проверен: {names}")
        elif args.command == "test":
            problems = dry_run_restore(
                args.archive.expanduser(),
                backup_dir,
                age_identity=args.identity,
                selected_container=args.container,
            )
            if problems:
                return 1
        elif args.command == "restore":
            restore_backup(
                args.archive.expanduser(),
                backup_dir,
                selected_container=args.container,
                target_name=args.target,
                scope=args.scope,
                assume_yes=args.yes,
                age_identity=args.identity,
            )
        elif args.command == "prune":
            keep_days = args.keep_days if args.keep_days is not None else settings["retention_days"]
            prune_backups(backup_dir, keep_days, assume_yes=args.yes)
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
        if args.command == "backup":
            notify_backup_result(False, str(exc))
        print(f"DBU: ошибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nРабота завершена принудительно (Ctrl+C).", file=sys.stderr)
        return 130

if __name__ == "__main__":
    raise SystemExit(main())
