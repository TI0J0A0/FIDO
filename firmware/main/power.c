#include "power.h"

#include "bsp/esp-bsp.h"
#include "driver/i2c_master.h"
#include "esp_check.h"
#include "esp_log.h"

static const char *TAG = "fido_power";

#define AXP2101_ADDR 0x34
#define REG_STATUS1 0x00      // bit5 VBUS good, bit3 battery present
#define REG_STATUS2 0x01      // bits7:5 01=charging 10=discharging 00=standby; bit3 1=VBUS absent
#define REG_ADC_CTRL 0x30     // bit0 battery V, bit2 VBUS V, bit3 system V
#define REG_ADC_BATT_H 0x34   // 14-bit: H[5:0] << 8 | L (XPowersLib "H5L8" masks 0x1F)
#define REG_ADC_VBUS_H 0x38
#define REG_ADC_SYS_H 0x3A
#define REG_BATT_PERCENT 0xA4

static i2c_master_dev_handle_t s_dev;

static esp_err_t read_regs(uint8_t reg, uint8_t *data, size_t len)
{
    return i2c_master_transmit_receive(s_dev, &reg, 1, data, len, 100);
}

static esp_err_t write_reg(uint8_t reg, uint8_t value)
{
    uint8_t buf[2] = {reg, value};
    return i2c_master_transmit(s_dev, buf, sizeof buf, 100);
}

esp_err_t power_init(void)
{
    ESP_RETURN_ON_ERROR(bsp_i2c_init(), TAG, "I2C bus");  // idempotent; shared with touch
    i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = AXP2101_ADDR,
        .scl_speed_hz = 400000,
    };
    ESP_RETURN_ON_ERROR(i2c_master_bus_add_device(bsp_i2c_get_handle(), &cfg, &s_dev), TAG,
                        "add AXP2101");
    uint8_t adc = 0;
    ESP_RETURN_ON_ERROR(read_regs(REG_ADC_CTRL, &adc, 1), TAG, "AXP2101 not answering");
    // Measurement only: battery, VBUS and system voltage channels.
    ESP_RETURN_ON_ERROR(write_reg(REG_ADC_CTRL, adc | 0x01 | 0x04 | 0x08), TAG, "ADC enable");
    ESP_LOGI(TAG, "AXP2101 ready (ADC ctrl 0x%02x -> 0x%02x)", adc, adc | 0x0D);
    return ESP_OK;
}

static int adc_mv(uint8_t reg_h, uint8_t mask_h)
{
    uint8_t v[2];
    if (read_regs(reg_h, v, 2) != ESP_OK) {
        return 0;
    }
    return ((v[0] & mask_h) << 8) | v[1];
}

esp_err_t power_read(power_reading_t *out)
{
    uint8_t st[2];
    ESP_RETURN_ON_ERROR(read_regs(REG_STATUS1, st, 2), TAG, "status");

    *out = (power_reading_t){0};
    out->battery_present = (st[0] >> 3) & 1;
    out->usb_power = ((st[0] >> 5) & 1) && !((st[1] >> 3) & 1);
    out->charging = out->battery_present && ((st[1] >> 5) == 0x01);
    out->level_percent = -1;

    if (out->battery_present) {
        uint8_t pct = 0xFF;
        if (read_regs(REG_BATT_PERCENT, &pct, 1) == ESP_OK && pct <= 100) {
            out->level_percent = pct;
        }
        out->battery_mv = adc_mv(REG_ADC_BATT_H, 0x1F);
    }
    if (out->usb_power) {
        out->vbus_mv = adc_mv(REG_ADC_VBUS_H, 0x3F);
    }
    out->system_mv = adc_mv(REG_ADC_SYS_H, 0x3F);
    return ESP_OK;
}
