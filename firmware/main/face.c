#include "face.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "lvgl.h"

/* Palette from avatar/v1/index.html */
#define C_BG 0x000000      // pure black: AMOLED pixels off (until the clock is known)
#define C_SHELL 0xE3DDCF
#define C_SHELL_DARK 0xB8B1A1
#define C_LEG 0x8A857A
#define C_LEG_BACK 0x5E5B54
#define C_VISOR 0x081013
#define C_VISOR_EDGE 0x2A3033
#define C_TEAL 0x4DF5D8
#define C_AMBER 0xFFB547
#define C_RED 0xFF6A55
#define C_COLLAR 0xE8604C
#define C_TAG 0xFFCF6B
#define C_PANEL 0x101516
#define C_HEART 0xFF5C8A

#define TICK_MS 33
#define N_SEGS 5
#define N_STARS 14
#define N_HEARTS 6
#define HEART_PX 28

/* One look = a target for each number. The timer eases toward it. */
typedef struct {
    float body_y;     // px, + is down (crouch)
    float lid;        // 0 open .. 1 closed (top lid)
    float cheek;      // 0 none .. 1 covers the eye from below (happy "∩" arc)
    float eye_scale;  // 1 = normal radius
    float eye_opa;    // 0..1
    float glow_speed; // eye glow "breathing", cycles per second
} face_pose_t;

static const face_pose_t POSES[] = {
    [FACE_IDLE] = {0, 0, 0, 1.0f, 1.0f, 0.25f},
    [FACE_CHARGING] = {14, 0.15f, 0.55f, 1.0f, 1.0f, 0.15f},
    [FACE_LOW_BATTERY] = {16, 0.45f, 0, 0.9f, 0.6f, 0.12f},
};

/* Sky by time of day (D39): gradient top/bottom, ground, and what shows up in it. */
typedef enum { SKY_UNKNOWN = -1, SKY_NIGHT, SKY_DAWN, SKY_DAY, SKY_DUSK } sky_t;
typedef struct {
    uint32_t top, bottom, ground;
} sky_colors_t;
static const sky_colors_t SKIES[] = {
    [SKY_NIGHT] = {0x02040C, 0x0B1636, 0x081410},
    [SKY_DAWN] = {0x1E1640, 0xE0826A, 0x2A3A2A},
    [SKY_DAY] = {0x1F6FC0, 0x8CCBF0, 0x3E8E4E},
    [SKY_DUSK] = {0x24184A, 0xF07850, 0x283A26},
};

static struct {
    /* The body only moves when the look changes (crouch). Moving all 480x480 every frame
       redraws the whole screen and, without tear protection, reads as trembling. Frequent
       motion stays in small areas: the head group, the eye, the ears, the chest. */
    lv_obj_t *scr;
    lv_obj_t *rig;
    lv_obj_t *head;
    lv_obj_t *visor, *eye, *eye_hi, *lid, *cheek;
    lv_obj_t *ears[2];
    lv_obj_t *segs[N_SEGS];
    lv_obj_t *icon;  // bolt / battery / z / ?
    face_state_t state;
    face_pose_t cur;
    float t;              // seconds since start
    float next_blink, blink_t;
    float look_x, look_y, look_tx, look_ty, next_glance;
    float pat_t;          // >0 while a pat reaction plays
    face_activity_t activity;
    float voice_level;
    int expression;       // 0 neutral, 1 happy, 2 curious, 3 calm, 4 tired
    bool sleeping;
    face_touch_cb_t on_touch;

    // sky
    sky_t sky;
    int hour, minute;
    bool time_known;
    lv_obj_t *ground, *orb, *stars[N_STARS], *clouds[2];
    float cloud_x[2];

    // touch gestures
    lv_point_t g_start, g_last;
    float g_path, last_tap_t, next_heart_t;
    bool g_pet_sent;
    const char *g_region;
    float trick_t;

    // hearts
    lv_image_dsc_t heart_img;
    lv_obj_t *hearts[N_HEARTS];
    float heart_t[N_HEARTS], heart_x0[N_HEARTS];

    // idle life
    float last_activity, next_idle_act;
    float yawn_t, stretch_t, sweep_t;

    // status panel and timer
    lv_obj_t *status, *st_time, *st_info, *st_timer;
    float status_until, status_y, next_status_refresh;
    int battery, timer_s;
    bool charging, wifi, alarm;
    lv_obj_t *chip;
} F;

static float frand(float a, float b)
{
    return a + (b - a) * (float)(esp_random() % 10000) / 10000.0f;
}

static lv_obj_t *box(lv_obj_t *parent, int x, int y, int w, int h, int radius, uint32_t color)
{
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_radius(o, radius, 0);
    lv_obj_set_style_bg_color(o, lv_color_hex(color), 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
    lv_obj_set_clickable(o, false);
    lv_obj_set_scrollable(o, false);
    return o;
}

static lv_obj_t *label(lv_obj_t *parent, const lv_font_t *font, uint32_t color)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, lv_color_hex(color), 0);
    lv_obj_set_clickable(l, false);
    lv_label_set_text(l, "");
    return l;
}

static float approach(float cur, float target, float rate)
{
    return cur + (target - cur) * rate;
}

