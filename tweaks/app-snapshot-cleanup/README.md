# app-snapshot-cleanup

Раз в неделю чистит ZFS-снапшоты, которые TrueNAS создаёт при обновлении приложений. У каждого приложения остаются три последние точки отката, остальные удаляются, если они старше 30 дней.

**По умолчанию твик только диагностирует** (`"delete": false`): пишет в журнал, что удалил бы, и ничего не удаляет. Удаление включается вручную после проверки отчёта, см. [Enabling deletion](#enabling-deletion).


## Usage

```sh
sudo ./attic app-snapshot-cleanup install
./attic app-snapshot-cleanup status
sudo ./attic app-snapshot-cleanup run --dry-run
sudo ./attic app-snapshot-cleanup config
sudo ./attic app-snapshot-cleanup uninstall
```

`install` создаёт `/run/systemd/system/attic-app-snapshot-cleanup.service` и `.timer` и запускает только таймер. При установке, `apply` и загрузке NAS очистка не выполняется. `run --dry-run` всегда только показывает план, даже при `"delete": true`.


## What TrueNAS creates

Проверено по коду middleware тега `TS-25.10.7` (`plugins/apps/upgrade.py`, `rollback.py`).

| Snapshot | When | Used by Rollback |
| --- | --- | --- |
| `POOL/ix-apps/app_mounts/APP@OLD_VERSION`, рекурсивно | Каждое обновление приложения с ix-volumes | Да |
| `DATASET@ix-app-upgrade-APP-OLD_VERSION` | Только если при обновлении отмечено «snapshot host paths» | Нет, только ручное восстановление |

Пул приложений определяется через `midclt call docker.config` (поле `dataset`), а не задаётся в настройках.

Твик учитывает только эти два вида и только для установленных приложений. Не трогаются:

- снапшот текущей версии приложения;
- ручные снапшоты, снапшоты периодических задач и репликации, системные (`boot-pool` и др.), с любым другим именем;
- снапшоты с hold;
- снапшоты удалённых приложений (их app_mounts остаются, если при удалении не выбрано удаление ix-volumes).

Снапшоты считаются отдельно по каждому приложению и dataset. Самые новые `keep` остаются всегда, остальные удаляются, если старше `max_age_days`.


## Rollback compatibility

`app.rollback` берёт список версий из `/mnt/.ix-apps/app_configs/APP/versions/`, а не из снапшотов. TrueNAS эти каталоги не чистит. Снапшот `app_mounts/APP@VERSION` используется, только если он есть: при откате к версии без снапшота TrueNAS **молча откатывает только конфигурацию**, без данных ix-volumes.

Значит, после удаления старого снапшота Rollback к этой версии в UI останется, но данные не вернутся. Для приложений с базой данных это может сломать запуск. В отчёте такие строки помечены `Rollback still offers this version, but would no longer restore its data`.

Последние `keep` версий откатываются как раньше. Снапшоты удаляются штатным API `pool.snapshot.delete` с `recursive: true`, так же как их удаляет сам TrueNAS при повторном обновлении на ту же версию.


## Safety

Перед запуском и перед **каждым** удалением твик проверяет через `midclt`:

- Docker в состоянии `RUNNING`;
- нет запущенных или ожидающих заданий `app.*`, `docker.*` и `update.*` (обновление, Rollback, установка, смена пула Apps, обновление TrueNAS);
- ни одно приложение не в `DEPLOYING` или `STOPPING`.

Если что-то идёт, очистка пропускается до следующего запуска. Если ответ middleware получить не удалось, ничего не удаляется и запуск завершается ошибкой. Два запуска одновременно не идут.


## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `schedule` | `Sun *-*-* 04:30:00` | Расписание systemd `OnCalendar` |
| `keep` | 3 | Сколько последних точек отката оставить, 1-100 |
| `max_age_days` | 30 | Удалять только снапшоты старше этого, 1-3650 |
| `delete` | `false` | `false` — только отчёт, `true` — удалять |


## Enabling deletion

1. Установить твик в режиме по умолчанию и дождаться запуска или выполнить `sudo ./attic app-snapshot-cleanup run --dry-run`.
2. Проверить отчёт: в `delete` попали только старые снапшоты обновлений, у каждого приложения осталось `keep` точек.
3. Убедиться, что откат к удаляемым версиям не нужен.
4. `sudo ./attic app-snapshot-cleanup config`, поставить `"delete": true`.

Удаление снапшота необратимо.


## Log

```sh
./attic app-snapshot-cleanup status
journalctl -t attic-app-snapshot-cleanup --no-pager
```

В журнале по строке на каждый найденный снапшот (`keep` или `delete` с причиной) и итог с объёмом. Объём — сумма `used` снапшотов, реально освобождается не меньше этого.
