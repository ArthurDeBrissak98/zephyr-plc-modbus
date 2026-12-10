/*
 * Modbus TCP server for the PLC simulator (native_sim).
 *
 * Implemented after the canonical Zephyr sample
 * samples/subsys/modbus/tcp_server, using the raw-ADU Modbus interface plus
 * a plain TCP socket. On native_sim the socket is provided by the offloaded
 * (nsos) driver, so the server is reachable on the host loopback interface.
 */

#include "modbus_server.h"
#include "devices.h"

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/modbus/modbus.h>
#include <zephyr/net/socket.h>

#include <zephyr/posix/arpa/inet.h>
#include <zephyr/posix/sys/time.h>
#include <zephyr/posix/unistd.h>

#include <errno.h>
#include <string.h>

LOG_MODULE_REGISTER(modbus_server, LOG_LEVEL_INF);

/* Holding registers are served from the device table in devices.c; see
 * app/include/devices.h for the per-device register layout.
 */

/* Modbus RAW interfaces are named "RAW_0", "RAW_1", ... by the subsystem. */
#define MODBUS_IFACE_NAME  "RAW_0"

/* Unit id this server answers to (see server_param.server.unit_id). */
#define MODBUS_SERVER_UNIT_ID  1

/* Modbus/TCP protocol identifier; every valid ADU carries zero. */
#define MODBUS_ADU_PROTO_ID  0

/*
 * A client that completes the TCP handshake and then goes silent must not be
 * able to wedge the server. The Modbus server serves one connection at a
 * time, so without a receive timeout a single idle peer blocks every other
 * client (including the HMI) forever.
 */
#define MODBUS_RECV_TIMEOUT_MS  2000

/*
 * How long to wait for the Modbus workqueue to produce a response. This is a
 * software round trip on the same device, so it is normally microseconds; the
 * budget exists only so a wedged workqueue cannot stall the socket thread.
 *
 * This wait is only entered for frames that must produce a reply. Frames the
 * subsystem rejects (bad protocol id, oversized body) and frames that are
 * answered with silence (broadcast, foreign unit id) never reach it -- see
 * modbus_tcp_connection(). Waiting here for a reply that can never arrive is
 * what previously let one client occupy the single connection slot
 * indefinitely by sending one such frame per receive timeout.
 */
#define MODBUS_RESPONSE_TIMEOUT_MS  1000

/*
 * Longest a single connection may hold the one connection slot, measured from
 * accept(). The per-receive timeout only bounds silence; without this cap a
 * client that keeps sending frames -- valid, malformed or broadcast -- keeps
 * the slot forever and starves every other client. A legitimate client (the
 * dashboard opens one connection per transaction, the smoke test a handful)
 * never comes close.
 */
#define MODBUS_CONNECTION_BUDGET_MS  10000

/* Response handed over from the Modbus workqueue to the TCP thread. */
static struct modbus_adu tx_adu;

/*
 * Guards tx_adu between the Modbus workqueue (server_raw_cb) and the TCP
 * thread. A spinlock is used because the callback must not block: it runs on
 * the system workqueue, which is cooperative, so a mutex taken there could
 * stall unrelated work items.
 */
static struct k_spinlock tx_adu_lock;

K_SEM_DEFINE(response_ready, 0, 1);

/*
 * K_THREAD_DEFINE starts the TCP thread at boot, possibly before main() has
 * initialized the Modbus interface. The thread waits on this semaphore so it
 * never serves a request on an unconfigured interface.
 */
K_SEM_DEFINE(server_started, 0, 1);

static int holding_reg_rd(uint16_t addr, uint16_t *reg)
{
	return devices_read_reg(addr, reg);
}

static int holding_reg_wr(uint16_t addr, uint16_t reg)
{
	return devices_write_reg(addr, reg);
}

static struct modbus_user_callbacks mbs_cbs = {
	.holding_reg_rd = holding_reg_rd,
	.holding_reg_wr = holding_reg_wr,
};