static void show(lv_obj_t *o, bool visible)
{
    lv_obj_set_hidden(o, !visible);
}

static void poke(void)
{
    F.last_activity = F.t;
}

/* ------------------------------------------------------------------ perf */

/* Frames actually rendered and time spent rendering+flushing, logged every 5 s. */
static uint32_t s_frames, s_busy_ms, s_start_ms;

static void on_render_start(lv_event_t *e)
{
    (void)e;
    s_start_ms = lv_tick_get();
}

static void on_refr_ready(lv_event_t *e)
{
    (void)e;
    if (s_start_ms) {
        s_frames++;
        s_busy_ms += lv_tick_elaps(s_start_ms);
        s_start_ms = 0;
    }
}

static void perf_log(lv_timer_t *t)
{
    (void)t;
    // Integers only: this runs on the LVGL task, whose stack is small.
    ESP_LOGI("fido_face", "perf: %lu frames in 5 s, %lu ms avg per frame", (unsigned long)s_frames,
             (unsigned long)(s_frames ? s_busy_ms / s_frames : 0));
    s_frames = s_busy_ms = 0;
}

/* ------------------------------------------------------------------ hearts */

/* A pink heart drawn once at boot from the curve (x^2 + y^2 - 1)^3 - x^2 y^3 <= 0, with 3x3
   supersampling for smooth edges. ARGB8888 in PSRAM; every floating heart shares it. */
static void make_heart(void)
{
    uint8_t *px = heap_caps_malloc(HEART_PX * HEART_PX * 4, MALLOC_CAP_SPIRAM);
    if (!px) {
        return;
    }
    for (int y = 0; y < HEART_PX; y++) {
        for (int x = 0; x < HEART_PX; x++) {
            int inside = 0;
            for (int sy = 0; sy < 3; sy++) {
                for (int sx = 0; sx < 3; sx++) {
                    float fx = ((x + (sx + 0.5f) / 3) - HEART_PX / 2.0f) / (HEART_PX / 2.6f);
                    float fy = (HEART_PX / 2.0f - (y + (sy + 0.5f) / 3)) / (HEART_PX / 2.6f) + 0.2f;
                    float a = fx * fx + fy * fy - 1;
                    inside += (a * a * a - fx * fx * fy * fy * fy) <= 0;
                }
            }
            uint8_t *p = px + 4 * (y * HEART_PX + x);
            p[0] = C_HEART & 0xFF;          // blue
            p[1] = (C_HEART >> 8) & 0xFF;   // green
            p[2] = (C_HEART >> 16) & 0xFF;  // red
            p[3] = (uint8_t)(inside * 255 / 9);
        }
    }
    F.heart_img.header.magic = LV_IMAGE_HEADER_MAGIC;
    F.heart_img.header.cf = LV_COLOR_FORMAT_ARGB8888;
    F.heart_img.header.w = HEART_PX;
    F.heart_img.header.h = HEART_PX;
    F.heart_img.header.stride = HEART_PX * 4;
    F.heart_img.data_size = HEART_PX * HEART_PX * 4;
    F.heart_img.data = px;
}

static void spawn_heart(void)
{
    if (!F.heart_img.data) {
        return;
    }
    for (int i = 0; i < N_HEARTS; i++) {
        if (F.heart_t[i] <= 0) {
            F.heart_t[i] = 1.4f;
            F.heart_x0[i] = 240 + frand(-90, 90);
            lv_obj_set_pos(F.hearts[i], (int32_t)F.heart_x0[i], 120);
            show(F.hearts[i], true);
            return;
        }
    }
}

static void tick_hearts(float dt)
{
    for (int i = 0; i < N_HEARTS; i++) {
        if (F.heart_t[i] <= 0) {
            continue;
        }
        F.heart_t[i] -= dt;
        if (F.heart_t[i] <= 0) {
            show(F.hearts[i], false);
            continue;
        }
        float p = 1 - F.heart_t[i] / 1.4f;  // 0 -> 1
        lv_obj_set_pos(F.hearts[i], (int32_t)(F.heart_x0[i] + 8 * sinf(p * 9 + i)),
                       (int32_t)(120 - 110 * p));
        lv_obj_set_style_image_opa(F.hearts[i], (lv_opa_t)(255 * (1 - p * p)), 0);
    }
}

/* ------------------------------------------------------------------ sky */

static sky_t sky_for(int hour)
{
    if (hour >= 5 && hour < 7) return SKY_DAWN;
    if (hour >= 7 && hour < 17) return SKY_DAY;
    if (hour >= 17 && hour < 19) return SKY_DUSK;
    return SKY_NIGHT;
}

static bool is_night_hour(int hour)
{
    return hour >= 22 || hour < 6;
}

