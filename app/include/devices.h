#ifndef DEVICES_H_
#define DEVICES_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/*
 * Device model.
 *
 * Every device exposes the same holding-register layout, relative to its
 * `reg_base`:
 *
 *   base + 0  target   read / write   engineering units (rpm, %)
 *   base + 1  current  read only      engineering units
 *   base + 2  state    read only      0 = IDLE, 1 = RUN, 2 = FAULT
 *   base + 5  command  write only     1 = START, 2 = STOP, 3 = RESET
 *
 * Adding a device means adding a row to the table in devices.c and a matching
 * entry to host/config.json (same id, name, type and reg_base).
 */

/* FSM states shared by every device type; mirrored to register base+2. */
enum app_device_state {
	APP_DEVICE_IDLE = 0,
	APP_DEVICE_RUN = 1,
	APP_DEVICE_FAULT = 2,
};

/* Command codes written to register base+5. */
enum app_device_command {
	APP_DEVICE_CMD_START = 1,
	APP_DEVICE_CMD_STOP = 2,
	APP_DEVICE_CMD_RESET = 3,
};

enum app_device_type {
	APP_DEVICE_TYPE_PUMP,
	APP_DEVICE_TYPE_VALVE,
};

/* Register offsets relative to a device's reg_base. */
#define DEV_REG_TARGET   0
#define DEV_REG_CURRENT  1
#define DEV_REG_STATE    2
#define DEV_REG_COMMAND  5

/* Number of contiguous registers starting at base+0 (target..state). */
#define DEV_REG_STATUS_COUNT 3

/* Target set when a device is started, in engineering units. */
#define DEV_PUMP_TARGET_RPM   1000.0f
#define DEV_VALVE_TARGET_PCT  100.0f

struct app_device {
	uint8_t id;
	const char *name;
	enum app_device_type type;
	uint16_t reg_base;

	enum app_device_state state;
	float target;
	float current;
	bool fault_active;

	/* Movement rates, in engineering units per process tick (100 ms). */
	float ramp_up;
	float ramp_down;
	float coast_down;

	/* Over-speed interlock threshold; <= 0 disables it (e.g. valves). */
	float overspeed_limit;
};

/** @brief Number of configured devices. */
size_t devices_count(void);

/** @brief Device by index, or NULL when out of range. */
const struct app_device *devices_get(size_t index);

/** @brief Reset every device to its power-on state. */
void devices_init(void);

/** @brief Advance the simulation of every device by one tick. */
void devices_process(void);

/**
 * @brief Read a holding register.
 *
 * @return 0 on success, -ENOTSUP when no device owns the address.
 */
int devices_read_reg(uint16_t addr, uint16_t *value);

/**
 * @brief Write a holding register (target or command).
 *
 * @return 0 on success, -ENOTSUP when no device owns the address or the
 *         command code is unknown.
 */
int devices_write_reg(uint16_t addr, uint16_t value);

#endif /* DEVICES_H_ */
