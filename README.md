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
- **Хост** — Python-клиент `pymodbus` (`scripts/smoke_test.py`).

### Поток данных
Клиент → `pymodbus` → Modbus-сервер в Zephyr → FSM / модель насоса → регистры → обратно клиенту.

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
- Python 3.12+ (`pymodbus` для теста)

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