static void apply_sky(void)
{
    sky_t s = F.sky;
    if (s == SKY_UNKNOWN) {
        lv_obj_set_style_bg_color(F.scr, lv_color_hex(C_BG), 0);
        lv_obj_set_style_bg_grad_dir(F.scr, LV_GRAD_DIR_NONE, 0);
        show(F.ground, false);
        show(F.orb, false);
        for (int i = 0; i < N_STARS; i++) show(F.stars[i], false);
        for (int i = 0; i < 2; i++) show(F.clouds[i], false);
        return;
    }
    const sky_colors_t *c = &SKIES[s];
    lv_obj_set_style_bg_color(F.scr, lv_color_hex(c->top), 0);
    lv_obj_set_style_bg_grad_color(F.scr, lv_color_hex(c->bottom), 0);
    lv_obj_set_style_bg_grad_dir(F.scr, LV_GRAD_DIR_VER, 0);
    lv_obj_set_style_bg_color(F.ground, lv_color_hex(c->ground), 0);
    show(F.ground, true);
    for (int i = 0; i < N_STARS; i++) show(F.stars[i], s != SKY_DAY);
    for (int i = 0; i < 2; i++) show(F.clouds[i], s == SKY_DAY || s == SKY_DAWN);
}

/* Sun from 6:00 to 18:00, moon the rest of the time, along an arc behind FIDO. */
static void place_orb(void)
{
    if (!F.time_known) {
        return;
    }
    int mins = F.hour * 60 + F.minute;
    bool sun = mins >= 360 && mins < 1080;
    float f = sun ? (mins - 360) / 720.0f : ((mins - 1080 + 1440) % 1440) / 720.0f;
    int r = sun ? 26 : 22;
    int x = (int)(36 + f * 408) - r;
    int y = (int)(170 - sinf((float)M_PI * f) * 130) - r;
    uint32_t color = sun ? 0xFFD45C : 0xF2EBD0;
    lv_obj_set_pos(F.orb, x, y);
    lv_obj_set_size(F.orb, 2 * r, 2 * r);
    lv_obj_set_style_bg_color(F.orb, lv_color_hex(color), 0);
    lv_obj_set_style_shadow_color(F.orb, lv_color_hex(sun ? C_AMBER : 0xBFD4FF), 0);
    lv_obj_set_style_shadow_width(F.orb, sun ? 40 : 24, 0);
    lv_obj_set_style_shadow_opa(F.orb, sun ? LV_OPA_70 : LV_OPA_40, 0);
    show(F.orb, true);
}

static void tick_sky(float dt)
{
    if (F.sky == SKY_UNKNOWN) {
        return;
    }
    if (F.sky != SKY_DAY) {  // slow twinkle (tiny areas to redraw)
        for (int i = 0; i < N_STARS; i++) {
            float tw = 0.55f + 0.45f * sinf(F.t * (0.7f + 0.13f * i) + i * 1.7f);
            float base = F.sky == SKY_NIGHT ? 1.0f : 0.35f;
            lv_obj_set_style_bg_opa(F.stars[i], (lv_opa_t)(230 * tw * base), 0);
        }
    }
    if (F.sky == SKY_DAY || F.sky == SKY_DAWN) {  // clouds drift ~5 px/s and wrap around
        for (int i = 0; i < 2; i++) {
            F.cloud_x[i] += dt * (4.0f + 2.0f * i);
            if (F.cloud_x[i] > 500) F.cloud_x[i] = -130;
            lv_obj_set_x(F.clouds[i], (int32_t)F.cloud_x[i]);
        }
    }
}

/* ------------------------------------------------------------------ status panel and timer */

static void fmt_mmss(char *out, size_t cap, int s)
{
    if (s >= 3600) {
        snprintf(out, cap, "%d:%02d:%02d", s / 3600, (s / 60) % 60, s % 60);
    } else {
        snprintf(out, cap, "%d:%02d", s / 60, s % 60);
    }
}

static const char *battery_symbol(int level)
{
    if (level < 0) return LV_SYMBOL_BATTERY_EMPTY;
    if (level > 80) return LV_SYMBOL_BATTERY_FULL;
    if (level > 55) return LV_SYMBOL_BATTERY_3;
    if (level > 30) return LV_SYMBOL_BATTERY_2;
    if (level > 10) return LV_SYMBOL_BATTERY_1;
    return LV_SYMBOL_BATTERY_EMPTY;
}

static void refresh_status(void)
{
    if (F.time_known) {
        lv_label_set_text_fmt(F.st_time, "%02d:%02d", F.hour, F.minute);
    } else {
        lv_label_set_text(F.st_time, "--:--");
    }
    char bat[16];
    if (F.battery >= 0) {
        snprintf(bat, sizeof bat, "%d%%", F.battery);
    } else {
        snprintf(bat, sizeof bat, "?");
    }
    lv_label_set_text_fmt(F.st_info, "%s %s%s     %s", battery_symbol(F.battery), bat,
                          F.charging ? " " LV_SYMBOL_CHARGE : "",
                          F.wifi ? LV_SYMBOL_WIFI : LV_SYMBOL_CLOSE);
    if (F.timer_s >= 0) {
        char mmss[16];
        fmt_mmss(mmss, sizeof mmss, F.timer_s);
        lv_label_set_text_fmt(F.st_timer, LV_SYMBOL_BELL " %s", mmss);
    } else {
        lv_label_set_text(F.st_timer, "");
    }
}

static void open_status(void)
{
    refresh_status();
    show(F.status, true);
    F.status_until = F.t + 6.0f;
}

