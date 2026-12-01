# DBU — Docker Backup Util

DBU — локальная утилита резервного копирования Docker-контейнеров общего назначения. Она вдохновлена UX-подходом [Remnawave Backup & Restore](https://github.com/distillium/remnawave-backup-restore), но не использует его код и не привязана к Remnawave. В интерактивном меню есть подсветка, управление стрелками и цифровые горячие клавиши; при выборе контейнеров работает множественная отметка.

## Что сохраняет

- выбранные контейнеры или все контейнеры Docker; контейнеры для расписания задаются отдельно;
- `docker inspect` для восстановления сведений о конфигурации;
- writable layer контейнера отдельным snapshot-образом (`docker commit` + `docker save`), если не указан `--skip-images`;
- данные persistent mounts типа `volume` и `bind`, включая права, владельцев, ACL и xattrs;
- при настроенном DB preset — gzip logical dump PostgreSQL (`pg_dumpall`) или MySQL/MariaDB (`mysqldump`);
- единый tar-архив с SHA-256 для каждого вложенного файла, с именами контейнеров в имени архива;
- опциональное age-шифрование и отправка архивов в S3-compatible хранилища.

Бэкап останавливает выбранные запущенные контейнеры на время снимка, а затем пытается запустить их обратно. Настройки каталога, retention, age, S3 и расписания находятся в интерактивном меню. DBU изменяет только свой блок в crontab, сохраняя остальные задания.

## Ограничения и важные предупреждения

- Восстановление данных выполняется в **уже созданный целевой контейнер**. Его mounts должны совпадать по destination с теми, что были в бэкапе. DBU не пересоздаёт контейнер, сеть, порты, Compose-проект или secrets; `inspect.json` сохраняется для ручного восстановления конфигурации.
- Восстановление данных полностью заменяет содержимое выбранных mount-каталогов. Перед этим DBU создаёт временные rollback-снимки и пытается вернуть исходные данные при ошибке; на время операции нужно свободное место примерно под текущие данные целевых mounts. Операция требует подтверждения; `--yes` отключает его и используйте этот флаг только в автоматизации, где это намеренно.
- Logical DB dump можно восстановить отдельно в запущенный целевой контейнер; операция может заменить его базы данных. SQL dump дополняет копию файловых mounts и не является транзакционным snapshot всего Compose-стека.
- Перед остановкой контейнеров DBU проверяет bind-source paths. Если исходный путь отсутствует на Docker-хосте, бэкап отменяется до остановки сервисов; восстановите путь или исправьте Compose bind mount.
- Snapshot-образ загружается локально командой `docker image load`, но не переключает целевой контейнер на него.
- `tmpfs` и иные непостоянные mounts пропускаются. Для баз данных планируйте согласованную остановку или используйте собственные логические дампы, если требуется восстановление на другой версии СУБД.
- Bind mounts, ведущие в `/proc`, `/sys`, `/dev` или `/run`, пропускаются; tar также не переходит во вложенные файловые системы на других устройствах.
- `inspect.json` и snapshot-образы могут содержать переменные окружения, пароли, токены и другие секреты. Храните архивы с ограниченным доступом и шифруйте их перед отправкой за пределы доверенного хоста.
- При включённом age-флаге финальные архивы шифруются публичным recipient. Во время упаковки создаётся временный plaintext tar с правами `0600`; DBU удаляет его после шифрования. На время операции требуется место под plaintext и зашифрованный архив; удаление временного файла не гарантирует secure erase на SSD или при внезапном отключении питания.
- Если включён S3 upload, ошибка удалённой загрузки не удаляет локальный архив, но DBU возвращает ошибку для явной диагностики.
- Утилита предназначена для Linux-хоста с Python 3.11+, Docker CLI и доступом к Docker daemon. Для удалённого Docker daemon bind-mount paths должны существовать на стороне daemon.

## Установка на Linux-сервер

Требуются Python 3.11+, Docker CLI и `curl`; `crontab`, AWS CLI v2 и `age` нужны только для соответствующих функций. [Открыть скрипт установки](https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh).

Установка в профиль пользователя (для root укажите `--user` явно):

```bash
curl -fsSL https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh | bash -s -- --user
```

Системная установка в `/opt/dbu` с командой `/usr/local/bin/dbu`:

```bash
curl -fsSL https://raw.githubusercontent.com/kartavvyyy/DBU/main/install.sh | sudo bash -s -- --system
```

После установки запуск `dbu` без аргументов открывает меню. В нём можно сделать/восстановить/проверить копию, выбрать каталог хранения, настроить расписание и список контейнеров для него, retention, age, S3 upload или обновиться с GitHub. Также доступны `dbu update` и `dbu remove`. Установщик скачивает файлы из GitHub и, если Docker daemon доступен, собирает helper image. Для системной установки используйте ту же команду с окончанием `| sudo bash -s -- --system`. Для системной установки обновление и удаление выполняйте через `sudo`:

```bash
dbu update
dbu remove
```

```bash
sudo dbu update
sudo dbu remove
```

Удаление не затрагивает архивы. Если Docker daemon был выключен при установке, соберите helper после его запуска (путь зависит от типа установки):

```bash
# user install
docker build -f ~/.local/share/dbu/Dockerfile.helper -t dbu-helper:1 ~/.local/share/dbu
# system install
sudo docker build -f /opt/dbu/Dockerfile.helper -t dbu-helper:1 /opt/dbu
```

Запуск installer от `root` без `--user` автоматически выбирает системную установку, чтобы команда `dbu` сразу была в `PATH`. Если ранее установили DBU в `/root/.local/bin`, временно исправьте текущую сессию так:

```bash
export PATH="$HOME/.local/bin:$PATH"
dbu
```

Ручной запуск из рабочей копии без установки: `python3 dbu.py menu`. TUI-настройки хранятся в `$XDG_CONFIG_HOME/dbu/settings.json` (обычно `~/.config/dbu/settings.json`); каталог копий по умолчанию — `$XDG_STATE_HOME/dbu/backups` (обычно `~/.local/state/dbu/backups`). `DBU_BACKUP_DIR` задаёт начальный каталог до первого сохранения настроек, а CLI-параметр `--backup-dir` переопределяет каталог для одной операции. `DBU_AGE_IDENTITY` может указать приватный identity только для расшифрования; `DBU_HELPER_IMAGE` меняет helper image. DBU не устанавливает Docker, cron, age или AWS CLI.

## Шифрование архивов через age

Шифрование отключено по умолчанию. Установите CLI `age`, затем откройте **Каталог копий и расписание → Шифрование age** и укажите публичный recipient. Создайте identity на доверенном компьютере и храните приватный ключ отдельно от сервера:

```bash
age-keygen -o age-identity.txt
```

Команда выведет публичный recipient вида `age1…`; его можно внести в DBU. Приватный identity DBU не записывает ни в конфиг, ни в логи. Только новые архивы после включения будут иметь расширение `.tar.age`; существующие plaintext-архивы не перешифровываются. Если identity хранится офлайн, подключите защищённый носитель только на время восстановления.

Для восстановления зашифрованного архива TUI запросит путь к приватному identity. В CLI путь можно передать явно или через `DBU_AGE_IDENTITY`:

```bash
dbu verify backup.tar.age --identity /secure/path/age-identity.txt
dbu restore backup.tar.age --identity /secure/path/age-identity.txt
```

Не удаляйте старые plaintext-копии, пока не проверите, что новый зашифрованный архив открывается нужным identity.

## Внешнее S3-хранилище

В **Каталог копий и расписание → S3 upload** задаются bucket, prefix, необязательный endpoint (для S3-compatible сервисов), AWS CLI profile и region. После включения DBU загружает каждый новый архив после создания локальной копии. Пункт главного меню **Отправить архив в S3** позволяет выбрать существующую копию или повторить неудачную загрузку. При ошибке upload локальный архив остаётся на месте, а DBU сообщает о сбое.

Установите AWS CLI v2 и настройте его credentials через профиль, переменные окружения или IAM role. DBU хранит только имя profile и параметры назначения — access/secret keys в настройки не попадают. Для endpoint используйте HTTPS вне доверенной сети; не отправляйте plaintext-архивы в недоверенный bucket, включите age. Удалённую retention настраивайте lifecycle policy самого bucket; DBU её не меняет.

## Logical dumps PostgreSQL и MySQL/MariaDB

В **Каталог копий и расписание → DB logical dumps** выберите контейнер, движок и имя пользователя. Для PostgreSQL DBU запускает `pg_dumpall`; для MySQL/MariaDB — `mysqldump --all-databases --single-transaction`. Пароль DBU не спрашивает и не сохраняет: команды используют стандартные переменные окружения внутри контейнера. Контейнер БД должен быть запущен на момент дампа; логический SQL dump создаётся до остановки контейнеров для volume snapshot.

Дамп хранится в архиве как gzip-сжатый SQL-файл и проверяется при `verify`. При восстановлении выберите в TUI пункт logical dump: целевой контейнер должен быть запущен, импорт может заменить содержимое баз. Сделайте отдельную копию перед импортом; у logical restore нет отдельного rollback.

## Logical backups PostgreSQL и MySQL/MariaDB

В **Каталог копий и расписание → DB logical dumps** выберите контейнер, движок и DB-пользователя. Для PostgreSQL DBU запускает `pg_dumpall`; для MySQL/MariaDB — `mysqldump --all-databases --single-transaction`. Пароль DBU не спрашивает и не сохраняет: команды используют стандартные переменные окружения внутри контейнера. Контейнер БД должен быть запущен на момент дампа; логический SQL dump создаётся до остановки контейнеров для volume snapshot.

Дамп хранится в архиве как gzip-сжатый SQL-файл и проходит проверку вместе с остальными файлами. При восстановлении выберите в TUI пункт logical dump: целевой контейнер должен быть запущен, а импорт заменяет содержимое баз данных. Сделайте отдельную копию перед импортом; logical dump — самостоятельная операция и не имеет rollback по DB-содержимому.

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
python3 dbu.py verify ~/.local/state/dbu/backups/dbu-backup-20260101T030000123456Z-grafana-postgres.tar
python3 dbu.py verify backup.tar.age --identity /secure/path/age-identity.txt

# восстановить и образ, и данные; перед перезаписью будет запрос подтверждения
python3 dbu.py restore ~/.local/state/dbu/backups/dbu-backup-20260101T030000123456Z-grafana-postgres.tar

# восстановить конкретный контейнер в уже созданный другой контейнер
python3 dbu.py restore backup.tar --container postgres --target postgres-new --scope data

# только загрузить snapshot-образ из архива
python3 dbu.py restore backup.tar --container postgres --scope image

# восстановить logical dump в уже запущенный контейнер
python3 dbu.py restore backup.tar --container postgres --target postgres-new --scope database

# восстановить logical dump PostgreSQL/MySQL в уже запущенный контейнер
python3 dbu.py restore backup.tar --container postgres --target postgres-new --scope database

# обновление / удаление установленной версии
dbu update
dbu remove

# удалить архивы старше 14 дней
python3 dbu.py prune --keep-days 14
```

В TUI используйте `↑/↓` и `Enter`; при выборе нескольких контейнеров — `Пробел`, `A` для выбора всех, `C` для снятия отметок. В главном меню доступны создание и восстановление копий, список, проверка, диагностика, настройки хранения/расписания, отправка в S3 и обновление DBU. Проверка архива показывает копии из настроенного каталога и пункт «Назад»; для другого пути используйте CLI-команду `verify`. В настройках можно выбрать каталог, retention, age/S3, контейнеры для расписания и DB presets PostgreSQL/MySQL. Очистка доступна из настроек, расписания и CLI-командой `prune`. `Ctrl+C` завершает работу с сообщением об отмене; во время backup/restore DBU пытается остановить helper и восстановить состояние контейнеров. В неинтерактивной консоли меню переключается на выбор номерами.

Глобальный параметр `--backup-dir` указывается перед командой, например:

```bash
python3 dbu.py --backup-dir /mnt/backup/docker backup --all
```

## Плановый запуск

Настройте расписание через TUI — DBU добавит или обновит только собственный блок в `crontab`, сохранив остальные задания. Перед настройкой должны быть установлены и запущены `cron`/`cronie` и команда `crontab`. DBU запускает бэкап от имени пользователя, чей crontab редактируется; он копирует все контейнеры либо выбранный в TUI список. Для контейнеров с DB preset сначала создаётся логический дамп, затем выполняется volume/image snapshot. Запущенные выбранные контейнеры будут остановлены на время файлового снимка и затем перезапущены. Следите за `dbu-cron.log` внутри каталога копий.

Эквивалентный пример ручной настройки: ежедневный запуск в 03:00 с хранением последних 14 дней:

```cron
0 3 * * * /usr/bin/python3 /opt/dbu/dbu.py --backup-dir /srv/backups/docker backup --all --yes >> /srv/backups/docker/dbu-cron.log 2>&1
10 3 * * * /usr/bin/python3 /opt/dbu/dbu.py --backup-dir /srv/backups/docker prune --keep-days 14 --yes >> /srv/backups/docker/dbu-cron.log 2>&1
```

`--yes` означает согласие остановить контейнеры при бэкапе и удалить просроченные архивы при retention. Перед добавлением в cron проверьте команды вручную и убедитесь, что допустима остановка сервисов в выбранное время.

## Проверки

Unit-тесты не требуют Docker daemon:

```bash
python3 -m unittest discover -s tests -v
```

Проверки реального backup/restore следует сначала проводить на тестовых контейнерах и disposable volumes: восстановление данных заменяет содержимое mount целиком.
