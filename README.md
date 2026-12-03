# zephyr-plc-modbus

Виртуальный ПЛК на Zephyr RTOS, отдающий состояние по Modbus TCP.
Собирается и запускается на плате `native_sim` (обычный Linux-процесс), поэтому
реальное железо не требуется.

## Архитектура

### Компоненты
- **Прошивка (Zephyr, `native_sim`)** — таблица устройств (`Pump-1`, `Valve-1`),
  для каждого конечный автомат (`IDLE`, `RUN`, `FAULT`), команды
  `START/STOP/RESET`, защита от превышения оборотов.
- **Слой Modbus** — карта holding-регистров отдаёт состояние всех устройств и
  принимает команды (Modbus TCP, режим RAW ADU).
- **Веб-дашборд (Flask)** — тёмный HMI: карточки устройств строятся динамически
  из [`host/config.json`](host/config.json), график по всем устройствам,
  кнопки `START/STOP/RESET`.
- **Тесты** — `scripts/smoke_test.py` (проверка Modbus), `scripts/build.py` (сборка).

### Поток данных
Браузер → Flask (`host/dashboard.py`) → `pymodbus` → Modbus-сервер в Zephyr →
устройства → регистры → обратно в дашборд.

Прошивка **не запускает устройства сама**: после старта все они в `IDLE`, и
двигаться начинают только по команде из Modbus.

## Карта регистров

Регистры каждого устройства отсчитываются от его `reg_base` (см.
[`host/config.json`](host/config.json)):

| Смещение | Назначение | Доступ |
|----------|-----------|--------|
| base + 0 | Уставка (RPM для насоса, % для задвижки) | чтение / запись |
| base + 1 | Текущее значение | чтение |
| base + 2 | Состояние (0 = IDLE, 1 = RUN, 2 = FAULT) | чтение |
| base + 5 | Команда: 1 = START, 2 = STOP, 3 = RESET | запись |

Пример для конфигурации по умолчанию:

| Устройство | reg_base | Уставка | Текущее | Состояние | Команда |
|-----------|----------|---------|---------|-----------|---------|
| Pump-1 | 0 | 0 | 1 | 2 | 5 |
| Valve-1 | 10 | 10 | 11 | 12 | 15 |

Адреса, не принадлежащие ни одному устройству, отклоняются с исключением
Modbus (illegal data address).

## Требования

Zephyr, west и venv живут в **WSL (Ubuntu)**. Из Windows команды проксируются
в WSL автоматически. Плата — `native_sim/native/64`; Zephyr SDK для неё не нужен,
сборка идёт системным компилятором (нужны `cmake`, `ninja-build`,
`device-tree-compiler`).

- WSL с Zephyr (workspace `~/zephyr`, venv `~/zephyrproject/.venv`)
- Python 3.12+ и зависимости хоста:

```powershell
py -m pip install -r requirements.txt
```

Версия Zephyr зафиксирована в [`west.yml`](west.yml) (v4.5.0), поэтому локальная
сборка и CI используют одно и то же дерево.

## Сборка и запуск

Из Windows (PowerShell), в корне репозитория:

```powershell
py scripts\build.py build     # собрать
py scripts\build.py run       # собрать и запустить симулятор
py scripts\build.py clean     # удалить каталог сборки
```

Из WSL:

```bash
python3 scripts/build.py build
```

### Проверка Modbus

В отдельном терминале, пока симулятор запущен:

```powershell
py -m pip install pymodbus
py scripts\smoke_test.py
```

Быстрая проверка одной строкой (pymodbus 3.16+ требует именованных аргументов):

```powershell
py -c "from pymodbus.client import ModbusTcpClient; c = ModbusTcpClient('127.0.0.1', port=1502); c.connect(); print(c.read_holding_registers(address=0, count=3, device_id=1).registers); c.close()"
```

> В pymodbus 3.16 `count` и `device_id` стали keyword-only. Старый вызов
> `read_holding_registers(0, 3)` падает с `TypeError` — это ограничение
> библиотеки, а не сервера.

## Веб-дашборд (HMI)

Пока симулятор запущен, во **втором** терминале:

```powershell
py host\dashboard.py
```

Откройте <http://127.0.0.1:8000>.

Что показывает и умеет:

- **карточки устройств** — генерируются в браузере из списка в
  [`host/config.json`](host/config.json), ничего не зашито в HTML;
- в каждой карточке: состояние (`IDLE` / `RUN` / `FAULT` / `OFFLINE`), уставка,
  текущее значение и свои кнопки **START / STOP / RESET**;
- **общий график** — по две линии на устройство (уставка пунктиром, текущее
  значение сплошной), последние 100 замеров;
- сетка (CSS Grid) сама раскладывает карточки по ширине окна.

Дашборд опрашивает Modbus раз в 0.5 с в фоновом потоке, хранит историю по
каждому устройству отдельно; браузер обновляется раз в секунду.

### API

| Метод | Путь | Описание |
|-------|------|----------|
| GET  | `/api/data` | состояние всех устройств + история по каждому |
| GET  | `/api/devices` | список устройств из конфига |
| POST | `/api/command` | `{"device_id": 0, "command": 1\|2\|3}` |
| GET  | `/api/health` | 200 если связь с Modbus есть, иначе 503 |