/*
 * Called by the Modbus subsystem (from its workqueue) once a response ADU is
 * ready. We stash it and wake the TCP thread, which owns the socket.
 *
 * Only the copy is done under the lock: k_sem_give() may reschedule, and a
 * context switch must never happen while a spinlock is held.
 */
static int server_raw_cb(const int iface, const struct modbus_adu *adu,
			 void *user_data)
{
	k_spinlock_key_t key;

	ARG_UNUSED(iface);
	ARG_UNUSED(user_data);

	key = k_spin_lock(&tx_adu_lock);

	tx_adu.trans_id = adu->trans_id;
	tx_adu.proto_id = adu->proto_id;
	tx_adu.length = adu->length;
	tx_adu.unit_id = adu->unit_id;
	tx_adu.fc = adu->fc;
	memcpy(tx_adu.data, adu->data,
	       MIN(adu->length, sizeof(tx_adu.data)));

	k_spin_unlock(&tx_adu_lock, key);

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

int modbus_server_init(void)
{
	int iface;
	int err;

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

/*
 * Read exactly @p len bytes.
 *
 * MSG_WAITALL only guarantees a full buffer while the connection stays open:
 * a peer that closes early, or a socket-level timeout, yields a short
 * positive count. Treating that as a complete frame would parse bytes that
 * were never received, so the count is checked explicitly and the loop
 * handles a partial read.
 *
 * @return 0 on success, -ENOTCONN when the peer closed, -errno otherwise,
 *         -EAGAIN when the receive timed out.
 */
static int recv_exact(int sock, void *buf, size_t len)
{
	uint8_t *out = buf;
	size_t done = 0;

	while (done < len) {
		ssize_t rc = recv(sock, out + done, len - done, 0);

		if (rc == 0) {
			return -ENOTCONN;
		}
		if (rc < 0) {
			if (errno == EAGAIN || errno == EWOULDBLOCK) {
				return -EAGAIN;
			}
			if (errno == EINTR) {
				continue;
			}
			return -errno;
		}

		done += (size_t)rc;
	}

	return 0;
}

/*
 * Wait for the response to the transaction identified by @p trans_id.
 *
 * The Modbus server echoes the request's transaction id, so a response that
 * carries a different id belongs to an earlier, already timed-out request.
 * Such a stale response is discarded rather than delivered: replying to the
 * current request with it would answer the wrong transaction and would
 * permanently desynchronize the client.
 *
 * @return true when @p out holds the matching response.
 */
static bool take_response(uint16_t trans_id, struct modbus_adu *out)
{
	int64_t deadline = k_uptime_get() + MODBUS_RESPONSE_TIMEOUT_MS;

	while (k_uptime_get() < deadline) {
		k_timeout_t remaining = K_MSEC(deadline - k_uptime_get());
		k_spinlock_key_t key;

		if (k_sem_take(&response_ready, remaining) != 0) {
			return false;
		}

		key = k_spin_lock(&tx_adu_lock);
		*out = tx_adu;
		k_spin_unlock(&tx_adu_lock, key);

		if (out->trans_id == trans_id) {
			return true;
		}

		LOG_WRN("Discarding stale response: trans_id %u, expected %u",
			out->trans_id, trans_id);
	}

	return false;
}

static int modbus_tcp_connection(int client, int iface)
{
	static struct modbus_adu rx_adu;
	struct modbus_adu resp;
	uint8_t header[MODBUS_MBAP_AND_FC_LENGTH];
	int rc;

	rc = recv_exact(client, header, sizeof(header));
	if (rc < 0) {
		return rc;
	}

	modbus_raw_get_header(&rx_adu, header);

	/*
	 * Reject locally everything the Modbus subsystem would drop. Each of
	 * these frames produces no reply, so waiting for one below would burn
	 * the whole response timeout and hand a client a cheap way to occupy
	 * the single connection slot.
	 */
	if (rx_adu.proto_id != MODBUS_ADU_PROTO_ID) {
		LOG_WRN("Unsupported Modbus protocol id %u, frame dropped",
			rx_adu.proto_id);
		return -EPROTO;
	}

	/* rx_adu.length is the data length only (unit id and FC excluded). */
	if (rx_adu.length > sizeof(rx_adu.data)) {
		LOG_WRN("Oversized ADU body: %u bytes",
			(unsigned int)rx_adu.length);
		return -EMSGSIZE;
	}

	if (rx_adu.length > 0) {
		rc = recv_exact(client, rx_adu.data, rx_adu.length);
		if (rc < 0) {
			return rc;
		}
	}

	/*
	 * The server answers unit id 0 (broadcast) and foreign unit ids with
	 * silence by design. Submit them for accounting, then carry on without
	 * waiting for a response that is never produced.
	 */
	if (rx_adu.unit_id != 0 && rx_adu.unit_id != MODBUS_SERVER_UNIT_ID) {
		LOG_DBG("Ignoring frame for foreign unit id %u", rx_adu.unit_id);
		(void)modbus_raw_submit_rx(iface, &rx_adu);
		return 0;
	}

	if (rx_adu.unit_id == 0) {
		LOG_DBG("No reply to broadcast frame fc 0x%02x", rx_adu.fc);
		(void)modbus_raw_submit_rx(iface, &rx_adu);
		return 0;
	}

	rc = modbus_raw_submit_rx(iface, &rx_adu);
	if (rc < 0) {
		LOG_ERR("Failed to submit raw ADU: %d", rc);
		return -EIO;
	}

	if (!take_response(rx_adu.trans_id, &resp)) {
		LOG_ERR("Modbus response timeout (trans_id %u)", rx_adu.trans_id);
		return 0;
	}

	return modbus_tcp_reply(client, &resp);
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
		int64_t conn_deadline;
		int client;
		int rc;

		client = accept(serv, (struct sockaddr *)&client_addr,
				&client_addr_len);
		if (client < 0) {
			LOG_ERR("accept() failed: %d", errno);
			continue;
		}

		LOG_INF("Client connected");

		/*
		 * Bound every receive on this connection. Without it a peer
		 * that connects and then sends nothing blocks this thread
		 * forever, and because the server serves one client at a time
		 * that would lock out every other Modbus client.
		 */
		{
			struct timeval tv = {
				.tv_sec = MODBUS_RECV_TIMEOUT_MS / 1000,
				.tv_usec = (MODBUS_RECV_TIMEOUT_MS % 1000) * 1000,
			};

			if (setsockopt(client, SOL_SOCKET, SO_RCVTIMEO,
				       &tv, sizeof(tv)) < 0) {
				LOG_WRN("setsockopt(SO_RCVTIMEO) failed: %d",
					errno);
			}
		}

		/*
		 * The receive timeout only bounds silence. Cap the total time one
		 * connection may occupy the slot, so a client that keeps sending
		 * frames -- however well formed -- cannot starve the others.
		 */
		conn_deadline = k_uptime_get() + MODBUS_CONNECTION_BUDGET_MS;

		do {
			rc = modbus_tcp_connection(client, iface);

			if (rc == 0 && k_uptime_get() > conn_deadline) {
				LOG_WRN("Connection exceeded its %d ms budget, "
					"closing", MODBUS_CONNECTION_BUDGET_MS);
				rc = -ETIMEDOUT;
			}
		} while (rc == 0);

		close(client);

		if (rc == -EAGAIN) {
			LOG_INF("Client idle timeout, connection closed");
		} else if (rc == -ETIMEDOUT) {
			LOG_INF("Client connection budget exhausted");
		} else {
			LOG_INF("Client disconnected (%d)", rc);
		}
	}
}

K_THREAD_DEFINE(modbus_tid, 4096, modbus_server_thread, NULL, NULL, NULL,
		K_PRIO_PREEMPT(7), 0, 0);
