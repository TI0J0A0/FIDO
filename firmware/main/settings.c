#include "settings.h"

#include <stdio.h>
#include <string.h>

#include "bsp/esp-bsp.h"
#include "esp_app_desc.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "face.h"
#include "lvgl.h"
#include "net.h"
#include "nvs.h"
#include "voice.h"

static const char *TAG = "fido_settings";

/* Built only while open, deleted on close: it costs no RAM or CPU while FIDO is on screen. */

#define C_BG 0x05080A
#define C_CARD 0x141B20
#define C_TEXT 0xE6E0D2
#define C_DIM 0x8C9599
#define C_ACCENT 0x4DF5D8
#define C_WARN 0xFFB547

#define DEFAULT_BRIGHTNESS 80
#define CLOSE_AFTER_IDLE_MS 90000
#define MIN_PASSWORD 8
#define MAX_LIST 16

typedef enum { PAGE_MAIN, PAGE_WIFI, PAGE_PASSWORD } page_t;

static int s_brightness = DEFAULT_BRIGHTNESS;
static power_reading_t s_power;
static bool s_have_power;

static struct {
    lv_obj_t *scr, *face_scr;
    lv_timer_t *timer;
    page_t page;
    lv_obj_t *pages[3];
    // main page
    lv_obj_t *wifi_name, *wifi_detail, *forget_btn;
    lv_obj_t *bright_label, *vol_label, *info;
    // Wi-Fi page
    lv_obj_t *scan_btn, *scan_status, *list;
    bool scan_wanted, scan_pending;
    int scan_tries;
    net_ap_t aps[MAX_LIST];
    int ap_count;
    // password page
    lv_obj_t *pass_title, *ta, *kb, *pass_status;
    char join_ssid[33];
    bool join_watch;
} S;

/* ------------------------------------------------------------------ persistence */

void settings_init(void)
{
    nvs_handle_t h;
    int32_t v;
    if (nvs_open("fido", NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_i32(h, "bright", &v) == ESP_OK && v >= 10 && v <= 100) {
            s_brightness = (int)v;
        }
        nvs_close(h);
    }
}

int settings_brightness(void)
{
    return s_brightness;
}

static void save_brightness(void)
{
    nvs_handle_t h;
    if (nvs_open("fido", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_i32(h, "bright", s_brightness);
        nvs_commit(h);
        nvs_close(h);
    }
}

void settings_set_power(const power_reading_t *r)
{
    s_power = *r;
    s_have_power = true;
}

/* ------------------------------------------------------------------ small widgets */

static void set_text(lv_obj_t *label, const char *text)
{
    if (label && strcmp(lv_label_get_text(label), text) != 0) {
        lv_label_set_text(label, text);  // only when it changed: no needless redraws
    }
}

static lv_obj_t *label(lv_obj_t *parent, const lv_font_t *font, uint32_t color, const char *text)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, lv_color_hex(color), 0);
    lv_label_set_text(l, text);
    return l;
}

static lv_obj_t *button(lv_obj_t *parent, const char *text, lv_event_cb_t cb)
{
    lv_obj_t *b = lv_button_create(parent);
    lv_obj_set_style_bg_color(b, lv_color_hex(0x22303A), 0);
    lv_obj_set_style_radius(b, 14, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);
    lv_obj_set_style_pad_hor(b, 18, 0);
    lv_obj_set_style_pad_ver(b, 12, 0);
    lv_obj_t *l = label(b, &lv_font_montserrat_20, C_TEXT, text);
    lv_obj_center(l);
    lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, NULL);
    return b;
}

