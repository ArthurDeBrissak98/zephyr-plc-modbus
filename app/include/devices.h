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

/*
 * Highest register address this server can serve.
 *
 * With CONFIG_MODBUS_FP_EXTENSIONS (default y) the Modbus subsystem reserves
 * addresses at and above 5000 for the "Daniels Flow Meter" 32-bit float
 * extensions and dispatches them to the floating-point callbacks. This server
 * implements only the integer callbacks, so a device whose window reaches
 * that address would answer FC03/FC16 with "illegal function". Keep the
 * constant in sync with MODBUS_FP_EXTENSIONS_ADDR in the Zephyr sources
 * (subsys/modbus/modbus_internal.h).
 */
#define MODBUS_FP_EXTENSIONS_LIMIT 5000

/*
 * Largest value accepted for a target/setpoint register.
 *
 * The simulation runs in engineering units and the register is 16-bit, so the
 * wire format cannot express more; rejecting out-of-range writes keeps the
 * value a client reads back identical to the one it wrote.
 */
#define DEV_MAX_TARGET 10000

/* Target set when a device is started, in engineering units. */
#define DEV_PUMP_TARGET_RPM   1000.0f
#define DEV_VALVE_TARGET_PCT  100.0f

/*
 * The fields below `fault_active` are configuration: they are set once at
 * build time and never written afterwards, so reading them without
 * synchronization is safe.
 *
 * `state`, `target`, `current` and `fault_active` are live state. They are
 * written both by devices_process() (main thread) and by the Modbus server
 * callbacks (system workqueue thread), so every access goes through the
 * accessors in this module, which serialize on an internal mutex.
 */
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

/*
 * Consistent copy of a device's live state.
 *
 * Callers that need to read state/target/current/fault_active must use
 * devices_status() rather than devices_get(): the fields of the live table
 * are updated from more than one thread and reading them through a bare
 * pointer is a data race.
 */
struct app_device_status {
	const char *name;
	enum app_device_state state;
	float target;
	float current;
	bool fault_active;
};

/** @brief Number of configured devices. */
size_t devices_count(void);

/**
 * @brief Device configuration by index, or NULL when out of range.
 *
 * Only the immutable configuration fields (id, name, type, reg_base and the
 * ramp/limit values) may be read through the returned pointer. Use
 * devices_status() for live state.
 */
const struct app_device *devices_get(size_t index);

/**
 * @brief Copy a device's live state under the module lock.
 *
 * @return 0 on success, -EINVAL when @p index is out of range or @p status
 *         is NULL.
 */
int devices_status(size_t index, struct app_device_status *status);

/** @brief Reset every device to its power-on state. */
void devices_init(void);

/**
 * @brief Advance the simulation of every device by one tick.
 *
 * Takes the device table lock internally; must not be called while holding it.
 */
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
