#include "modbus_server.h"
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/modbus/modbus.h>
#include <zephyr/net/socket.h>
#include <string.h>

LOG_MODULE_REGISTER(modbus_server, LOG_LEVEL_DBG);

#define MODBUS_PORT 502
#define IFACE_IDX 0

static struct plc_state_t *plc_ptr;
static int client_fd = -1;

// Define thread stack and thread structure
K_THREAD_STACK_DEFINE(modbus_stack, 2048);
struct k_thread modbus_thread;

// Колбэк чтения Holding Registers (FC03)
static int holding_reg_rd(uint16_t addr, uint16_t *reg)
{
    if (!plc_ptr) return -ENOTSUP;
    
    switch (addr) {
        case 0: *reg = (uint16_t)plc_ptr->setpoint_rpm; break;
        case 1: *reg = (uint16_t)plc_ptr->current_rpm; break;
        case 2: *reg = (uint16_t)plc_ptr->state; break;
        default: return -ENOTSUP;
    }
    return 0;
}

// Колбэк записи Holding Registers (FC06/FC16)
static int holding_reg_wr(uint16_t addr, uint16_t reg)
{
    if (!plc_ptr) return -ENOTSUP;
    
    if (addr == 5) {
        if (reg == 1) plc_cmd_start(plc_ptr);
        else if (reg == 2) plc_cmd_stop(plc_ptr);
        else if (reg == 3) plc_cmd_reset(plc_ptr);
    }
    return 0;
}

static struct modbus_user_callbacks mbcb = {
    .holding_reg_rd = holding_reg_rd,
    .holding_reg_wr = holding_reg_wr,
};

// Колбэк отправки ответа по TCP
static int raw_tx_cb(const int iface, const struct modbus_adu *adu, void *user_data)
{
    ARG_UNUSED(iface);
    int client = *(int *)user_data;
    if (client < 0) return -EIO;

    // modbus_raw_put_header сам сформирует MBAP + FC заголовок
    uint8_t header[MODBUS_MBAP_AND_FC_LENGTH];
    modbus_raw_put_header(adu, header);

    int ret = zsock_send(client, header, sizeof(header), 0);
    if (ret < 0) return ret;

    // Отправляем данные (если они есть)
    if (adu->length > 0) {
        ret = zsock_send(client, adu->data, adu->length, 0);
        if (ret < 0) return ret;
    }

    return 0;
}

// Поток обработки TCP-соединений
void modbus_server_thread(void *arg1, void *arg2, void *arg3)
{
    ARG_UNUSED(arg1); ARG_UNUSED(arg2); ARG_UNUSED(arg3);
    
    int server_fd = zsock_socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (server_fd < 0) {
        LOG_ERR("Socket create failed: %d", server_fd);
        return;
    }

    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_port = htons(MODBUS_PORT),
        .sin_addr = { .s_addr = htonl(INADDR_ANY) }
    };

    if (zsock_bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        LOG_ERR("Bind failed");
        zsock_close(server_fd);
        return;
    }

    if (zsock_listen(server_fd, 1) < 0) {
        LOG_ERR("Listen failed");
        zsock_close(server_fd);
        return;
    }

    LOG_INF("Modbus TCP server listening on port %d", MODBUS_PORT);

    while (1) {
        client_fd = zsock_accept(server_fd, NULL, NULL);
        if (client_fd < 0) {
            LOG_ERR("Accept failed: %d", client_fd);
            continue;
        }

        LOG_INF("Client connected");

        uint8_t rx_buf[CONFIG_MODBUS_RAW_ADU_MAX_LENGTH];
        struct modbus_adu adu;

        while (1) {
            // Читаем MBAP заголовок (7 байт)
            int n = zsock_recv(client_fd, rx_buf, MODBUS_MBAP_AND_FC_LENGTH, 0);
            if (n <= 0) {
                LOG_INF("Client disconnected");
                break;
            }

            // Парсим заголовок
            int rc = modbus_raw_get_header(&adu, rx_buf);
            if (rc < 0) {
                LOG_ERR("MBAP parse failed: %d", rc);
                break;
            }

            // Читаем остальные данные если есть
            if (adu.length > 0) {
                n = zsock_recv(client_fd, rx_buf, adu.length, 0);
                if (n <= 0) break;
                memcpy(adu.data, rx_buf, adu.length);
            }

            // Обрабатываем запрос
            rc = modbus_raw_submit_rx(IFACE_IDX, &adu);
            if (rc < 0) {
                LOG_ERR("Submit failed: %d", rc);
                break;
            }

            // Отправляем ответ
            rc = modbus_raw_tx(IFACE_IDX, raw_tx_cb, &client_fd);
            if (rc < 0) {
                LOG_ERR("TX failed: %d", rc);
                break;
            }
        }

        zsock_close(client_fd);
        client_fd = -1;
    }
}

// Инициализация Modbus сервера
int modbus_server_init(struct plc_state_t *plc)
{
    plc_ptr = plc;

    // Инициализация интерфейса Modbus RAW ADU
    int rc = modbus_raw_init(IFACE_IDX);
    if (rc < 0) {
        LOG_ERR("Modbus init failed: %d", rc);
        return rc;
    }

    rc = modbus_register_user_callbacks(IFACE_IDX, &mbcb, NULL);
    if (rc < 0) {
        LOG_ERR("Register callbacks failed: %d", rc);
        return rc;
    }

    // Запуск потока сервера
    k_thread_create(&modbus_thread, modbus_stack,
                    K_THREAD_STACK_SIZEOF(modbus_stack),
                    modbus_server_thread,
                    NULL, NULL, NULL,
                    K_PRIO_COOP(CONFIG_MODBUS_SERVER_THREAD_PRIORITY),
                    0, K_NO_WAIT);

    LOG_INF("Modbus server initialized");
    return 0;
}