static void tick_status(void)
{
    bool open = F.t < F.status_until;
    float target = open ? 24 : -230;
    if (!open && F.status_y <= -229) {
        show(F.status, false);
        return;
    }
    F.status_y = approach(F.status_y, target, 0.25f);
    lv_obj_set_y(F.status, (int32_t)F.status_y);
    if (open && F.t >= F.next_status_refresh) {
        refresh_status();
        F.next_status_refresh = F.t + 1.0f;
    }
}

/* ------------------------------------------------------------------ touch */

static const char *region_at(const lv_point_t *p)
{
    int dy = (int)F.cur.body_y;
    if (p->x >= 155 && p->x <= 325 && p->y >= 98 + dy && p->y <= 196 + dy) return "eye";
    if (p->x >= 128 && p->x <= 352 && p->y >= 22 + dy && p->y <= 220 + dy) return "head";
    if (p->x >= 132 && p->x <= 348 && p->y > 220 + dy && p->y <= 356 + dy) return "body";
    return "screen";
}

static void look_at(const lv_point_t *p)
{
    F.look_tx = fmaxf(-14, fminf(14, (p->x - 240) / 12.0f));
    F.look_ty = fmaxf(-8, fminf(8, (p->y - 147) / 16.0f));
    F.next_glance = F.t + 1.5f;
}

static void notify(const char *region, const char *gesture)
{
    if (F.on_touch) {
        F.on_touch(region, gesture);
    }
}

static void on_press(lv_event_t *e)
{
    (void)e;
    lv_point_t p;
    lv_indev_get_point(lv_indev_active(), &p);
    F.g_start = F.g_last = p;
    F.g_path = 0;
    F.g_pet_sent = false;
    F.g_region = region_at(&p);
    poke();
    look_at(&p);
}

static void on_pressing(lv_event_t *e)
{
    (void)e;
    lv_point_t p;
    lv_indev_get_point(lv_indev_active(), &p);
    F.g_path += fabsf((float)(p.x - F.g_last.x)) + fabsf((float)(p.y - F.g_last.y));
    F.g_last = p;
    poke();
    bool on_head = strcmp(F.g_region, "head") == 0 || strcmp(F.g_region, "eye") == 0;
    // A stroke back and forth on the head is petting: happy squint, ears back, hearts.
    if (on_head && F.g_path > 140 && abs(p.y - F.g_start.y) < 120) {
        F.pat_t = 1.5f;
        look_at(&p);
        if (F.t >= F.next_heart_t) {
            spawn_heart();
            F.next_heart_t = F.t + 0.35f;
        }
        if (!F.g_pet_sent) {
            F.g_pet_sent = true;
            notify("head", "pet");
        }
    }
}

static void on_release(lv_event_t *e)
{
    (void)e;
    int dx = F.g_last.x - F.g_start.x, dy = F.g_last.y - F.g_start.y;
    if (F.g_pet_sent) {
        return;
    }
    if (dy > 110 && abs(dx) < 100) {
        open_status();
        notify("screen", "swipe_down");
    } else if (dy < -110 && abs(dx) < 100) {
        F.status_until = 0;
        notify("screen", "swipe_up");
    } else if (F.g_path < 30) {
        if (F.t - F.last_tap_t < 0.4f) {
            F.last_tap_t = -10;
            F.trick_t = 1.6f;  // double tap: a happy double hop with wiggling ears
            spawn_heart();
            spawn_heart();
            notify(F.g_region, "double_tap");
            return;
        }
        F.last_tap_t = F.t;
        if (F.t < F.status_until) {
            F.status_until = 0;  // a tap closes the panel
        } else if (strcmp(F.g_region, "eye") == 0) {
            F.blink_t = 0.26f;  // poke in the eye: it blinks
        } else if (strcmp(F.g_region, "head") == 0) {
            F.pat_t = 0.8f;
        } else if (strcmp(F.g_region, "body") == 0) {
            F.pat_t = 0.5f;
        }
        notify(F.g_region, "tap");
    }
}

/* ------------------------------------------------------------------ idle life */

static void tick_idle(float dt, bool asleep)
{
    float idle = F.t - F.last_activity;
    if (F.yawn_t > 0) F.yawn_t -= dt;
    if (F.stretch_t > 0) F.stretch_t -= dt;
    if (F.sweep_t > 0) F.sweep_t -= dt;
    if (asleep || F.activity != FACE_ACTIVITY_NONE || F.state != FACE_IDLE || idle < 45 ||
        F.t < F.next_idle_act) {
        return;
    }
    // Alone for a while: now and then a yawn, a stretch, or a slow look around the room.
    int pick = (int)(esp_random() % 10);
    bool night = F.time_known && is_night_hour(F.hour);
    if (pick < (night ? 6 : 4)) {
        F.yawn_t = 2.2f;
    } else if (pick < 6) {
        F.stretch_t = 2.0f;
    } else {
        F.sweep_t = 2.4f;
    }
    F.next_idle_act = F.t + frand(25, 60);
}

/* ------------------------------------------------------------------ animation */

