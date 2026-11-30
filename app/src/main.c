#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(plc_modbus);

int main(void)
{
    LOG_INF("PLC boot");

    while (1) {
        k_sleep(K_FOREVER);
    }

    return 0;
}