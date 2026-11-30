#include "plc.h"
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(plc_logic, LOG_LEVEL_INF);

void plc_init(struct plc_state_t *state) {
    state->state = PLC_STATE_IDLE;
    state->setpoint_rpm = 0.0f;
    state->current_rpm = 0.0f;
    state->fault_active = false;
    LOG_INF("PLC initialized. State: IDLE");
}

void plc_cmd_start(struct plc_state_t *state) {
    // Start only allowed from IDLE and if no active fault
    if (state->state == PLC_STATE_IDLE && !state->fault_active) {
        state->state = PLC_STATE_RUN;
        state->setpoint_rpm = 1000.0f; // Default setpoint
        LOG_INF("Command START received. State: RUN");
    } else {
        LOG_WRN("START ignored. Invalid state or fault active.");
    }
}

void plc_cmd_stop(struct plc_state_t *state) {
    // Stop allowed only from RUN
    if (state->state == PLC_STATE_RUN) {
        state->state = PLC_STATE_IDLE;
        state->setpoint_rpm = 0.0f;
        LOG_INF("Command STOP received. State: IDLE");
    } else {
        LOG_WRN("STOP ignored. Not in RUN state.");
    }
}

void plc_cmd_reset(struct plc_state_t *state) {
    // Reset allowed only from FAULT
    if (state->state == PLC_STATE_FAULT) {
        state->state = PLC_STATE_IDLE;
        state->fault_active = false;
        state->setpoint_rpm = 0.0f;
        LOG_INF("Command RESET received. Fault cleared. State: IDLE");
    } else {
        LOG_WRN("RESET ignored. No active fault.");
    }
}

void plc_process(struct plc_state_t *state) {
    // This function is called every 100ms from main.c

    // 1. Pump physics simulation (inertia, smooth acceleration)
    if (state->state == PLC_STATE_RUN) {
        if (state->current_rpm < state->setpoint_rpm) {
            state->current_rpm += 10.0f; // Accelerate
            if (state->current_rpm > state->setpoint_rpm) {
                state->current_rpm = state->setpoint_rpm; // Prevent overshoot
            }
        } else if (state->current_rpm > state->setpoint_rpm) {
            state->current_rpm -= 10.0f; // Decelerate to setpoint
        }
    } else {
        // If IDLE or FAULT, pump coasts down to 0
        if (state->current_rpm > 0.0f) {
            state->current_rpm -= 20.0f; 
            if (state->current_rpm < 0.0f) {
                state->current_rpm = 0.0f;
            }
        }
    }

    // 2. Safety interlock (Over-speed protection)
    // If the pump exceeds 1200 RPM for any reason, trigger a FAULT
    if (state->current_rpm > 1200.0f && state->state == PLC_STATE_RUN) {
        state->state = PLC_STATE_FAULT;
        state->fault_active = true;
        state->setpoint_rpm = 0.0f;
        LOG_ERR("CRITICAL: OVERSPEED FAULT! Pump stopped.");
    }
}