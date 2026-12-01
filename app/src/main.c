#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include "plc.h"
#include "modbus_server.h"

LOG_MODULE_REGISTER(main, LOG_LEVEL_INF);

static struct plc_state_t plc_state;

int main(void)
{
	int64_t next_log_time;
	int log_count = 0;

	LOG_INF("PLC boot");

	plc_init(&plc_state);

	if (modbus_server_init(&plc_state) != 0) {
		LOG_ERR("Modbus server initialization failed");
	}

	k_msleep(2000);
	plc_cmd_start(&plc_state);

	next_log_time = k_uptime_get() + 10000;

	while (1) {
		plc_process(&plc_state);

		if (k_uptime_get() >= next_log_time) {
			LOG_INF("State: %d | Target: %d RPM | Current: %d RPM",
				plc_state.state,
				(int)plc_state.setpoint_rpm,
				(int)plc_state.current_rpm);

			next_log_time = k_uptime_get() + 10000;
			log_count++;

			if (log_count == 3) {
				LOG_WRN(">>> Operator changes target to 1300 RPM <<<");
				plc_state.setpoint_rpm = 1300.0f;
			} else if (log_count == 6) {
				LOG_INF(">>> Resetting fault and starting again <<<");
				plc_cmd_reset(&plc_state);
				plc_cmd_start(&plc_state);
				log_count = 0;
			}
		}

		k_msleep(500);
	}

	return 0;
}
