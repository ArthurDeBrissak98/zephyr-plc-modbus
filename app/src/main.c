#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include "plc.h"

LOG_MODULE_REGISTER(main, LOG_LEVEL_INF);

struct plc_state_t plc_state;

int main(void)
{
    LOG_INF("PLC boot");
    plc_init(&plc_state);

    // Wait a bit and send START command to test
    k_sleep(K_MSEC(1000));
    plc_cmd_start(&plc_state);

    while (1) {
        // Update physics and FSM every 100 ms
        plc_process(&plc_state);
        
        // Log current status
        LOG_INF("State: %d | Target: %.1f RPM | Current: %.1f RPM", 
                plc_state.state, 
                (double)plc_state.setpoint_rpm, 
                (double)plc_state.current_rpm);

        k_sleep(K_MSEC(100));
    }
    return 0;
}