static lv_obj_t *card(lv_obj_t *parent)
{
    lv_obj_t *c = lv_obj_create(parent);
    lv_obj_remove_style_all(c);
    lv_obj_set_width(c, lv_pct(100));
    lv_obj_set_height(c, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_color(c, lv_color_hex(C_CARD), 0);
    lv_obj_set_style_bg_opa(c, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(c, 18, 0);
    lv_obj_set_style_pad_all(c, 16, 0);
    lv_obj_set_style_pad_row(c, 10, 0);
    lv_obj_set_flex_flow(c, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_scrollable(c, false);
    return c;
}

static lv_obj_t *slider(lv_obj_t *parent, int value, lv_event_cb_t cb)
{
    lv_obj_t *s = lv_slider_create(parent);
    lv_obj_set_width(s, lv_pct(94));
    lv_obj_set_height(s, 14);
    lv_obj_set_style_margin_ver(s, 10, 0);
    lv_obj_align(s, LV_ALIGN_CENTER, 0, 0);
    lv_slider_set_range(s, 10, 100);
    lv_slider_set_value(s, value, LV_ANIM_OFF);
    lv_obj_set_style_bg_color(s, lv_color_hex(0x2A3640), LV_PART_MAIN);
    lv_obj_set_style_bg_color(s, lv_color_hex(C_ACCENT), LV_PART_INDICATOR);
    lv_obj_set_style_bg_color(s, lv_color_hex(C_TEXT), LV_PART_KNOB);
    lv_obj_set_style_pad_all(s, 8, LV_PART_KNOB);
    lv_obj_set_ext_click_area(s, 16);
    lv_obj_add_event_cb(s, cb, LV_EVENT_ALL, NULL);
    return s;
}

/* A page: header (back arrow + title) and a scrolling column below it. Returns the column. */
static lv_obj_t *page(page_t id, const char *title, lv_event_cb_t back, lv_obj_t **title_out)
{
    lv_obj_t *p = lv_obj_create(S.scr);
    lv_obj_remove_style_all(p);
    lv_obj_set_size(p, 480, 480);
    lv_obj_set_scrollable(p, false);
    S.pages[id] = p;

    lv_obj_t *b = button(p, LV_SYMBOL_LEFT, back);
    lv_obj_set_pos(b, 22, 18);
    lv_obj_set_ext_click_area(b, 12);
    lv_obj_t *t = label(p, &lv_font_montserrat_28, C_TEXT, title);
    lv_obj_set_pos(t, 96, 26);
    lv_obj_set_width(t, 360);
    lv_label_set_long_mode(t, LV_LABEL_LONG_MODE_DOTS);
    if (title_out) {
        *title_out = t;
    }

    lv_obj_t *col = lv_obj_create(p);
    lv_obj_remove_style_all(col);
    lv_obj_set_pos(col, 0, 82);
    lv_obj_set_size(col, 480, 398);
    lv_obj_set_style_pad_hor(col, 22, 0);
    lv_obj_set_style_pad_bottom(col, 28, 0);
    lv_obj_set_style_pad_row(col, 12, 0);
    lv_obj_set_flex_flow(col, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_scroll_dir(col, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(col, LV_SCROLLBAR_MODE_OFF);
    return col;
}

static void show_page(page_t id)
{
    for (int i = 0; i < 3; i++) {
        if (S.pages[i]) {
            lv_obj_set_hidden(S.pages[i], i != (int)id);
        }
    }
    S.page = id;
}

/* ------------------------------------------------------------------ main page */

static const char *signal_word(int rssi)
{
    if (rssi >= -55) return "strong";
    if (rssi >= -70) return "good";
    if (rssi >= -80) return "weak";
    return "very weak";
}

static void refresh_main(void)
{
    char buf[200];
    net_status_t st;
    net_status(&st);
    if (st.connected) {
        snprintf(buf, sizeof buf, LV_SYMBOL_WIFI "  %s", st.ssid);
        set_text(S.wifi_name, buf);
        snprintf(buf, sizeof buf, "Connected, %s signal (%d dBm)\nIP %s", signal_word(st.rssi),
                 st.rssi, st.ip);
    } else {
        set_text(S.wifi_name, LV_SYMBOL_WIFI "  Not connected");
        if (st.known == 0) {
            snprintf(buf, sizeof buf, "No network yet: tap Networks");
        } else {
            snprintf(buf, sizeof buf, "Trying \"%s\"...", st.ssid);
        }
    }
    set_text(S.wifi_detail, buf);
    bool can_forget = st.saved && st.ssid[0];
    if (lv_obj_is_hidden(S.forget_btn) == can_forget) {
        lv_obj_set_hidden(S.forget_btn, !can_forget);
    }

    char bat[64] = "Battery: unknown";
    if (s_have_power) {
        if (!s_power.battery_present) {
            snprintf(bat, sizeof bat, "Battery: none (USB power)");
        } else if (s_power.level_percent >= 0) {
            snprintf(bat, sizeof bat, "Battery: %d%%%s", s_power.level_percent,
                     s_power.charging ? ", charging" : (s_power.usb_power ? ", on USB" : ""));
        }
    }
    char core[64];
    if (!net_configured()) {
        snprintf(core, sizeof core, "Core: not configured");
    } else if (st.gateway_age_s < 0) {
        snprintf(core, sizeof core, "Core: no answer yet");
    } else if (st.gateway_age_s < 90) {
        snprintf(core, sizeof core, "Core: online");
    } else {
        snprintf(core, sizeof core, "Core: last answer %d min ago", st.gateway_age_s / 60);
    }
    const esp_app_desc_t *app = esp_app_get_description();
    int64_t up = esp_timer_get_time() / 1000000;
    snprintf(buf, sizeof buf,
             "%s\n%s\nFirmware %.16s (%.6s)\nUp %lldh %02lldm\nFree RAM %u KB + PSRAM %u KB", bat,
             core, app->version, app->date, up / 3600, (up / 60) % 60,
             (unsigned)(heap_caps_get_free_size(MALLOC_CAP_INTERNAL) / 1024),
             (unsigned)(heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / 1024));
    set_text(S.info, buf);
}

static void on_back_close(lv_event_t *e)
{
    (void)e;
    settings_close();
}

static void on_open_wifi(lv_event_t *e);

static void on_forget(lv_event_t *e)
{
    (void)e;
    net_status_t st;
    net_status(&st);
    if (st.saved && st.ssid[0]) {
        net_forget(st.ssid);
        refresh_main();
    }
}

static void on_brightness(lv_event_t *e)
{
    lv_obj_t *s = lv_event_get_target(e);
    lv_event_code_t code = lv_event_get_code(e);
    if (code == LV_EVENT_VALUE_CHANGED) {
        s_brightness = lv_slider_get_value(s);
        bsp_display_brightness_set(s_brightness);
        char buf[32];
        snprintf(buf, sizeof buf, "Brightness  %d%%", s_brightness);
        set_text(S.bright_label, buf);
    } else if (code == LV_EVENT_RELEASED) {
        save_brightness();
    }
}

static void on_volume(lv_event_t *e)
{
    lv_obj_t *s = lv_event_get_target(e);
    lv_event_code_t code = lv_event_get_code(e);
    if (code == LV_EVENT_VALUE_CHANGED) {
        char buf[32];
        snprintf(buf, sizeof buf, "Volume  %d%%", (int)lv_slider_get_value(s));
        set_text(S.vol_label, buf);
    } else if (code == LV_EVENT_RELEASED) {
        voice_set_volume(lv_slider_get_value(s));  // the voice task applies it and beeps
    }
}

static void build_main(void)
{
    lv_obj_t *col = page(PAGE_MAIN, "Settings", on_back_close, NULL);

    lv_obj_t *c = card(col);
    S.wifi_name = label(c, &lv_font_montserrat_20, C_TEXT, "");
    lv_obj_set_width(S.wifi_name, lv_pct(100));
    lv_label_set_long_mode(S.wifi_name, LV_LABEL_LONG_MODE_DOTS);
    S.wifi_detail = label(c, &lv_font_montserrat_14, C_DIM, "");
    lv_obj_t *row = lv_obj_create(c);
    lv_obj_remove_style_all(row);
    lv_obj_set_size(row, lv_pct(100), LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_style_pad_column(row, 10, 0);
    button(row, LV_SYMBOL_LIST "  Networks", on_open_wifi);
    S.forget_btn = button(row, "Forget", on_forget);

    c = card(col);
    char buf[32];
    snprintf(buf, sizeof buf, "Brightness  %d%%", s_brightness);
    S.bright_label = label(c, &lv_font_montserrat_20, C_TEXT, buf);
    slider(c, s_brightness, on_brightness);

    c = card(col);
    snprintf(buf, sizeof buf, "Volume  %d%%", voice_volume());
    S.vol_label = label(c, &lv_font_montserrat_20, C_TEXT, buf);
    slider(c, voice_volume(), on_volume);

    c = card(col);
    label(c, &lv_font_montserrat_20, C_TEXT, LV_SYMBOL_SETTINGS "  Device");
    S.info = label(c, &lv_font_montserrat_14, C_DIM, "");
    lv_obj_set_style_text_line_space(S.info, 6, 0);
}

/* ------------------------------------------------------------------ Wi-Fi page */

static void on_back_main(lv_event_t *e)
{
    (void)e;
    show_page(PAGE_MAIN);
    refresh_main();
}

static void start_scan(void)
{
    S.scan_wanted = true;
    S.scan_tries = 0;
    set_text(S.scan_status, "Looking for networks...");
    lv_obj_clean(S.list);
}

static void on_scan(lv_event_t *e)
{
    (void)e;
    start_scan();
}

static void on_open_wifi(lv_event_t *e)
{
    (void)e;
    show_page(PAGE_WIFI);
    start_scan();
}

static void open_password(const char *ssid);

static void on_network(lv_event_t *e)
{
    int i = (int)(intptr_t)lv_event_get_user_data(e);
    if (i < 0 || i >= S.ap_count) {
        return;
    }
    if (S.aps[i].secure) {
        open_password(S.aps[i].ssid);
    } else {
        strlcpy(S.join_ssid, S.aps[i].ssid, sizeof S.join_ssid);
        net_join(S.join_ssid, "");
        S.join_watch = true;
        set_text(S.scan_status, "Connecting...");
    }
}

static const char *bars(int rssi)
{
    if (rssi >= -55) return "||||";
    if (rssi >= -67) return "|||";
    if (rssi >= -78) return "||";
    return "|";
}

static void fill_list(void)
{
    lv_obj_clean(S.list);
    if (S.ap_count == 0) {
        set_text(S.scan_status, "No networks found (2.4 GHz only). Try again.");
        return;
    }
    set_text(S.scan_status, "Tap a network:");
    for (int i = 0; i < S.ap_count; i++) {
        char text[64];
        snprintf(text, sizeof text, LV_SYMBOL_WIFI "  %s   %s%s", S.aps[i].ssid, bars(S.aps[i].rssi),
                 S.aps[i].secure ? "  " LV_SYMBOL_EYE_CLOSE : "");
        lv_obj_t *b = lv_button_create(S.list);
        lv_obj_set_width(b, lv_pct(100));
        lv_obj_set_style_bg_color(b, lv_color_hex(C_CARD), 0);
        lv_obj_set_style_radius(b, 14, 0);
        lv_obj_set_style_shadow_width(b, 0, 0);
        lv_obj_set_style_pad_ver(b, 16, 0);
        lv_obj_set_style_pad_hor(b, 16, 0);
        lv_obj_t *l = label(b, &lv_font_montserrat_20, C_TEXT, text);
        lv_obj_set_width(l, lv_pct(100));
        lv_label_set_long_mode(l, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_add_event_cb(b, on_network, LV_EVENT_CLICKED, (void *)(intptr_t)i);
    }
}

static void build_wifi(void)
{
    lv_obj_t *col = page(PAGE_WIFI, "Wi-Fi", on_back_main, NULL);
    lv_obj_t *row = lv_obj_create(col);
    lv_obj_remove_style_all(row);
    lv_obj_set_size(row, lv_pct(100), LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(row, 14, 0);
    S.scan_btn = button(row, LV_SYMBOL_REFRESH, on_scan);
    S.scan_status = label(row, &lv_font_montserrat_14, C_DIM, "");
    lv_obj_set_flex_grow(S.scan_status, 1);
    lv_label_set_long_mode(S.scan_status, LV_LABEL_LONG_MODE_WRAP);

    S.list = lv_obj_create(col);  // a flex column of buttons; the page column scrolls
    lv_obj_remove_style_all(S.list);
    lv_obj_set_size(S.list, lv_pct(100), LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(S.list, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(S.list, 8, 0);
    lv_obj_set_scrollable(S.list, false);
}

static void tick_wifi(void)
{
    if (S.scan_wanted) {
        if (net_scan_start() == ESP_OK) {
            S.scan_wanted = false;
            S.scan_pending = true;
        } else if (++S.scan_tries > 10) {
            S.scan_wanted = false;
            set_text(S.scan_status, "The radio is busy. Try again.");
        }
        return;
    }
    if (S.scan_pending && !net_scan_busy()) {
        int n = net_scan_results(S.aps, MAX_LIST);
        if (n >= 0) {
            S.scan_pending = false;
            S.ap_count = n;
            fill_list();
        }
    }
}

/* ------------------------------------------------------------------ password page */

static void on_back_wifi(lv_event_t *e)
{
    (void)e;
    show_page(PAGE_WIFI);
}

static void on_show_password(lv_event_t *e)
{
    lv_obj_t *sw = lv_event_get_target(e);
    lv_textarea_set_password_mode(S.ta, !lv_obj_has_state(sw, LV_STATE_CHECKED));
}

static void on_keyboard(lv_event_t *e)
{
    lv_event_code_t code = lv_event_get_code(e);
    if (code == LV_EVENT_CANCEL) {
        show_page(PAGE_WIFI);
    } else if (code == LV_EVENT_READY) {
        const char *pass = lv_textarea_get_text(S.ta);
        if (strlen(pass) < MIN_PASSWORD) {
            set_text(S.pass_status, "Wi-Fi passwords have at least 8 characters.");
            return;
        }
        if (net_join(S.join_ssid, pass) == ESP_OK) {
            S.join_watch = true;
            set_text(S.pass_status, "Connecting...");
        }
    }
}

static void build_password(void)
{
    lv_obj_t *p_col = page(PAGE_PASSWORD, "", on_back_wifi, &S.pass_title);
    lv_obj_set_height(p_col, 150);
    lv_obj_set_scrollable(p_col, false);

    S.ta = lv_textarea_create(p_col);
    lv_obj_set_width(S.ta, lv_pct(100));
    lv_textarea_set_one_line(S.ta, true);
    lv_textarea_set_password_mode(S.ta, true);
    lv_textarea_set_max_length(S.ta, 63);
    lv_textarea_set_placeholder_text(S.ta, "Password");
    lv_obj_set_style_text_font(S.ta, &lv_font_montserrat_20, 0);
    lv_obj_set_style_bg_color(S.ta, lv_color_hex(C_CARD), 0);
    lv_obj_set_style_text_color(S.ta, lv_color_hex(C_TEXT), 0);
    lv_obj_set_style_border_color(S.ta, lv_color_hex(C_ACCENT), 0);

    lv_obj_t *row = lv_obj_create(p_col);
    lv_obj_remove_style_all(row);
    lv_obj_set_size(row, lv_pct(100), LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(row, 10, 0);
    lv_obj_t *sw = lv_switch_create(row);
    lv_obj_add_event_cb(sw, on_show_password, LV_EVENT_VALUE_CHANGED, NULL);
    label(row, &lv_font_montserrat_14, C_DIM, "Show");
    S.pass_status = label(row, &lv_font_montserrat_14, C_WARN, "");
    lv_obj_set_flex_grow(S.pass_status, 1);
    lv_label_set_long_mode(S.pass_status, LV_LABEL_LONG_MODE_WRAP);

    S.kb = lv_keyboard_create(S.pages[PAGE_PASSWORD]);
    lv_obj_set_size(S.kb, 480, 248);
    lv_obj_align(S.kb, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_text_font(S.kb, &lv_font_montserrat_20, 0);
    lv_obj_set_style_pad_bottom(S.kb, 14, 0);
    lv_keyboard_set_textarea(S.kb, S.ta);
    lv_obj_add_event_cb(S.kb, on_keyboard, LV_EVENT_ALL, NULL);
}

static void open_password(const char *ssid)
{
    strlcpy(S.join_ssid, ssid, sizeof S.join_ssid);
    set_text(S.pass_title, ssid);
    lv_textarea_set_text(S.ta, "");
    set_text(S.pass_status, "");
    show_page(PAGE_PASSWORD);
}

static void tick_join(void)
{
    if (!S.join_watch) {
        return;
    }
    net_join_t js = net_join_state();
    if (js == NET_JOIN_OK) {
        S.join_watch = false;
        net_join_clear();
        lv_textarea_set_text(S.ta, "");  // don't keep the password on screen
        show_page(PAGE_MAIN);
        refresh_main();
    } else if (js == NET_JOIN_FAILED) {
        S.join_watch = false;
        net_join_clear();
        lv_obj_t *status = S.page == PAGE_PASSWORD ? S.pass_status : S.scan_status;
        set_text(status, "Could not connect. Check the password and try again.");
    }
}

/* ------------------------------------------------------------------ open / close */

static void on_timer(lv_timer_t *t)
{
    (void)t;
    uint32_t idle = lv_display_get_inactive_time(NULL);
    if (idle < 1000) {
        face_poke();  // touching settings counts as company: no nap meanwhile
    }
    if (idle > CLOSE_AFTER_IDLE_MS && !S.join_watch && S.page != PAGE_PASSWORD) {
        settings_close();
        return;
    }
    tick_join();
    if (S.page == PAGE_WIFI) {
        tick_wifi();
    } else if (S.page == PAGE_MAIN) {
        refresh_main();
    }
}

bool settings_is_open(void)
{
    return S.scr != NULL;
}

void settings_open(void)
{
    if (S.scr) {
        return;
    }
    if (face_is_sleeping()) {
        voice_request_wake();
    }
    memset(&S, 0, sizeof S);
    S.face_scr = lv_screen_active();
    S.scr = lv_obj_create(NULL);
    lv_obj_remove_style_all(S.scr);
    lv_obj_set_style_bg_color(S.scr, lv_color_hex(C_BG), 0);
    lv_obj_set_style_bg_opa(S.scr, LV_OPA_COVER, 0);
    lv_obj_set_scrollable(S.scr, false);

    build_main();
    build_wifi();
    build_password();
    show_page(PAGE_MAIN);
    refresh_main();
    S.timer = lv_timer_create(on_timer, 500, NULL);
    lv_screen_load_anim(S.scr, LV_SCREEN_LOAD_ANIM_MOVE_LEFT, 220, 0, false);
    ESP_LOGI(TAG, "opened (internal RAM free %u)",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
}

void settings_close(void)
{
    if (!S.scr) {
        return;
    }
    if (S.timer) {
        lv_timer_delete(S.timer);
    }
    if (S.ta) {
        lv_textarea_set_text(S.ta, "");
    }
    lv_obj_t *face = S.face_scr;
    memset(&S, 0, sizeof S);
    lv_screen_load_anim(face, LV_SCREEN_LOAD_ANIM_MOVE_RIGHT, 220, 0, true);  // deletes settings
    face_poke();
    ESP_LOGI(TAG, "closed");
}
