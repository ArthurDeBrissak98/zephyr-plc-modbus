# zephyr-plc-modbus

Виртуальный ПЛК на Zephyr RTOS, отдающий состояние по Modbus TCP.
Собирается и запускается на плате `native_sim` (обычный Linux-процесс), поэтому
реальное железо не требуется.

## Архитектура

### Компоненты
- **Прошивка (Zephyr, `native_sim`)** — модель насоса/вентилятора, конечный автомат
  (`IDLE`, `RUN`, `FAULT`), команды `START/STOP/RESET`, защита уставки под нагрузкой.
- **Слой Modbus** — карта holding-регистров отдаёт состояние и принимает команды
  (Modbus TCP, режим RAW ADU).
- **Веб-дашборд (Flask)** — тёмный HMI: график уставки и оборотов, кнопки
  `START/STOP/RESET`, индикатор состояния (`host/`).
- **Тесты** — `scripts/smoke_test.py` (проверка Modbus), `scripts/build.py` (сборка).

### Поток данных
Браузер → Flask (`host/dashboard.py`) → `pymodbus` → Modbus-сервер в Zephyr →
FSM / модель насоса → регистры → обратно в дашборд.

## Карта регистров

| Адрес | Назначение | Доступ |
|-------|-----------|--------|
| 0 | Уставка, RPM | чтение / запись |
| 1 | Текущие обороты, RPM | чтение |
| 2 | Состояние FSM (0 = IDLE, 1 = RUN, 2 = FAULT) | чтение |
| 5 | Команда: 1 = START, 2 = STOP, 3 = RESET | запись |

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

- карточки **State** (`IDLE` / `RUN` / `FAULT`), **Target RPM**, **Current RPM**;
- график уставки и текущих оборотов (Chart.js, последние 100 замеров);
- кнопки **START / STOP / RESET**, которые пишут команду в регистр 5.

Дашборд опрашивает Modbus раз в 0.5 с в фоновом потоке и хранит историю;
браузер обновляется раз в секунду.

### API

| Метод | Путь | Описание |
|-------|------|----------|
| GET  | `/api/data` | текущие значения + история |
| POST | `/api/command` | `{"command": 1\|2\|3}` → регистр 5 |
| GET  | `/api/health` | 200 если связь с Modbus есть, иначе 503 |

Пример:

```powershell
curl.exe -X POST http://127.0.0.1:8000/api/command -H "Content-Type: application/json" -d '{\"command\":1}'
```

### Настройки

Задаются переменными окружения:

| Переменная | По умолчанию | Значение |
|-----------|--------------|----------|
| `MODBUS_HOST` | `127.0.0.1` | адрес Modbus-сервера |
| `MODBUS_PORT` | `1502` | порт Modbus-сервера |
| `DASHBOARD_HOST` | `127.0.0.1` | адрес веб-сервера |
| `DASHBOARD_PORT` | `8000` | порт веб-сервера |
| `POLL_INTERVAL` | `0.5` | период опроса Modbus, с |
| `UI_REFRESH` | `1.0` | период обновления браузера, с |
| `HISTORY_SIZE` | `100` | точек истории |

Если Modbus-сервер недоступен, дашборд не падает: показывает `offline`,
сохраняет последнюю историю и переподключается автоматически, когда сервер
вернётся.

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
