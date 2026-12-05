#include "devices.h"

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/util.h>

#include <errno.h>

LOG_MODULE_REGISTER(devices, LOG_LEVEL_INF);

/*
 * Device table.
 *
 * Keep this in sync with host/config.json: the dashboard addresses devices by
 * the same id/reg_base pair, so a mismatch shows up as a Modbus error in the
 * UI rather than as silently wrong data.
 */
static struct app_device device_table[] = {
	{
		.id = 0,
		.name = "Pump-1",
		.type = APP_DEVICE_TYPE_PUMP,
		.reg_base = 0,
		.ramp_up = 10.0f,
		.ramp_down = 10.0f,
		.coast_down = 20.0f,
		.overspeed_limit = 1200.0f,
	},
	{
		.id = 1,
		.name = "Valve-1",
		.type = APP_DEVICE_TYPE_VALVE,
		.reg_base = 10,
		.ramp_up = 5.0f,
		.ramp_down = 5.0f,
		.coast_down = 5.0f,
		/* A valve has no over-speed condition to protect against. */
		.overspeed_limit = 0.0f,
	},
};

size_t devices_count(void)
{
	return ARRAY_SIZE(device_table);
}

const struct app_device *devices_get(size_t index)
{
	if (index >= ARRAY_SIZE(device_table)) {
		return NULL;
	}

	return &device_table[index];
}

/*
 * Lock protecting the live state of every device: state, target, current and
 * fault_active.
 *
 * Those fields are touched from two contexts:
 *
 *   - devices_process() and devices_status(), called from main()
 *     (preemptible, priority 0);
 *   - devices_read_reg()/devices_write_reg(), called from the Modbus server
 *     callbacks, which the Modbus subsystem runs on a workqueue thread
 *     (cooperative, CONFIG_SYSTEM_WORKQUEUE_PRIORITY == -1).
 *
 * On the current build the two never interleave, because the work item is
 * only ever submitted by the TCP thread (priority 7), which itself runs only
 * while main() is sleeping in k_msleep(): a cooperative workqueue is not
 * preempted by preemptible main(), so a handler always runs to completion
 * before main() resumes. That is a scheduling accident, not a guarantee. The
 * moment the callbacks can run while main() is inside an update - SMP, a
 * deferred log that blocks the workqueue mid-update, or any future caller
 * with a higher priority - the read-modify-write sequences in
 * device_process() and device_command() start losing updates and can leave
 * e.g. state == RUN with fault_active == true.
 *
 * A mutex (rather than a spinlock) is used because both callers are thread
 * context and because Zephyr mutexes implement priority inheritance, which
 * bounds the priority inversion against the priority-0 main thread.
 *
 * Logging is deliberately done *after* the lock is released: LOG_* can block
 * (immediate mode writes to the console) or take its own locks, and calling
 * it while holding this mutex would both extend the critical section and
 * invite lock-order problems.
 */
K_MUTEX_DEFINE(device_lock);

/*
 * Validate the compile-time device table.
 *
 * device_at() resolves an address to the FIRST table entry that owns it, so
 * two devices whose register windows overlap make the second device's
 * registers unreachable and, worse, can route a command meant for one device
 * into another device's target register. Nothing else checks this: the table
 * is hand-edited, so the check runs once at boot and refuses to start rather
 * than serving wrong data.
 *
 * Each device owns reg_base + {0, 1, 2} and reg_base + 5.
 *
 * @return 0 when the table is consistent, negative errno otherwise.
 */
