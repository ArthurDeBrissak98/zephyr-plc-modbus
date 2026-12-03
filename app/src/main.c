#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include "devices.h"
#include "modbus_server.h"

LOG_MODULE_REGISTER(main, LOG_LEVEL_INF);

/* How often the device simulation is stepped and the status line is logged. */
#define PROCESS_INTERVAL_MS 100
#define LOG_INTERVAL_MS     10000

int main(void)
{
	int64_t next_log_time;

	LOG_INF("PLC boot");

	devices_init();

	if (modbus_server_init() != 0) {
		LOG_ERR("Modbus server initialization failed");
	}

	/*
	 * No automatic commands: the PLC stays in IDLE and only moves when a
	 * Modbus client writes to a command register. This keeps the simulator
	 * a clean target for the dashboard and for smoke tests.
	 */
	next_log_time = k_uptime_get() + LOG_INTERVAL_MS;

	while (1) {
		devices_process();

		if (k_uptime_get() >= next_log_time) {
			for (size_t i = 0; i < devices_count(); i++) {
				const struct app_device *dev = devices_get(i);

				LOG_INF("%s: state %d | target %d | current %d",
					dev->name, dev->state,
					(int)dev->target, (int)dev->current);
			}

			next_log_time = k_uptime_get() + LOG_INTERVAL_MS;
		}

		k_msleep(PROCESS_INTERVAL_MS);
	}

	return 0;
}
