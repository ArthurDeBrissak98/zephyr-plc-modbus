#ifndef MODBUS_SERVER_H
#define MODBUS_SERVER_H

/**
 * @brief Initialize the Modbus TCP server.
 *
 * Registers the raw-ADU Modbus interface and starts the TCP listener thread.
 * Register access is served from the device table in devices.c, so no state
 * pointer is needed here.
 *
 * @return 0 on success, negative errno on failure
 */
int modbus_server_init(void);

#endif /* MODBUS_SERVER_H */
