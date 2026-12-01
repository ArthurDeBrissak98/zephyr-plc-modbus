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

Zephyr, west, SDK и venv живут в **WSL (Ubuntu)**. Из Windows команды
проксируются в WSL автоматически.

- WSL с установленным Zephyr (workspace `~/zephyr`, venv `~/zephyrproject/.venv`)
- Python 3.12+ (`pymodbus` для теста)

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

```bash
pip install pymodbus
python3 scripts/smoke_test.py
```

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