static int devices_validate(void)
{
	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		const struct app_device *a = &device_table[i];
		uint32_t highest = (uint32_t)a->reg_base + DEV_REG_COMMAND;

		if (highest > UINT16_MAX) {
			LOG_ERR("%s: reg_base %u does not fit the 16-bit "
				"Modbus address space (needs up to %u)",
				a->name, a->reg_base, highest);
			return -ERANGE;
		}

		/*
		 * With CONFIG_MODBUS_FP_EXTENSIONS (enabled by default) the
		 * Modbus subsystem routes holding-register addresses at or
		 * above MODBUS_FP_EXTENSIONS_ADDR (5000) to the
		 * floating-point callbacks, which this server does not
		 * provide, so FC03/FC16 there return "illegal function".
		 * Reject such a layout at boot instead of shipping a device
		 * whose registers cannot be read.
		 */
		if (highest >= MODBUS_FP_EXTENSIONS_LIMIT) {
			LOG_ERR("%s: reg_base %u reaches %u, which the Modbus "
				"floating-point extension reserves (limit %u); "
				"this server has no FP callbacks, so reads and "
				"writes there would fail",
				a->name, a->reg_base, highest,
				MODBUS_FP_EXTENSIONS_LIMIT);
			return -ERANGE;
		}

		for (size_t j = i + 1; j < ARRAY_SIZE(device_table); j++) {
			const struct app_device *b = &device_table[j];
			uint32_t a_low = a->reg_base;
			uint32_t b_low = b->reg_base;

			/*
			 * Windows have the same shape, so comparing bases is
			 * not enough: two bases may differ by less than the
			 * window span and still collide. Compare the actual
			 * occupied ranges instead.
			 */
			if (a_low == b_low) {
				LOG_ERR("%s and %s share reg_base %u",
					a->name, b->name, a->reg_base);
				return -EINVAL;
			}

			if (a_low < b_low) {
				uint32_t a_top = a_low + DEV_REG_COMMAND;

				/* b's lowest register is its own base. */
				if (b_low <= a_top) {
					LOG_ERR("%s (base %u) and %s (base %u) "
						"have overlapping register "
						"windows",
						a->name, a_low, b->name, b_low);
					return -EINVAL;
				}
			} else {
				uint32_t b_top = b_low + DEV_REG_COMMAND;

				if (a_low <= b_top) {
					LOG_ERR("%s (base %u) and %s (base %u) "
						"have overlapping register "
						"windows",
						a->name, a_low, b->name, b_low);
					return -EINVAL;
				}
			}
		}
	}

	return 0;
}

void devices_init(void)
{
	int err = devices_validate();

	if (err != 0) {
		/*
		 * A misconfigured table cannot be recovered at runtime: every
		 * subsequent register access would be ambiguous. Halt instead
		 * of serving wrong data.
		 */
		k_panic();
	}

	k_mutex_lock(&device_lock, K_FOREVER);

	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		struct app_device *dev = &device_table[i];

		dev->state = APP_DEVICE_IDLE;
		dev->target = 0.0f;
		dev->current = 0.0f;
		dev->fault_active = false;
	}

	k_mutex_unlock(&device_lock);

	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		const struct app_device *dev = &device_table[i];

		LOG_INF("%s initialized (id %u, base %u)",
			dev->name, dev->id, dev->reg_base);
	}
}

int devices_status(size_t index, struct app_device_status *status)
{
	if (index >= ARRAY_SIZE(device_table) || status == NULL) {
		return -EINVAL;
	}

	k_mutex_lock(&device_lock, K_FOREVER);

	status->name = device_table[index].name;
	status->state = device_table[index].state;
	status->target = device_table[index].target;
	status->current = device_table[index].current;
	status->fault_active = device_table[index].fault_active;

	k_mutex_unlock(&device_lock);

	return 0;
}

static float start_target(const struct app_device *dev)
{
	return (dev->type == APP_DEVICE_TYPE_PUMP) ? DEV_PUMP_TARGET_RPM
					       : DEV_VALVE_TARGET_PCT;
}