static void tick(lv_timer_t *timer)
{
    (void)timer;
    const float dt = TICK_MS / 1000.0f;
    F.t += dt;
    bool asleep = F.sleeping && F.activity == FACE_ACTIVITY_NONE;
    tick_idle(dt, asleep);

    face_pose_t target = POSES[F.state];
    if (F.state == FACE_IDLE) {  // the Core's expression modulates idle only (D25)
        switch (F.expression) {
        case 1: target.cheek = 0.35f; break;
        case 2: target.eye_scale = 1.1f; break;
        case 3: target.lid = 0.15f; target.glow_speed = 0.15f; break;
        case 4: target.lid = 0.35f; target.eye_opa = 0.8f; break;
        default: break;
        }
        if (F.time_known && is_night_hour(F.hour)) {
            target.lid = fmaxf(target.lid, 0.2f);  // a little sleepy late at night
        }
    }
    switch (F.activity) {
    case FACE_LISTENING:
        target.eye_scale = 1.15f; target.lid = 0; target.cheek = 0;
        F.look_tx = F.look_ty = 0;
        break;
    case FACE_THINKING:
        target.eye_scale = 0.75f; target.lid = 0.1f;
        F.look_tx = 10 * cosf(F.t * 4); F.look_ty = 5 * sinf(F.t * 4);
        break;
    case FACE_SPEAKING:
        target.eye_scale = 1.0f + 0.3f * F.voice_level; target.lid = 0;
        break;
    case FACE_CONFUSED:
        target.eye_scale = 0.85f; target.lid = 0.25f;
        F.look_tx = 14; F.look_ty = -4;
        break;
    default:
        break;
    }
    if (asleep) {
        target.lid = 0.9f; target.cheek = 0; target.eye_opa = 0.45f; target.glow_speed = 0.08f;
        F.look_tx = 0; F.look_ty = 6;
    }
    if (F.yawn_t > 0) {  // eye squeezes shut and opens wide, ears droop
        float a = sinf((float)M_PI * (1 - F.yawn_t / 2.2f));
        target.lid = fmaxf(target.lid, 0.65f * a);
        target.cheek = fmaxf(target.cheek, 0.4f * a);
    }
    if (F.stretch_t > 0) {
        target.body_y += 12 * sinf((float)M_PI * (1 - F.stretch_t / 2.0f));
    }
    if (F.sweep_t > 0) {
        F.look_tx = 20 * cosf((float)M_PI * F.sweep_t / 2.4f);
        F.look_ty = -3;
    }
    if (F.pat_t > 0) {
        F.pat_t -= dt;
        target.cheek = fmaxf(target.cheek, 0.55f);
        target.lid = fminf(target.lid, 0.1f);
    }
    if (F.trick_t > 0) {
        F.trick_t -= dt;
        target.cheek = 0.8f;
        target.lid = 0;
    }
    if (F.alarm) {
        target.eye_scale = 1.25f; target.lid = 0; target.cheek = 0; target.eye_opa = 1;
        F.look_tx = 0; F.look_ty = -4;
    }

    F.cur.body_y = approach(F.cur.body_y, target.body_y, 0.12f);
    F.cur.lid = approach(F.cur.lid, target.lid, 0.2f);
    F.cur.cheek = approach(F.cur.cheek, target.cheek, 0.2f);
    F.cur.eye_scale = approach(F.cur.eye_scale, target.eye_scale, 0.15f);
    F.cur.eye_opa = approach(F.cur.eye_opa, target.eye_opa, 0.1f);
    F.cur.glow_speed = approach(F.cur.glow_speed, target.glow_speed, 0.1f);

    // Body: only the eased crouch, so it settles and then stays still.
    lv_obj_set_y(F.rig, (int32_t)lroundf(F.cur.body_y));

    // Head hops while patted, higher for a trick (small area to redraw).
    float hop = 0;
    if (F.trick_t > 0) {
        hop = -fabsf(sinf(F.t * 2 * (float)M_PI * 1.25f)) * 16;
    } else if (F.pat_t > 0) {
        hop = -fabsf(sinf(F.t * 2 * (float)M_PI * 2.5f)) * 8;
    } else if (F.alarm) {
        hop = -fabsf(sinf(F.t * 2 * (float)M_PI * 3.0f)) * 6;
    }
    lv_obj_set_y(F.head, (int32_t)(14 + hop));

    // Blinks: quick close/open every few seconds.
    float blink = 0;
    if (F.t >= F.next_blink && !asleep) {
        F.blink_t = 0.26f;
        F.next_blink = F.t + frand(2.5f, 6.0f);
    }
    if (F.blink_t > 0) {
        F.blink_t -= dt;
        blink = sinf((1 - F.blink_t / 0.26f) * (float)M_PI);
    }

    // Glances.
    if (F.state == FACE_IDLE && F.activity == FACE_ACTIVITY_NONE && F.t >= F.next_glance &&
        F.sweep_t <= 0) {
        bool center = (esp_random() % 3) == 0;
        F.look_tx = center ? 0 : frand(-20, 20);
        F.look_ty = center ? 0 : frand(-8, 8);
        F.next_glance = F.t + frand(1.5f, 4.0f);
    }
    F.look_x = approach(F.look_x, F.look_tx, 0.18f);
    F.look_y = approach(F.look_y, F.look_ty, 0.18f);

    // Eye: circle of radius 28 at visor center (85, 49), scaled and offset by the glance.
    int r = (int)(28 * F.cur.eye_scale);
    int cx = 85 + (int)F.look_x, cy = 49 + (int)F.look_y;
    lv_obj_set_pos(F.eye, cx - r, cy - r);
    lv_obj_set_size(F.eye, 2 * r, 2 * r);
    lv_obj_set_style_bg_opa(F.eye, (lv_opa_t)(255 * F.cur.eye_opa), 0);
    // "Breathing" is the eye glow pulsing slowly, not the body moving.
    float breath = 0.5f + 0.5f * sinf(F.t * 2 * (float)M_PI * F.cur.glow_speed);
    lv_obj_set_style_shadow_opa(F.eye, (lv_opa_t)((110 + 130 * breath) * F.cur.eye_opa), 0);
    lv_obj_set_style_shadow_spread(F.eye, (int32_t)(2 + 4 * breath), 0);
    lv_obj_set_pos(F.eye_hi, cx + r / 3, cy - r / 2);

    // Lid comes down from the top; cheek comes up from below (∩ eye when happy).
    float lid = fminf(1.0f, F.cur.lid + blink * (1 - F.cur.lid));
    lv_obj_set_height(F.lid, (int32_t)(lid * (cy + r + 2)));
    lv_obj_set_y(F.cheek, (int32_t)(cy + r - F.cur.cheek * r * 1.2f));

    // Ears: each twitches on its own rhythm; flat while patted or yawning; up when listening.
    for (int i = 0; i < 2; i++) {
        float y = 8;
        if (F.activity == FACE_LISTENING || F.alarm) {
            y -= 12;
        } else if (F.trick_t > 0) {
            y -= (fmodf(F.t * 6 + i, 2.0f) < 1.0f) ? 14 : 0;  // alternate wiggle
        } else if (asleep || F.pat_t > 0 || F.yawn_t > 0 || F.state == FACE_LOW_BATTERY) {
            y += 12;
        } else if (fmodf(F.t + i * 3.1f, i ? 8.3f : 6.7f) < 0.35f) {
            y -= 10;
        }
        lv_obj_set_y(F.ears[i], (int32_t)y);
    }

    // Chest panel: idle scan, charging fill, low-battery blink, alarm flash.
    for (int i = 0; i < N_SEGS; i++) {
        uint32_t color = C_TEAL;
        lv_opa_t opa = LV_OPA_20;
        if (F.alarm) {
            color = C_AMBER;
            opa = fmodf(F.t * 4, 2.0f) < 1.0f ? LV_OPA_COVER : LV_OPA_20;
        } else if (asleep) {
            opa = 0;  // dark chest while sleeping
        } else if (F.activity == FACE_LISTENING) {
            opa = LV_OPA_COVER;
        } else if (F.activity == FACE_THINKING) {
            float d = fabsf(fmodf(F.t * 5.0f, N_SEGS + 2) - 1 - i);
            opa = d < 1 ? (lv_opa_t)(LV_OPA_20 + (1 - d) * 200) : LV_OPA_20;
        } else if (F.activity == FACE_SPEAKING) {
            opa = i < (int)(F.voice_level * 2.5f * N_SEGS + 0.5f) ? LV_OPA_COVER : LV_OPA_20;
        } else if (F.state == FACE_IDLE) {
            float d = fabsf(fmodf(F.t * 1.2f, N_SEGS + 2) - 1 - i);
            opa = d < 1 ? (lv_opa_t)(LV_OPA_20 + (1 - d) * 200) : LV_OPA_20;
        } else if (F.state == FACE_CHARGING) {
            color = C_AMBER;
            int lit = (int)fmodf(F.t * 1.5f, N_SEGS + 1);
            opa = i < lit ? LV_OPA_COVER : LV_OPA_20;
        } else {
            color = C_RED;
            opa = (i == 0 && fmodf(F.t, 1.0f) < 0.5f) ? LV_OPA_COVER : (i == 0 ? LV_OPA_30 : 0);
        }
        lv_obj_set_style_bg_color(F.segs[i], lv_color_hex(color), 0);
        lv_obj_set_style_bg_opa(F.segs[i], opa, 0);
    }

    // Timer chip blinks while the alarm rings.
    if (F.alarm) {
        lv_obj_set_style_text_opa(F.chip, fmodf(F.t * 3, 2.0f) < 1.0f ? LV_OPA_COVER : LV_OPA_30,
                                  0);
    }

    tick_sky(dt);
    tick_hearts(dt);
    tick_status();
}

