# attic-config

Дополнения (твики) для NAS **attic** на TrueNAS 25.10.7, управляемые одной командой `attic`. Каждый твик — отдельный скрипт в `tweaks/NAME/` со своими настройками, документацией и тестами.


## First installation

Клонировать в отдельный dataset на пуле, **без** SMB-шары. Домашний каталог не подходит - код конфигуратора твиков запускается от root при каждой загрузке, и setup требует, чтобы весь путь до папки принадлежал root.

```sh
cd /mnt/POOL/system
sudo git clone https://github.com/dd/attic-config.git
cd attic-config
sudo ./attic setup install
sudo ./attic avahi-recovery install
./attic status
```

`setup install` закрепляет за root права на папку и создаёт в TrueNAS задание Post Init `attic boot` (видно в **System → Advanced Settings → Init/Shutdown Scripts**). В систему ничего не копируется, `pip` и `venv` не нужны. Твики включаются только явно, через `NAME install`.

Чтобы команда `attic` работала из любой папки, в том числе с `sudo`, запустить установку с флагом `--shell`, например `sudo ./attic setup install --shell`. Он добавит алиас в `~/.zshrc` или `~/.bashrc` пользователя.


## How it works

Твики не меняют постоянные системные файлы, а пишут свои изменения в `/run`, который очищается при перезагрузке. При каждой загрузке задание Post Init вызывает `attic boot`, и тот заново применяет включённые твики. Если папка пропадёт, NAS просто загрузится без твиков.


## Commands

| Command | Effect |
| --- | --- |
| `setup install` | Настроить права и задание Post Init; повторять после обновления или переноса папки. `--shell` добавляет алиас `attic`, `--no-shell` убирает его |
| `setup status` | Показать задание Post Init |
| `setup uninstall` | Удалить включённые твики, задание Post Init и алиас; файлы и настройки остаются |
| `list` | Показать доступные твики |
| `status` | Показать, какие твики включены и работают |
| `update` | Скачать обновления из Git и применить их |
| `boot` | Применить все включённые твики (это и вызывает Post Init) |


### Tweak commands

`NAME` — имя твика из `attic list`.

| Command | Effect | In every tweak |
| --- | --- | --- |
| `NAME install` | Установить и включить твик | Да |
| `NAME uninstall` | Выключить и удалить твик | Да |
| `NAME config` | Редактировать настройки твика | Да |
| `NAME apply` | Применить изменённые настройки или код | Да |
| `NAME status` | Показать состояние твика | Да |
| `NAME --help` | Справка твика, в том числе его собственные команды | Да |
| `NAME run [--dry-run]` | Выполнить основной скрипт твика сейчас; с `--dry-run` только показать, что было бы сделано | Нет: `docker-cleanup`, `app-snapshot-cleanup`, `ugreen-leds` (без `--dry-run`) |

`list`, `status` и справка работают без `sudo`, остальное требует root на NAS.


## Tweaks

| Tweak | Purpose |
| --- | --- |
| [app-snapshot-cleanup](tweaks/app-snapshot-cleanup/README.md) | Еженедельная очистка старых снапшотов обновлений приложений; по умолчанию только отчёт |
| [avahi-recovery](tweaks/avahi-recovery/README.md) | Ограниченный автоматический перезапуск Avahi после падения |
| [docker-cleanup](tweaks/docker-cleanup/README.md) | Еженедельное удаление неиспользуемых Docker-образов старше 30 дней |
| [ugreen-leds](tweaks/ugreen-leds/README.md) | Индикаторы активности и состояния дисков UGREEN без модуля ядра |

Настройки по умолчанию лежат в `tweaks/NAME/config.json`, а изменённые через `NAME config` значения — в `local/config/NAME.json`. Список включённых твиков хранится в `local/enabled.json`. `local/` не входит в Git, поэтому обновление не затрагивает настройки.


## Update

```sh
sudo attic update
```

Без алиаса то же самое из папки проекта делает `sudo ./attic update`. Команда выполняет `git pull`, затем `setup install` и `boot` уже обновлённым кодом.


## Development

Только стандартная библиотека Python 3.10+.

```sh
python3 -B -m unittest discover -s tests -v
```

Тесты твиков лежат в `tweaks/*/tests` и запускаются этой же командой. Новый твик — это новая папка в `tweaks/`, диспетчер менять не нужно.

Подробнее в документах [установка](docs/deployment.md), [контракт твика](docs/modules.md), [результаты проверок](docs/validation.md), [идеи](docs/ideas.md).

Не хранить в репозитории пароли, токены, ключи, экспорты конфигурации TrueNAS и журналы с личными данными.
