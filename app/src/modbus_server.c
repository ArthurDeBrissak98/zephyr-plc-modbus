/*
 * Modbus TCP server for the PLC simulator (native_sim).
 *
 * Implemented after the canonical Zephyr sample
 * samples/subsys/modbus/tcp_server, using the raw-ADU Modbus interface plus
 * a plain TCP socket. On native_sim the socket is provided by the offloaded
 * (nsos) driver, so the server is reachable on the host loopback interface.
 */

#include "modbus_server.h"

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/modbus/modbus.h>
#include <zephyr/net/socket.h>

#include <zephyr/posix/arpa/inet.h>
#include <zephyr/posix/unistd.h>

#include <errno.h>
#include <string.h>

LOG_MODULE_REGISTER(modbus_server, LOG_LEVEL_INF);

/* Holding-register map exposed to Modbus clients.
 *
 *   0 -> setpoint RPM (read/write)
 *   1 -> current RPM  (read only)
 *   2 -> FSM state    (read only)
 *   5 -> command register (write only: 1 = start, 2 = stop, 3 = reset)
 */
#define REG_SETPOINT_RPM   0
#define REG_CURRENT_RPM    1
#define REG_STATE          2
#define REG_COMMAND        5

#define CMD_START          1
#define CMD_STOP           2
#define CMD_RESET          3

/* Modbus RAW interfaces are named "RAW_0", "RAW_1", ... by the subsystem. */
#define MODBUS_IFACE_NAME  "RAW_0"

static struct plc_state_t *plc_ptr;

/* Response handed over from the Modbus workqueue to the TCP thread. */
static struct modbus_adu tx_adu;
K_SEM_DEFINE(response_ready, 0, 1);

/*
 * K_THREAD_DEFINE starts the TCP thread at boot, possibly before main() has
 * initialized the Modbus interface. The thread waits on this semaphore so it
 * never serves a request on an unconfigured interface.
 */
K_SEM_DEFINE(server_started, 0, 1);

static int holding_reg_rd(uint16_t addr, uint16_t *reg)
{
	if (plc_ptr == NULL) {
		return -ENODEV;
	}

	switch (addr) {
	case REG_SETPOINT_RPM:
		*reg = (uint16_t)plc_ptr->setpoint_rpm;
		break;
	case REG_CURRENT_RPM:
		*reg = (uint16_t)plc_ptr->current_rpm;
		break;
	case REG_STATE:
		*reg = (uint16_t)plc_ptr->state;
		break;
	default:
		return -ENOTSUP;
	}

	return 0;
}

static int holding_reg_wr(uint16_t addr, uint16_t reg)
{
	if (plc_ptr == NULL) {
		return -ENODEV;
	}

	switch (addr) {
	case REG_SETPOINT_RPM:
		plc_ptr->setpoint_rpm = (float)reg;
		break;
	case REG_COMMAND:
		switch (reg) {
		case CMD_START:
			plc_cmd_start(plc_ptr);
			break;
		case CMD_STOP:
			plc_cmd_stop(plc_ptr);
			break;
		case CMD_RESET:
			plc_cmd_reset(plc_ptr);
			break;
		default:
			return -ENOTSUP;
		}
		break;
	default:
		return -ENOTSUP;
	}

	LOG_INF("Holding register write: addr=%u value=%u", addr, reg);

	return 0;
}

static struct modbus_user_callbacks mbs_cbs = {
	.holding_reg_rd = holding_reg_rd,
	.holding_reg_wr = holding_reg_wr,
};

/*
 * Called by the Modbus subsystem (from its workqueue) once a response ADU is
 * ready. We stash it and wake the TCP thread, which owns the socket.
 */
static int server_raw_cb(const int iface, const struct modbus_adu *adu,
			 void *user_data)
{
	ARG_UNUSED(iface);
	ARG_UNUSED(user_data);

	tx_adu.trans_id = adu->trans_id;
	tx_adu.proto_id = adu->proto_id;
	tx_adu.length = adu->length;
	tx_adu.unit_id = adu->unit_id;
	tx_adu.fc = adu->fc;
	memcpy(tx_adu.data, adu->data,
	       MIN(adu->length, sizeof(tx_adu.data)));

	k_sem_give(&response_ready);

	return 0;
}

static const struct modbus_iface_param server_param = {
	.mode = MODBUS_MODE_RAW,
	.server = {
		.user_cb = &mbs_cbs,
		.unit_id = 1,
	},
	.rawcb = {
		.raw_tx_cb = server_raw_cb,
		.user_data = NULL,
	},
};

