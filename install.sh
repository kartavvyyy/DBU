#!/usr/bin/env bash
set -Eeuo pipefail

REPOSITORY="kartavvyyy/DBU"
REF="${DBU_REF:-main}"
HELPER_IMAGE="${DBU_HELPER_IMAGE:-dbu-helper:1}"
ACTION="install"
MODE=""

for arg in "$@"; do
  case "$arg" in
    --install) ACTION="install" ;;
    --update) ACTION="update" ;;
    --remove) ACTION="remove" ;;
    --system) MODE="system" ;;
    --user) MODE="user" ;;
    --help|-h)
      cat <<'HELP'
DBU installer

Usage:
  install.sh [--user|--system]
  install.sh --update [--user|--system]
  install.sh --remove [--user|--system]

Default: install for the current user. System install requires root.
HELP
      exit 0
      ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

SOURCE_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
fi

CALLER_HOME="${HOME:-/root}"
if [[ -n "${SUDO_USER:-}" ]] && command -v getent >/dev/null 2>&1; then
  resolved_home="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
  [[ -n "$resolved_home" ]] && CALLER_HOME="$resolved_home"
fi

if [[ -z "$MODE" ]]; then
  if [[ "$ACTION" != "install" && "$SOURCE_DIR" == "/opt/dbu" ]]; then
    MODE="system"
  elif [[ "$ACTION" != "install" && "$SOURCE_DIR" == "$CALLER_HOME/.local/share/dbu" ]]; then
    MODE="user"
  elif [[ "$EUID" -eq 0 ]]; then
    MODE="system"
  else
    MODE="user"
  fi
fi

if [[ "$MODE" == "system" ]]; then
  if [[ "$EUID" -ne 0 ]]; then
    echo "Системная установка требует root. Используйте sudo." >&2
    exit 1
  fi
  INSTALL_DIR="/opt/dbu"
  BIN_PATH="/usr/local/bin/dbu"
else
  INSTALL_DIR="$CALLER_HOME/.local/share/dbu"
  BIN_PATH="$CALLER_HOME/.local/bin/dbu"
fi

if [[ "$ACTION" == "remove" ]]; then
  if [[ -L "$BIN_PATH" ]]; then
    link_target="$(readlink -f -- "$BIN_PATH" 2>/dev/null || true)"
    if [[ "$link_target" == "$INSTALL_DIR/dbu.py" ]]; then
      rm -- "$BIN_PATH"
    else
      echo "Не удаляю неизвестную ссылку: $BIN_PATH -> $link_target" >&2
      exit 1
    fi
  elif [[ -e "$BIN_PATH" ]]; then
    echo "Не удаляю существующий файл вместо ссылки: $BIN_PATH" >&2
    exit 1
  fi
  if [[ -d "$INSTALL_DIR" ]]; then
    if [[ ! -f "$INSTALL_DIR/.dbu-managed" ]]; then
      echo "Каталог не помечен как установка DBU; не удаляю: $INSTALL_DIR" >&2
      exit 1
    fi
    case "$INSTALL_DIR" in
      /opt/dbu|"$CALLER_HOME/.local/share/dbu") ;;
      *) echo "Отказ удалять неожиданный каталог: $INSTALL_DIR" >&2; exit 1 ;;
    esac
    rm -rf -- "$INSTALL_DIR"
  fi
  echo "DBU удалён. Архивы в DBU_BACKUP_DIR не затронуты."
  exit 0
fi

if [[ "$ACTION" == "update" && ! -f "$INSTALL_DIR/.dbu-managed" ]]; then
  echo "Установка DBU не найдена или не помечена как управляемая: $INSTALL_DIR" >&2
  exit 1
fi
if [[ "$ACTION" == "install" && -e "$INSTALL_DIR" && ! -f "$INSTALL_DIR/.dbu-managed" ]]; then
  echo "Каталог уже существует и не помечен как установка DBU: $INSTALL_DIR" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Требуется Python 3.11+ (python3 не найден)." >&2
  exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
  echo "Требуется Python 3.11 или новее." >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "Docker CLI не найден. Установите Docker отдельно, затем повторите установку." >&2
  exit 1
fi

if [[ -e "$BIN_PATH" && ! -L "$BIN_PATH" ]]; then
  echo "Не перезаписываю существующий файл: $BIN_PATH" >&2
  exit 1
