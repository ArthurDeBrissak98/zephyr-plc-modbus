#ifndef PLC_H_
#define PLC_H_

#include <stdbool.h>
#include <stdint.h>

// Finite State Machine states (renamed tag to avoid conflict with struct)
enum plc_fsm_state_t {
    PLC_STATE_IDLE,
    PLC_STATE_RUN,
    PLC_STATE_FAULT
};

// Main PLC state structure
struct plc_state_t {
    enum plc_fsm_state_t state;
    float setpoint_rpm;
    float current_rpm;
    bool fault_active;
};

// Function prototypes
void plc_init(struct plc_state_t *state);
void plc_process(struct plc_state_t *state);
void plc_cmd_start(struct plc_state_t *state);
void plc_cmd_stop(struct plc_state_t *state);
void plc_cmd_reset(struct plc_state_t *state);

#endif /* PLC_H_ */