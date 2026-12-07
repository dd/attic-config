# docker-cleanup

Раз в неделю удаляет Docker-образы, которыми не пользуется ни один контейнер и которые старше 30 дней. Контейнеры, volumes, networks и build cache не трогаются.


## Usage

```sh
sudo ./attic docker-cleanup install
./attic docker-cleanup status
sudo ./attic docker-cleanup run --dry-run
sudo ./attic docker-cleanup run
sudo ./attic docker-cleanup config
sudo ./attic docker-cleanup uninstall
```

`install` создаёт `/run/systemd/system/attic-docker-cleanup.service` и `.timer` и запускает только таймер. Сама очистка при установке, `apply` и загрузке NAS не выполняется, первый запуск будет по расписанию. Файлы в `/run` исчезают при перезагрузке и восстанавливаются через `attic boot`.

`run --dry-run` показывает образы, которые были бы удалены, и их размер. `run` удаляет их сразу, не дожидаясь таймера.


## How it works

Очистка — это одна штатная команда:

```sh
docker image prune --all --force --filter until=720h
```

- `--all` удаляет образы без контейнеров, а не только безымянные (`<none>`). Образ, у которого есть остановленный контейнер, тоже считается используемым и остаётся.
- `until` сравнивает с датой **создания** образа (когда его собрал автор), а не с датой скачивания. Docker не хранит, когда образ использовался последний раз.
- Остановленное приложение TrueNAS сохраняет свои контейнеры, поэтому его образы не удаляются. Образы удалённых приложений и старые версии после обновления удаляются.

Dry run считает то же самое отдельно через `docker image ls` и `docker image inspect`. Размер в нём — верхняя граница, потому что образы делят общие слои.


## Safety

Перед очисткой твик спрашивает middleware TrueNAS через `midclt`:

- Docker в состоянии `RUNNING`;
- нет запущенных или ожидающих заданий `app.*`, `docker.*` и `update.*` (установка, обновление, Rollback приложения, смена пула Apps, обновление TrueNAS);
- ни одно приложение не в `DEPLOYING` или `STOPPING`.

Если что-то идёт, запуск пропускается до следующего раза (exit 0, в журнале `Skipped`). Если состояние узнать не удалось, очистка тоже не выполняется, но запуск завершается ошибкой, чтобы это было видно в status. Два запуска одновременно не идут.


## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `schedule` | `Sun *-*-* 04:00:00` | Расписание в формате systemd `OnCalendar`, например `weekly` или `Sat 03:00` |
| `max_age_days` | 30 | Минимальный возраст образа, 1-3650 |

Расписание проверяется через `systemd-analyze calendar` при `install` и `config`. Таймер не `Persistent`, поэтому пропущенный из-за выключения запуск не догоняется при загрузке. `RandomizedDelaySec=10min` немного сдвигает старт.


## Log

```sh
./attic docker-cleanup status
journalctl -t attic-docker-cleanup --no-pager
```

В журнале список удалённых тегов и строка `reclaimed ...` с освобождённым местом из вывода Docker.