fi
if [[ -L "$BIN_PATH" ]]; then
  current_target="$(readlink -f -- "$BIN_PATH" 2>/dev/null || true)"
  if [[ "$current_target" != "$INSTALL_DIR/dbu.py" ]]; then
    echo "Не перезаписываю чужую ссылку: $BIN_PATH -> $current_target" >&2
    exit 1
  fi
fi

STAGING="$(mktemp -d)"
cleanup() { rm -rf -- "$STAGING"; }
trap cleanup EXIT

download_from_gh() {
  local file="$1" destination="$2"
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    sudo -u "$SUDO_USER" gh api \
      "repos/$REPOSITORY/contents/$file?ref=$REF" \
      -H 'Accept: application/vnd.github.raw' > "$destination"
  else
    gh api "repos/$REPOSITORY/contents/$file?ref=$REF" \
      -H 'Accept: application/vnd.github.raw' > "$destination"
  fi
}

download_file() {
  local file="$1"
  local destination="$STAGING/$file"
  mkdir -p -- "$(dirname -- "$destination")"

  if [[ "$ACTION" == "install" && -n "$SOURCE_DIR" && -f "$SOURCE_DIR/$file" ]]; then
    cp -- "$SOURCE_DIR/$file" "$destination"
    return
  fi

  if command -v gh >/dev/null 2>&1; then
    if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
      if sudo -u "$SUDO_USER" gh auth status --hostname github.com >/dev/null 2>&1; then
        download_from_gh "$file" "$destination"
        return
      fi
    elif gh auth status --hostname github.com >/dev/null 2>&1; then
      download_from_gh "$file" "$destination"
      return
    fi
  fi

  if [[ -n "${GH_TOKEN:-}" ]] && command -v curl >/dev/null 2>&1; then
    curl -fsSL \
      -H "Authorization: Bearer ${GH_TOKEN}" \
      -H 'Accept: application/vnd.github.raw' \
      "https://api.github.com/repos/$REPOSITORY/contents/$file?ref=$REF" \
      -o "$destination"
    return
  fi

  if command -v curl >/dev/null 2>&1; then
    if curl -fsSL "https://raw.githubusercontent.com/$REPOSITORY/$REF/$file" \
      -o "$destination"; then
      return
    fi
  fi

  echo "Не удалось скачать $file. Для private-репозитория войдите через gh auth login." >&2
  exit 1
}

for file in dbu.py Dockerfile.helper README.md install.sh; do
  download_file "$file"
done

install -d -m 755 "$INSTALL_DIR" "$(dirname -- "$BIN_PATH")"
install -m 755 "$STAGING/dbu.py" "$INSTALL_DIR/dbu.py"
install -m 644 "$STAGING/Dockerfile.helper" "$INSTALL_DIR/Dockerfile.helper"
install -m 644 "$STAGING/README.md" "$INSTALL_DIR/README.md"
install -m 755 "$STAGING/install.sh" "$INSTALL_DIR/install.sh"
printf 'managed-by-dbu\n' > "$INSTALL_DIR/.dbu-managed"
chmod 644 "$INSTALL_DIR/.dbu-managed"
ln -sfn "$INSTALL_DIR/dbu.py" "$BIN_PATH"

echo "DBU установлен: $BIN_PATH"
if ! docker info --format '{{.ServerVersion}}' >/dev/null 2>&1; then
  echo "Docker daemon сейчас недоступен. Когда он запустится, соберите helper:"
  echo "  docker build -f '$INSTALL_DIR/Dockerfile.helper' -t '$HELPER_IMAGE' '$INSTALL_DIR'"
elif ! docker image inspect "$HELPER_IMAGE" >/dev/null 2>&1; then
  echo "Собираю helper-образ $HELPER_IMAGE..."
  docker build -f "$INSTALL_DIR/Dockerfile.helper" -t "$HELPER_IMAGE" "$INSTALL_DIR"
else
  echo "Helper-образ уже установлен: $HELPER_IMAGE"
fi

BIN_DIR_PATH="$(dirname -- "$BIN_PATH")"
if [[ "$MODE" == "user" && ":${PATH}:" != *":${BIN_DIR_PATH}:"* ]]; then
  echo "Добавьте ${BIN_DIR_PATH} в PATH, если команда dbu не находится."
fi
echo "Запуск: dbu (откроет интерактивное меню)"
