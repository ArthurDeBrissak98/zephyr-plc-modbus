#ifndef MODBUS_SERVER_H
#define MODBUS_SERVER_H

#include "plc.h"
#include <zephyr/kernel.h>

// Modbus server thread and stack
extern struct k_thread modbus_thread;
extern k_thread_stack_t modbus_stack[];

/**
 * @brief Initialize Modbus TCP server
 * 
 * @param plc Pointer to PLC state structure
 * @return 0 on success, negative error code on failure
 */
int modbus_server_init(struct plc_state_t *plc);

#endif // MODBUS_SERVER_H