/* ------------------------------------------------------------------ build */

static void build_sky(lv_obj_t *scr)
{
    F.ground = box(scr, -20, 396, 520, 120, 60, SKIES[SKY_NIGHT].ground);
    F.orb = box(scr, 0, 0, 52, 52, LV_RADIUS_CIRCLE, 0xFFD45C);
    for (int i = 0; i < N_STARS; i++) {
        // Fixed, spread-out positions in the upper sky (pseudo-random but stable).
        int x = 18 + (i * 157) % 444, y = 14 + (i * 89) % 250;
        int size = 2 + (i % 3);
        F.stars[i] = box(scr, x, y, size, size, LV_RADIUS_CIRCLE, 0xFFFFFF);
    }
    for (int i = 0; i < 2; i++) {
        F.cloud_x[i] = i ? 330 : 20;
        F.clouds[i] = box(scr, (int)F.cloud_x[i], i ? 250 : 58, i ? 110 : 130, 30, 15, 0xFFFFFF);
        lv_obj_set_style_bg_opa(F.clouds[i], LV_OPA_60, 0);
    }
    F.sky = SKY_UNKNOWN;
    apply_sky();
}

static void build_overlays(lv_obj_t *scr)
{
    make_heart();
    for (int i = 0; i < N_HEARTS; i++) {
        F.hearts[i] = lv_image_create(scr);
        if (F.heart_img.data) {
            lv_image_set_src(F.hearts[i], &F.heart_img);
        }
        lv_obj_set_clickable(F.hearts[i], false);
        show(F.hearts[i], false);
    }

    // Timer chip (top right).
    F.chip = label(scr, &lv_font_montserrat_28, C_AMBER);
    lv_obj_align(F.chip, LV_ALIGN_TOP_RIGHT, -40, 40);
    F.timer_s = -1;

    // Status panel: slides down from the top on a swipe.
    F.status = box(scr, 60, -230, 360, 200, 28, 0x0C1416);
    lv_obj_set_style_bg_opa(F.status, LV_OPA_90, 0);
    lv_obj_set_style_border_color(F.status, lv_color_hex(C_TEAL), 0);
    lv_obj_set_style_border_width(F.status, 2, 0);
    lv_obj_set_style_border_opa(F.status, LV_OPA_50, 0);
    F.st_time = label(F.status, &lv_font_montserrat_48, 0xFFFFFF);
    lv_obj_align(F.st_time, LV_ALIGN_TOP_MID, 0, 18);
    F.st_info = label(F.status, &lv_font_montserrat_28, C_TEAL);
    lv_obj_align(F.st_info, LV_ALIGN_TOP_MID, 0, 92);
    F.st_timer = label(F.status, &lv_font_montserrat_28, C_AMBER);
    lv_obj_align(F.st_timer, LV_ALIGN_TOP_MID, 0, 140);
    F.status_y = -230;
    F.battery = -1;
    show(F.status, false);
}

