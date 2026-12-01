# DBU — Docker Backup Util

DBU — локальная утилита резервного копирования Docker-контейнеров общего назначения. Она вдохновлена UX-подходом [Remnawave Backup & Restore](https://github.com/distillium/remnawave-backup-restore), но не использует его код и не привязана к Remnawave. В интерактивном меню есть подсветка, управление стрелками и цифровые горячие клавиши; при выборе контейнеров работает множественная отметка.

## Что сохраняет

- выбранные контейнеры или все контейнеры Docker;
- `docker inspect` для восстановления сведений о конфигурации;
- writable layer контейнера отдельным snapshot-образом (`docker commit` + `docker save`), если не указан `--skip-images`;
- данные persistent mounts типа `volume` и `bind`, включая права, владельцев, ACL и xattrs;
- единый tar-архив с SHA-256 для каждого вложенного файла.

Бэкап останавливает все выбранные запущенные контейнеры на время снимка, а затем пытается запустить их обратно. Для согласованного бэкапа нескольких связанных сервисов выбирайте их одной командой. Резервная копия локальная; расписание настраивается cron/systemd, удалённое хранилище и шифрование пока не входят в эту версию.

## Ограничения и важные предупреждения

- Восстановление данных выполняется в **уже созданный целевой контейнер**. Его mounts должны совпадать по destination с теми, что были в бэкапе. DBU не пересоздаёт контейнер, сеть, порты, Compose-проект или secrets; `inspect.json` сохраняется для ручного восстановления конфигурации.
- Восстановление данных полностью заменяет содержимое выбранных mount-каталогов. Перед этим DBU создаёт временные rollback-снимки и пытается вернуть исходные данные при ошибке; на время операции нужно свободное место примерно под текущие данные целевых mounts. Операция требует подтверждения; `--yes` отключает его и используйте этот флаг только в автоматизации, где это намеренно.
- Snapshot-образ загружается локально командой `docker image load`, но не переключает целевой контейнер на него.
- `tmpfs` и иные непостоянные mounts пропускаются. Для баз данных планируйте согласованную остановку или используйте собственные логические дампы, если требуется восстановление на другой версии СУБД.
- `inspect.json` и snapshot-образы могут содержать переменные окружения, пароли, токены и другие секреты. Храните архивы с ограниченным доступом и шифруйте их перед отправкой за пределы доверенного хоста.
- Утилита предназначена для Linux-хоста с Python 3.11+, Docker CLI и доступом к Docker daemon. Для удалённого Docker daemon bind-mount paths должны существовать на стороне daemon.

## Установка на Linux-сервер

Требуются Python 3.11+, Docker CLI и `curl`. [Открыть скрипт установки](https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh).

Установка в профиль пользователя (для root укажите `--user` явно):

```bash
curl -fsSL https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh | bash -s -- --user
```

Системная установка в `/opt/dbu` с командой `/usr/local/bin/dbu`:

```bash
curl -fsSL https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh | sudo bash -s -- --system
```

После установки запуск `dbu` без аргументов открывает меню. В нём есть пункт обновления с GitHub; также доступны команды `dbu update` и `dbu remove`. Установщик скачивает файлы из GitHub и, если Docker daemon доступен, собирает helper image. Для системной установки используйте ту же команду с окончанием `| sudo bash -s -- --system`. Для системной установки обновление и удаление выполняйте через `sudo`:

```bash
dbu update
dbu remove
```

```bash
sudo dbu update
sudo dbu remove
```

Удаление не затрагивает архивы. Если Docker daemon был выключен при установке, запустите после его включения:

```bash
docker build -f ~/.local/share/dbu/Dockerfile.helper -t dbu-helper:1 ~/.local/share/dbu
```

Запуск installer от `root` без `--user` автоматически выбирает системную установку, чтобы команда `dbu` сразу была в `PATH`. Если ранее установили DBU в `/root/.local/bin`, временно исправьте текущую сессию так:

```bash
export PATH="$HOME/.local/bin:$PATH"
dbu
```

Ручной запуск из рабочей копии без установки: `python3 dbu.py menu`. Место хранения по умолчанию — `$XDG_STATE_HOME/dbu/backups` или `~/.local/state/dbu/backups`; переопределяется через `DBU_BACKUP_DIR`. `DBU_HELPER_IMAGE` позволяет задать другое имя helper-образа. DBU не устанавливает сам Docker.

## Использование

```bash
# меню
python3 dbu.py menu

# бэкап пары контейнеров
python3 dbu.py backup grafana postgres

# бэкап всех контейнеров; --yes подтверждает остановку запущенных контейнеров
python3 dbu.py backup --all --yes

# бэкап только mounts, без snapshot writable layer
python3 dbu.py backup --all --skip-images

# список архивов и проверка целостности / SHA-256
python3 dbu.py list
python3 dbu.py verify ./dbu-backups/dbu-backup-20260101T030000Z.tar

# восстановить и образ, и данные; перед перезаписью будет запрос подтверждения
python3 dbu.py restore ./dbu-backups/dbu-backup-20260101T030000Z.tar

# восстановить конкретный контейнер в уже созданный другой контейнер
python3 dbu.py restore backup.tar --container postgres --target postgres-new --scope data

# только загрузить snapshot-образ из архива
python3 dbu.py restore backup.tar --container postgres --scope image

# обновление / удаление установленной версии
dbu update
dbu remove

# удалить архивы старше 14 дней
python3 dbu.py prune --keep-days 14
```

В TUI используйте `↑/↓` и `Enter`; при выборе нескольких контейнеров — `Пробел`, `A` для выбора всех, `C` для снятия отметок, затем `Enter`. В неинтерактивной консоли меню переключается на выбор номерами, а для автоматизации используйте команды CLI.

Глобальный параметр `--backup-dir` указывается перед командой, например:

```bash
python3 dbu.py --backup-dir /mnt/backup/docker backup --all
```

## Плановый запуск

Пример cron на ежедневный запуск в 03:00 с хранением последних 14 дней:

```cron
0 3 * * * DBU_BACKUP_DIR=/srv/backups/docker /usr/bin/python3 /opt/dbu/dbu.py backup --all --yes >> /var/log/dbu-cron.log 2>&1
20 3 * * * DBU_BACKUP_DIR=/srv/backups/docker /usr/bin/python3 /opt/dbu/dbu.py prune --keep-days 14 --yes >> /var/log/dbu-cron.log 2>&1
```

`--yes` означает согласие остановить контейнеры при бэкапе и удалить просроченные архивы при retention. Перед добавлением в cron проверьте команды вручную и убедитесь, что допустима остановка сервисов в выбранное время.

## Проверки

Unit-тесты не требуют Docker daemon:

```bash
python3 -m unittest discover -s tests -v
```

Проверки реального backup/restore следует сначала проводить на тестовых контейнерах и disposable volumes: восстановление данных заменяет содержимое mount целиком.
