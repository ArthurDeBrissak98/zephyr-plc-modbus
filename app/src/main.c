#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/reboot.h>
#include <zephyr/task_wdt/task_wdt.h>

#include "devices.h"
#include "modbus_server.h"

LOG_MODULE_REGISTER(main, LOG_LEVEL_INF);

/* How often the device simulation is stepped and the status line is logged. */
#define PROCESS_INTERVAL_MS 100
#define LOG_INTERVAL_MS     10000

/*
 * Watchdog budget for the control loop. The loop wakes every
 * PROCESS_INTERVAL_MS, so this leaves a wide margin for a slow host while
 * still catching a loop that has stopped making progress.
 */
#define MAIN_WDT_TIMEOUT_MS 2000

/*
 * Called when the control loop fails to feed its watchdog channel in time.
 *
 * A PLC that has stopped executing its control loop is not safe to keep
 * running silently, so the failure is logged and the system is reset; the
 * boot path re-initializes every device to IDLE.
 */
static void main_wdt_expired(int channel_id, void *user_data)
{
	ARG_UNUSED(user_data);

	LOG_ERR("Task watchdog channel %d expired: control loop stalled",
		channel_id);

	sys_reboot(SYS_REBOOT_COLD);
}

int main(void)
{
	int64_t next_log_time;
	int wdt_channel;

	LOG_INF("PLC boot");

	/*
	 * No hardware watchdog node exists on native_sim, so the task watchdog
	 * runs on its kernel timer alone. On a board with a real watchdog the
	 * device would be passed here instead of NULL to get a hardware
	 * fallback that survives a hung kernel timer.
	 */
	if (task_wdt_init(NULL) != 0) {
		LOG_ERR("Task watchdog init failed; running without it");
	}

	devices_init();

	if (modbus_server_init() != 0) {
		/*
		 * Without the Modbus server this process has no way to be
		 * commanded and no way to report state, which for a PLC is a
		 * failed boot rather than a degraded one. Refuse to continue
		 * instead of looping forever behind a dead port.
		 */
		LOG_ERR("Modbus server initialization failed");
		k_panic();
	}

	wdt_channel = task_wdt_add(MAIN_WDT_TIMEOUT_MS, main_wdt_expired, NULL);
	if (wdt_channel < 0) {
		LOG_ERR("Failed to register watchdog channel: %d", wdt_channel);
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
				struct app_device_status status;

				if (devices_status(i, &status) != 0) {
					continue;
				}

				LOG_INF("%s: state %d | target %d | current %d",
					status.name, status.state,
					(int)status.target, (int)status.current);
			}

			next_log_time = k_uptime_get() + LOG_INTERVAL_MS;
		}

		if (wdt_channel >= 0) {
			task_wdt_feed(wdt_channel);
		}

		k_msleep(PROCESS_INTERVAL_MS);
	}

	return 0;
}