void face_create(face_touch_cb_t on_touch)
{
    F.on_touch = on_touch;
    F.cur = POSES[FACE_IDLE];
    F.next_blink = 2.0f;
    F.next_glance = 3.0f;
    F.next_idle_act = 60.0f;
    F.last_tap_t = -10;

    lv_obj_t *scr = lv_screen_active();
    F.scr = scr;
    lv_obj_set_style_bg_color(scr, lv_color_hex(C_BG), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_set_scrollable(scr, false);
    lv_obj_add_event_cb(scr, on_press, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(scr, on_pressing, LV_EVENT_PRESSING, NULL);
    lv_obj_add_event_cb(scr, on_release, LV_EVENT_RELEASED, NULL);

    build_sky(scr);  // behind FIDO

    F.rig = lv_obj_create(scr);
    lv_obj_remove_style_all(F.rig);
    lv_obj_set_size(F.rig, 480, 480);
    lv_obj_set_clickable(F.rig, false);
    lv_obj_set_scrollable(F.rig, false);

    // Legs: back pair darker, peeking out; front pair lighter.
    box(F.rig, 120, 300, 34, 110, 15, C_LEG_BACK);
    box(F.rig, 326, 300, 34, 110, 15, C_LEG_BACK);
    box(F.rig, 160, 320, 40, 90, 17, C_LEG);
    box(F.rig, 280, 320, 40, 90, 17, C_LEG);

    // Body and chest status panel.
    box(F.rig, 132, 222, 216, 134, 46, C_SHELL_DARK);
    lv_obj_t *panel = box(F.rig, 190, 282, 100, 36, 12, C_PANEL);
    for (int i = 0; i < N_SEGS; i++) {
        F.segs[i] = box(panel, 8 + i * 18, 11, 12, 14, 3, C_TEAL);
    }

    // Collar and "F" tag.
    box(F.rig, 196, 212, 88, 20, 10, C_COLLAR);
    lv_obj_t *tag = box(F.rig, 231, 229, 18, 18, 9, C_TAG);
    lv_obj_t *f = lv_label_create(tag);
    lv_label_set_text(f, "F");
    lv_obj_set_style_text_color(f, lv_color_hex(0x7A5410), 0);
    lv_obj_center(f);

    // Head group at (120, 14): ears (amber tips), shell, visor. It moves as one small area.
    F.head = lv_obj_create(F.rig);
    lv_obj_remove_style_all(F.head);
    lv_obj_set_pos(F.head, 120, 14);
    lv_obj_set_size(F.head, 240, 210);
    lv_obj_set_clickable(F.head, false);
    lv_obj_set_scrollable(F.head, false);
    F.ears[0] = box(F.head, 20, 8, 32, 72, 16, C_SHELL);
    F.ears[1] = box(F.head, 188, 8, 32, 72, 16, C_SHELL);
    for (int i = 0; i < 2; i++) {
        box(F.ears[i], 8, 6, 16, 12, 6, C_AMBER);
    }
    box(F.head, 8, 56, 224, 150, 58, C_SHELL);

    // Visor: children are clipped to its rounded shape.
    F.visor = box(F.head, 35, 84, 170, 98, 44, C_VISOR);
    lv_obj_set_style_border_color(F.visor, lv_color_hex(C_VISOR_EDGE), 0);
    lv_obj_set_style_border_width(F.visor, 4, 0);
    lv_obj_set_style_clip_corner(F.visor, true, 0);

    F.eye = box(F.visor, 57, 21, 56, 56, LV_RADIUS_CIRCLE, C_TEAL);
    lv_obj_set_style_shadow_color(F.eye, lv_color_hex(C_TEAL), 0);
    lv_obj_set_style_shadow_width(F.eye, 24, 0);
    F.eye_hi = box(F.visor, 96, 28, 12, 12, LV_RADIUS_CIRCLE, 0xFFFFFF);
    lv_obj_set_style_bg_opa(F.eye_hi, LV_OPA_80, 0);
    F.cheek = box(F.visor, 35, 120, 100, 100, LV_RADIUS_CIRCLE, C_VISOR);
    F.lid = box(F.visor, 0, 0, 170, 0, 0, C_VISOR);

    // Status icon above the head (hidden in idle).
    F.icon = lv_label_create(scr);
    lv_obj_set_style_text_font(F.icon, &lv_font_montserrat_28, 0);
    lv_obj_align(F.icon, LV_ALIGN_TOP_MID, 0, 6);
    lv_obj_set_clickable(F.icon, false);
    lv_label_set_text(F.icon, "");

    build_overlays(scr);  // hearts, timer chip, status panel: in front of FIDO

    lv_timer_create(tick, TICK_MS, NULL);

    lv_display_t *disp = lv_display_get_default();
    lv_display_add_event_cb(disp, on_render_start, LV_EVENT_RENDER_START, NULL);
    lv_display_add_event_cb(disp, on_refr_ready, LV_EVENT_REFR_READY, NULL);
    lv_timer_create(perf_log, 5000, NULL);
}

void face_set_state(face_state_t state)
{
    F.state = state;
    switch (state) {
    case FACE_CHARGING:
        lv_label_set_text(F.icon, LV_SYMBOL_CHARGE);
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_AMBER), 0);
        lv_obj_set_style_bg_color(F.eye, lv_color_hex(C_TEAL), 0);
        break;
    case FACE_LOW_BATTERY:
        lv_label_set_text(F.icon, LV_SYMBOL_BATTERY_1);
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_RED), 0);
        lv_obj_set_style_bg_color(F.eye, lv_color_hex(C_AMBER), 0);
        lv_obj_set_style_shadow_color(F.eye, lv_color_hex(C_AMBER), 0);
        return;
    default:
        lv_label_set_text(F.icon, F.sleeping ? "z" : "");
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_TEAL), 0);
        lv_obj_set_style_bg_color(F.eye, lv_color_hex(C_TEAL), 0);
        break;
    }
    lv_obj_set_style_shadow_color(F.eye, lv_color_hex(C_TEAL), 0);
}

