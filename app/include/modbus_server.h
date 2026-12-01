#ifndef MODBUS_SERVER_H
#define MODBUS_SERVER_H

#include "plc.h"

/**
 * @brief Initialize the Modbus TCP server and link it with the PLC state.
 *
 * @param state Pointer to the PLC state structure (must outlive the server)
 * @return 0 on success, negative errno on failure
 */
int modbus_server_init(struct plc_state_t *state);

#endif /* MODBUS_SERVER_H */