Пример — запустить Pump-1:

```powershell
curl.exe -X POST http://127.0.0.1:8000/api/command -H "Content-Type: application/json" -d '{\"device_id\":0,\"command\":1}'
```

`/api/data` возвращает:

```json
{
  "connected": true,
  "polls": 42,
  "config":  [{"id": 0, "name": "Pump-1", "type": "pump", "reg_base": 0, "unit": "rpm"}],
  "devices": [{"id": 0, "name": "Pump-1", "target": 1000, "current": 380,
               "state": 1, "state_name": "RUN", "error": null}],
  "history": {"0": [{"timestamp": 1796314043.27, "target": 1000,
                     "current": 380, "state": 1}]}
}
```

### Настройки

Задаются и флагами (`py host\dashboard.py --help`), и переменными окружения:

| Переменная | По умолчанию | Значение |
|-----------|--------------|----------|
| `MODBUS_HOST` | `127.0.0.1` | адрес Modbus-сервера |
| `MODBUS_PORT` | `1502` | порт Modbus-сервера |
| `CONFIG_PATH` | `host/config.json` | список устройств |
| `DASHBOARD_HOST` | `127.0.0.1` | адрес веб-сервера |
| `DASHBOARD_PORT` | `8000` | порт веб-сервера |
| `POLL_INTERVAL` | `0.5` | период опроса Modbus, с |
| `UI_REFRESH` | `1.0` | период обновления браузера, с |
| `HISTORY_SIZE` | `100` | точек истории на устройство |

Если Modbus-сервер недоступен, дашборд не падает: показывает `offline`,
сохраняет последнюю историю и переподключается автоматически, когда сервер
вернётся. Недоступность одного устройства не скрывает остальные — ошибка
показывается в его карточке.

## Как добавить новое устройство

Нужно согласованно изменить три места: прошивку, конфиг дашборда и (при
желании) тест.

### 1. Добавить устройство в прошивку

Откройте [`app/src/devices.c`](app/src/devices.c) и добавьте строку в
`device_table`. `reg_base` должен быть свободен: каждое устройство занимает
`base+0 … base+2` и `base+5`, поэтому удобно брать базы с шагом 10.

```c
{
    .id = 2,
    .name = "Pump-2",
    .type = APP_DEVICE_TYPE_PUMP,
    .reg_base = 20,
    .ramp_up = 10.0f,
    .ramp_down = 10.0f,
    .coast_down = 20.0f,
    .overspeed_limit = 1200.0f,
},
```

Доступные типы — `APP_DEVICE_TYPE_PUMP` и `APP_DEVICE_TYPE_VALVE` (см.
[`app/include/devices.h`](app/include/devices.h)). Порог
`overspeed_limit = 0.0f` отключает защиту (так сделано для задвижки).

Пересоберите прошивку и перезапустите симулятор:

```powershell
py scripts\build.py clean
py scripts\build.py run
```

### 2. Добавить устройство в конфиг дашборда

В [`host/config.json`](host/config.json) добавьте запись с **тем же** `id`,
`name` и `reg_base`:

```json
{"id": 2, "name": "Pump-2", "type": "pump", "reg_base": 20}
```

Перезапустите дашборд — карточка и линии на графике появятся сами, править
HTML или Python не нужно.

> Дашборд проверяет конфиг при старте и падает с понятной ошибкой при
> дублирующихся `id` / `reg_base`, отсутствующих полях или битом JSON. Это
> защита от «тихого» наложения регистров двух устройств.

### 3. (Опционально) Расширить smoke-тест

В [`scripts/smoke_test.py`](scripts/smoke_test.py) добавьте устройство в
`DEVICES`, чтобы оно попадало в автотест:

```python
{"id": 2, "name": "Pump-2", "reg_base": 20, "start_target": 1000},
```

### Единицы измерения

Подпись единиц берётся из типа устройства (`pump` → `rpm`, `valve` → `%`) в
`UNIT_BY_TYPE` в [`host/dashboard.py`](host/dashboard.py). Для нового типа
добавьте там строку.

### Куда это развивать дальше

`config.json` — точка расширения для ЩСУ: добавив `Pump-2`, `Valve-2`,
`Heater`, вы получите их карточки без правок кода. Когда понадобится не
карточки, а мнемосхема, тот же конфиг можно использовать для генерации SVG:
элементы привязываются к `id`, а цвет берут из поля `state` в `/api/data`.

## Порт

Сервер слушает порт **1502** (настраивается через `CONFIG_APP_MODBUS_TCP_PORT`).

Стандартный порт Modbus TCP — 502, но на Linux привязка к портам < 1024 требует
root (`net.ipv4.ip_unprivileged_port_start = 1024`). Чтобы использовать 502,
запустите симулятор через `sudo`, выдайте бинарнику `cap_net_bind_service` или
понизьте этот sysctl.

## Ограничения
- Реального железа нет; все «датчики» эмулируются внутри симулятора.
- Сетевой стек хоста используется напрямую (драйвер offloaded sockets), поэтому
  L2-уровень Zephyr не задействован.
