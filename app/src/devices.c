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

void devices_init(void)
{
	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		struct app_device *dev = &device_table[i];

		dev->state = APP_DEVICE_IDLE;
		dev->target = 0.0f;
		dev->current = 0.0f;
		dev->fault_active = false;

		LOG_INF("%s initialized (id %u, base %u)",
			dev->name, dev->id, dev->reg_base);
	}
}

static float start_target(const struct app_device *dev)
{
	return (dev->type == APP_DEVICE_TYPE_PUMP) ? DEV_PUMP_TARGET_RPM
					       : DEV_VALVE_TARGET_PCT;
}

static int device_command(struct app_device *dev, uint16_t command)
{
	switch (command) {
	case APP_DEVICE_CMD_START:
		if (dev->state == APP_DEVICE_IDLE && !dev->fault_active) {
			dev->state = APP_DEVICE_RUN;
			dev->target = start_target(dev);
			LOG_INF("%s: START, target %d", dev->name,
				(int)dev->target);
		} else {
			LOG_WRN("%s: START ignored (state %d, fault %d)",
				dev->name, dev->state, dev->fault_active);
		}
		return 0;

	case APP_DEVICE_CMD_STOP:
		if (dev->state == APP_DEVICE_RUN) {
			dev->state = APP_DEVICE_IDLE;
			dev->target = 0.0f;
			LOG_INF("%s: STOP", dev->name);
		} else {
			LOG_WRN("%s: STOP ignored (not running)", dev->name);
		}
		return 0;

	case APP_DEVICE_CMD_RESET:
		if (dev->state == APP_DEVICE_FAULT) {
			dev->state = APP_DEVICE_IDLE;
			dev->fault_active = false;
			dev->target = 0.0f;
			LOG_INF("%s: RESET, fault cleared", dev->name);
		} else {
			LOG_WRN("%s: RESET ignored (no active fault)", dev->name);
		}
		return 0;

	default:
		LOG_WRN("%s: unknown command %u", dev->name, command);
		return -ENOTSUP;
	}
}

static void device_process(struct app_device *dev)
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
		LOG_ERR("%s: OVERSPEED FAULT at %d, output stopped",
			dev->name, (int)dev->current);
	}
}

void devices_process(void)
{
	for (size_t i = 0; i < ARRAY_SIZE(device_table); i++) {
		device_process(&device_table[i]);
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

	dev = device_at(addr, DEV_REG_TARGET);
	if (dev != NULL) {
		*value = (uint16_t)dev->target;
		return 0;
	}

	dev = device_at(addr, DEV_REG_CURRENT);
	if (dev != NULL) {
		*value = (uint16_t)dev->current;
		return 0;
	}

	dev = device_at(addr, DEV_REG_STATE);
	if (dev != NULL) {
		*value = (uint16_t)dev->state;
		return 0;
	}

	return -ENOTSUP;
}

int devices_write_reg(uint16_t addr, uint16_t value)
{
	struct app_device *dev;

	dev = device_at(addr, DEV_REG_TARGET);
	if (dev != NULL) {
		dev->target = (float)value;
		LOG_INF("%s: target set to %u", dev->name, value);
		return 0;
	}

	dev = device_at(addr, DEV_REG_COMMAND);
	if (dev != NULL) {
		return device_command(dev, value);
	}

	return -ENOTSUP;
}