/* What device_command_locked() did, so the caller can log it after unlocking. */
enum device_cmd_result {
	DEVICE_CMD_RESULT_STARTED,
	DEVICE_CMD_RESULT_STOPPED,
	DEVICE_CMD_RESULT_RESET,
	DEVICE_CMD_RESULT_START_IGNORED,
	DEVICE_CMD_RESULT_STOP_IGNORED,
	DEVICE_CMD_RESULT_RESET_IGNORED,
	DEVICE_CMD_RESULT_UNKNOWN,
};

struct device_cmd_log {
	enum device_cmd_result result;
	const char *name;
	enum app_device_state state;
	bool fault_active;
	float target;
	uint16_t command;
};

/* Caller must hold device_lock. Never logs while holding it. */
static int device_command_locked(struct app_device *dev, uint16_t command,
				 struct device_cmd_log *log)
{
	log->name = dev->name;
	log->command = command;

	switch (command) {
	case APP_DEVICE_CMD_START:
		if (dev->state == APP_DEVICE_IDLE && !dev->fault_active) {
			dev->state = APP_DEVICE_RUN;
			dev->target = start_target(dev);
			log->result = DEVICE_CMD_RESULT_STARTED;
			log->target = dev->target;
		} else {
			log->result = DEVICE_CMD_RESULT_START_IGNORED;
			log->state = dev->state;
			log->fault_active = dev->fault_active;
		}
		return 0;

	case APP_DEVICE_CMD_STOP:
		if (dev->state == APP_DEVICE_RUN) {
			dev->state = APP_DEVICE_IDLE;
			dev->target = 0.0f;
			log->result = DEVICE_CMD_RESULT_STOPPED;
		} else {
			log->result = DEVICE_CMD_RESULT_STOP_IGNORED;
		}
		return 0;

	case APP_DEVICE_CMD_RESET:
		if (dev->state == APP_DEVICE_FAULT) {
			dev->state = APP_DEVICE_IDLE;
			dev->fault_active = false;
			dev->target = 0.0f;
			log->result = DEVICE_CMD_RESULT_RESET;
		} else {
			log->result = DEVICE_CMD_RESULT_RESET_IGNORED;
		}
		return 0;

	default:
		log->result = DEVICE_CMD_RESULT_UNKNOWN;
		return -ENOTSUP;
	}
}

static void device_log_command(const struct device_cmd_log *log)
{
	switch (log->result) {
	case DEVICE_CMD_RESULT_STARTED:
		LOG_INF("%s: START, target %d", log->name, (int)log->target);
		break;
	case DEVICE_CMD_RESULT_STOPPED:
		LOG_INF("%s: STOP", log->name);
		break;
	case DEVICE_CMD_RESULT_RESET:
		LOG_INF("%s: RESET, fault cleared", log->name);
		break;
	case DEVICE_CMD_RESULT_START_IGNORED:
		LOG_WRN("%s: START ignored (state %d, fault %d)",
			log->name, log->state, log->fault_active);
		break;
	case DEVICE_CMD_RESULT_STOP_IGNORED:
		LOG_WRN("%s: STOP ignored (not running)", log->name);
		break;
	case DEVICE_CMD_RESULT_RESET_IGNORED:
		LOG_WRN("%s: RESET ignored (no active fault)", log->name);
		break;
	case DEVICE_CMD_RESULT_UNKNOWN:
		LOG_WRN("%s: unknown command %u", log->name, log->command);
		break;
	}
}

/*
 * Advance one device by one tick.
 *
 * Caller must hold device_lock. Returns true when this tick tripped the
 * over-speed interlock, so the caller can emit the log line after unlocking.
 */