int modbus_server_init(struct plc_state_t *state)
{
	int iface;
	int err;

	plc_ptr = state;

	iface = modbus_iface_get_by_name(MODBUS_IFACE_NAME);
	if (iface < 0) {
		LOG_ERR("Modbus interface %s not found (%d)",
			MODBUS_IFACE_NAME, iface);
		return iface;
	}

	err = modbus_init_server(iface, server_param);
	if (err < 0) {
		LOG_ERR("Failed to init Modbus server: %d", err);
		return err;
	}

	LOG_INF("Modbus interface %s initialized", MODBUS_IFACE_NAME);

	/* Unblock the TCP thread now that the interface is configured. */
	k_sem_give(&server_started);

	return 0;
}

static int modbus_tcp_reply(int client, const struct modbus_adu *adu)
{
	uint8_t header[MODBUS_MBAP_AND_FC_LENGTH];

	modbus_raw_put_header(adu, header);

	if (send(client, header, sizeof(header), 0) < 0) {
		return -errno;
	}

	if (adu->length > 0 &&
	    send(client, adu->data, adu->length, 0) < 0) {
		return -errno;
	}

	return 0;
}

static int modbus_tcp_connection(int client, int iface)
{
	static struct modbus_adu rx_adu;
	uint8_t header[MODBUS_MBAP_AND_FC_LENGTH];
	int rc;

	rc = recv(client, header, sizeof(header), MSG_WAITALL);
	if (rc <= 0) {
		return (rc == 0) ? -ENOTCONN : -errno;
	}

	modbus_raw_get_header(&rx_adu, header);

	/* rx_adu.length is the data length only (unit id and FC excluded). */
	if (rx_adu.length > 0) {
		rc = recv(client, rx_adu.data, rx_adu.length, MSG_WAITALL);
		if (rc <= 0) {
			return (rc == 0) ? -ENOTCONN : -errno;
		}
	}

	rc = modbus_raw_submit_rx(iface, &rx_adu);
	if (rc < 0) {
		LOG_ERR("Failed to submit raw ADU: %d", rc);
		return -EIO;
	}

	if (k_sem_take(&response_ready, K_MSEC(1000)) != 0) {
		LOG_ERR("Modbus response timeout");
		modbus_raw_set_server_failure(&tx_adu);
	}

	return modbus_tcp_reply(client, &tx_adu);
}

static void modbus_server_thread(void *arg1, void *arg2, void *arg3)
{
	struct sockaddr_in bind_addr = {
		.sin_family = AF_INET,
		.sin_port = htons(CONFIG_APP_MODBUS_TCP_PORT),
		.sin_addr.s_addr = htonl(INADDR_ANY),
	};
	int iface;
	int serv;

	ARG_UNUSED(arg1);
	ARG_UNUSED(arg2);
	ARG_UNUSED(arg3);

	/* Wait until modbus_server_init() has configured the interface. */
	k_sem_take(&server_started, K_FOREVER);

	iface = modbus_iface_get_by_name(MODBUS_IFACE_NAME);
	if (iface < 0) {
		LOG_ERR("Modbus interface not available");
		return;
	}

	serv = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (serv < 0) {
		LOG_ERR("socket() failed: %d", errno);
		return;
	}

	/*
	 * Allow immediate rebinding while a previous connection lingers in
	 * TIME_WAIT. Without this, restarting the simulator fails to bind with
	 * EADDRINUSE (112) until the old socket times out.
	 */
	{
		int opt = 1;

		if (setsockopt(serv, SOL_SOCKET, SO_REUSEADDR,
			       &opt, sizeof(opt)) < 0) {
			LOG_WRN("setsockopt(SO_REUSEADDR) failed: %d", errno);
		}
	}

	if (bind(serv, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
		LOG_ERR("bind() failed on port %d: %d",
			CONFIG_APP_MODBUS_TCP_PORT, errno);
		close(serv);
		return;
	}

	if (listen(serv, 5) < 0) {
		LOG_ERR("listen() failed: %d", errno);
		close(serv);
		return;
	}

	LOG_INF("Modbus TCP server listening on 0.0.0.0:%d",
		CONFIG_APP_MODBUS_TCP_PORT);

	while (1) {
		struct sockaddr_in client_addr;
		socklen_t client_addr_len = sizeof(client_addr);
		int client;
		int rc;

		client = accept(serv, (struct sockaddr *)&client_addr,
				&client_addr_len);
		if (client < 0) {
			LOG_ERR("accept() failed: %d", errno);
			continue;
		}

		LOG_INF("Client connected");

		do {
			rc = modbus_tcp_connection(client, iface);
		} while (rc == 0);

		close(client);
		LOG_INF("Client disconnected (%d)", rc);
	}
}

K_THREAD_DEFINE(modbus_tid, 4096, modbus_server_thread, NULL, NULL, NULL,
		K_PRIO_PREEMPT(7), 0, 0);