void face_set_activity(face_activity_t activity)
{
    F.activity = activity;
    F.voice_level = 0;
    poke();
    if (activity == FACE_CONFUSED) {
        lv_label_set_text(F.icon, "?");
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_AMBER), 0);
    } else {
        face_set_state(F.state);  // restore the power icon (or none)
    }
}

void face_set_voice_level(float level)
{
    F.voice_level = level < 0 ? 0 : (level > 1 ? 1 : level);
}

void face_set_expression(const char *expression)
{
    static const char *NAMES[] = {"neutral", "happy", "curious", "calm", "tired"};
    F.expression = 0;
    for (int i = 0; expression && i < 5; i++) {
        if (strcmp(expression, NAMES[i]) == 0) {
            F.expression = i;
        }
    }
}

void face_set_sleeping(bool sleeping)
{
    F.sleeping = sleeping;
    poke();
    face_set_state(F.state);  // power icon wins; otherwise "z" while sleeping
}

bool face_is_sleeping(void)
{
    return F.sleeping;
}

void face_set_time(int hour, int minute)
{
    bool first = !F.time_known;
    F.hour = hour;
    F.minute = minute;
    F.time_known = true;
    sky_t s = sky_for(hour);
    if (first || s != F.sky) {
        F.sky = s;
        apply_sky();
    }
    place_orb();
}

void face_set_battery(int level, bool charging)
{
    F.battery = level;
    F.charging = charging;
}

void face_set_wifi(bool connected)
{
    F.wifi = connected;
}

void face_set_timer(int remaining_s)
{
    F.timer_s = remaining_s;
    if (remaining_s < 0) {
        lv_label_set_text(F.chip, "");
        return;
    }
    char mmss[16];
    fmt_mmss(mmss, sizeof mmss, remaining_s);
    lv_label_set_text_fmt(F.chip, LV_SYMBOL_BELL " %s", mmss);
}

void face_set_alarm(bool ringing)
{
    F.alarm = ringing;
    poke();
    if (!ringing) {
        lv_obj_set_style_text_opa(F.chip, LV_OPA_COVER, 0);
    }
}

float face_idle_seconds(void)
{
    return F.t - F.last_activity;
}