static bool device_process_locked(struct app_device *dev)
{
	/* Move the actuator towards its target while running. */
	if (dev->state == APP_DEVICE_RUN) {
		if (dev->current < dev->target) {
			dev->current += dev->ramp_up;
			if (dev->current > dev->target) {
				dev->current = dev->target;
			}
		} else if (dev->current > dev->target) {
			dev->current -= dev->ramp_down;
			if (dev->current < dev->target) {
				dev->current = dev->target;
			}
		}
	} else if (dev->current > 0.0f) {
		/* Idle or faulted: coast down to a standstill. */
		dev->current -= dev->coast_down;
		if (dev->current < 0.0f) {
			dev->current = 0.0f;
		}
	}

	/* Safety interlock: trip when the process value runs away. */
	if (dev->overspeed_limit > 0.0f &&
	    dev->state == APP_DEVICE_RUN &&
	    dev->current > dev->overspeed_limit) {
		dev->state = APP_DEVICE_FAULT;
		dev->fault_active = true;
		dev->target = 0.0f;
		return true;
	}

	return false;
}

void devices_process(void)
{
	struct fault_event {
		const char *name;
		float current;
	};
	struct fault_event faults[ARRAY_SIZE(device_table)];
	size_t fault_count = 0;

	k_mutex_lock(&device_lock, K_FOREVER);

	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		if (device_process_locked(&device_table[i]) &&
		    fault_count < ARRAY_SIZE(faults)) {
			faults[fault_count].name = device_table[i].name;
			faults[fault_count].current = device_table[i].current;
			fault_count++;
		}
	}

	k_mutex_unlock(&device_lock);

	for (size_t i = 0; i < fault_count; i++) {
		LOG_ERR("%s: OVERSPEED FAULT at %d, output stopped",
			faults[i].name, (int)faults[i].current);
	}
}

/* Find the device owning `reg_base + offset`, or NULL. */
static struct app_device *device_at(uint16_t addr, uint16_t offset)
{
	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		if (addr == (uint16_t)(device_table[i].reg_base + offset)) {
			return &device_table[i];
		}
	}

	return NULL;
}

int devices_read_reg(uint16_t addr, uint16_t *value)
{
	struct app_device *dev;
	int ret = -ENOTSUP;

	if (value == NULL) {
		return -EINVAL;
	}

	k_mutex_lock(&device_lock, K_FOREVER);

	dev = device_at(addr, DEV_REG_TARGET);
	if (dev != NULL) {
		*value = (uint16_t)dev->target;
		ret = 0;
		goto out;
	}

	dev = device_at(addr, DEV_REG_CURRENT);
	if (dev != NULL) {
		*value = (uint16_t)dev->current;
		ret = 0;
		goto out;
	}

	dev = device_at(addr, DEV_REG_STATE);
	if (dev != NULL) {
		*value = (uint16_t)dev->state;
		ret = 0;
	}

out:
	k_mutex_unlock(&device_lock);

	return ret;
}

int devices_write_reg(uint16_t addr, uint16_t value)
{
	struct device_cmd_log log;
	struct app_device *dev;
	const char *target_name = NULL;
	bool target_rejected = false;
	bool have_cmd_log = false;
	int ret = -ENOTSUP;

	k_mutex_lock(&device_lock, K_FOREVER);

	dev = device_at(addr, DEV_REG_TARGET);
	if (dev != NULL) {
		/*
		 * Reject rather than clamp: silently substituting a different
		 * setpoint would let a client believe it wrote a value the
		 * device never received.
		 */
		if (value > DEV_MAX_TARGET) {
			target_rejected = true;
			target_name = dev->name;
			ret = -EINVAL;
		} else {
			dev->target = (float)value;
			target_name = dev->name;
			ret = 0;
		}
	} else {
		dev = device_at(addr, DEV_REG_COMMAND);
		if (dev != NULL) {
			ret = device_command_locked(dev, value, &log);
			have_cmd_log = true;
		}
	}

	k_mutex_unlock(&device_lock);

	if (target_rejected) {
		LOG_WRN("%s: target %u rejected (max %d)",
			target_name, value, DEV_MAX_TARGET);
	} else if (target_name != NULL) {
		LOG_INF("%s: target set to %u", target_name, value);
	} else if (have_cmd_log) {
		device_log_command(&log);
	}

	return ret;
}

