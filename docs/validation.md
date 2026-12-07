# Validation record

## Passed offline

Проверено 2026-11-02 на macOS.

- Offline-тесты (`python3 -B -m unittest discover -s tests`) на Python 3.10, 3.11 и 3.14.
- CLI `--help`, `list`, `status` и отказ менять систему на macOS.

systemd и middleware TrueNAS в тестах заменены mock-объектами.


## Passed on TrueNAS

Проверено 2026-11-16 на attic, TrueNAS 25.10.7, папка `/mnt/nvme1tb-system/system/attic-config`.

- `git clone`, `setup install` с реальным `midclt` (создано задание Post Init 1), проверка версии и прав.
- `list` и `status` без `sudo`.
- `avahi-recovery install`, после него status показывает `installed; Avahi=active; result=success; restarts=0`. Значит, drop-in применился и systemd видит `Restart=on-failure`.
- После перезагрузки status снова показывает `installed`, то есть задание Post Init `attic boot` восстанавливает твик.
- `ugreen-leds install` на DXP6800 Pro определил модель по DMI, нашёл шину `/dev/i2c-0`, probe контроллера прошёл. Слоты 1=sdb, 2=sdd, 3=sdc, 6=sda совпали с корзинами, проверено через `dd` по каждому диску пула и простаивающему диску в слоте 6. Индикаторы питания, сети и активности дисков работают.


## Pending on TrueNAS

Setup

- Проверить повторный `setup install`, `setup status` и `setup uninstall`.

Avahi

- По vendor unit и журналу реального сбоя подтвердить, что служба действительно падает и `Restart=on-failure` подходит.
- В тестовой VM или окне обслуживания проверить падение и перезапуск, исчерпание лимита и намеренный stop.
- Проверить, не сбрасывает ли `daemon-reload` счётчик лимита при `apply` и `boot`.
- Проверить, не конфликтует ли политика с управлением службой из middleware TrueNAS.

UGREEN LEDs

- Убедиться, что мигание не грузит CPU и не мешает другим устройствам на SMBus (датчики, SPD).
- Проверить восстановление после перезагрузки и красный цвет при `zpool offline`.

Docker cleanup

- `install`, затем `systemctl list-timers 'attic-*'`: таймер активен, следующий запуск по расписанию, очистка сразу не выполнилась.
- После перезагрузки таймер восстановлен, в журнале нет запуска при загрузке.
- `run --dry-run` и `run`: удалены только образы без контейнеров, образы остановленных приложений на месте, в журнале `reclaimed`.
- Запуск во время обновления приложения пропускается с `Skipped`.

App snapshot cleanup

- `run --dry-run` на attic: найдены снапшоты `ix-apps/app_mounts/APP@VERSION`, план совпадает с ожиданием, ручные и периодические снапшоты не попали в отчёт.
- `midclt call pool.snapshot.query` с фильтром `OR` и `extra.holds` работает и возвращает `properties.creation.rawvalue`.
- На тестовом приложении: обновить, затем сделать Rollback к версии без снапшота и убедиться, что откат проходит только для конфигурации.
- Только после этого решать, включать ли `delete`.
