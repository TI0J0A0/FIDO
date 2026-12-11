#include "face.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "lvgl.h"
#include "sdkconfig.h"

#define TAG "fido_face"

/* Palette 2.0 (docs/VISUAL_DESIGN_2.md). v1 values: avatar/v1/index.html. */
#define C_BG 0x000000      // pure black: AMOLED pixels off (until the clock is known)
#define C_SHELL 0xE6E0D2   // matte beige head and ears
#define C_BODY 0xCFC7B6    // body, a step darker
#define C_SEAM 0xD3CBBA    // forehead seam
#define C_DETAIL 0xB9B1A0  // vents and bolts
#define C_LEG 0x8A857A
#define C_LEG_BACK 0x5E5B54
#define C_VISOR 0x05080A   // deep black: reads as "off" on the AMOLED
#define C_VISOR_EDGE 0x2A3033
#define C_TEAL 0x4DF5D8
#define C_AMBER 0xFFB547
#define C_RED 0xFF6A55
#define C_COLLAR 0xE8604C
#define C_TAG 0xFFCF6B
#define C_PANEL 0x101516
#define C_HEART 0xFF5C8A

#define TICK_MS 33
#define MAX_DT_MS 100        // a longer stall (flash write, Wi-Fi) is not replayed as a jump
#define T_REBASE_S 3600.0f   // F.t goes back by this much every hour (float precision)
#define FRAME_BUDGET_MS 28   // render + flush target per frame (VISUAL_DESIGN_2.md)
#define N_RING 8             // status dots around the chest core
#define N_STARS 14
#define N_HEARTS 6
#define N_SPARKS 6
#define SPARK_PX 18
#define N_THINK_DOTS 3
#define N_BULBS 11        // date events (D47): garland lights
#define N_CONFETTI 10
#define CONFETTI_S 4.0f   // one confetti burst lasts this long
#define CONFETTI_EVERY_S 180.0f
#define CROUCH_STEP 7     // px per crouch step (V3)
#define AWAY_AFTER_S 90.0f  // idle this long: FIDO goes for a walk in the scene (V6)
#define FAR_W 64            // far FIDO sprite size at scale 1
#define FAR_H 56
#define FAR_GROUND_Y 402    // where the far FIDO's feet touch the horizon
#define N_FRONT 3           // sizes of the run toward the camera
#define TILT_PX 5         // eye height difference at full fake tilt, each way (V4)
#define HEART_PX 28

/* Eyes, in visor coordinates (the visor is 170x98): two pills, 34x44 at scale 1. */
#define EYE_W 34
#define EYE_H 44
#define EYE_Y 49
static const int EYE_X[2] = {58, 112};

/* One look = a target for each number. The timer eases toward it. */
typedef struct {
    float body_y;     // px, + is down (crouch)
    float lid;        // 0 open .. 1 closed (top lids, both eyes)
    float smile;      // 0 none .. 1 a curve hides the lower eye: happy "∩" eyes
    float eye_scale;  // 1 = normal size
    float eye_opa;    // 0..1
    float breath;     // chest core breathing, cycles per second
    float blush;      // 0..1 amber cheeks
    float wink;       // 0..1 extra lid on the right eye (confused)
    float asym;       // 0..0.2 left eye bigger, right eye smaller (curious)
    float ear_lift;   // px, + raises both ears
    float ear_l, ear_r;  // degrees around the ear base, + = outward/drooping, - = perked inward
    float tilt;       // -1..1 fake head tilt: one eye higher than the other (V4)
} face_pose_t;

static const face_pose_t POSES[] = {
    [FACE_IDLE] = {.eye_scale = 1.0f, .eye_opa = 1.0f, .breath = 0.25f},
    [FACE_CHARGING] = {.body_y = 14, .lid = 0.15f, .smile = 0.55f, .eye_scale = 1.0f,
                       .eye_opa = 0.85f, .breath = 0.12f, .blush = 0.3f,
                       .ear_lift = -3, .ear_l = 20, .ear_r = 20},
    [FACE_LOW_BATTERY] = {.body_y = 16, .lid = 0.45f, .eye_scale = 0.9f, .eye_opa = 0.6f,
                          .breath = 0.12f, .ear_lift = -8, .ear_l = 45, .ear_r = 45},
};

/* What the timer draws this frame. Normally the real state; the demo (CONFIG_FIDO_FACE_DEMO)
   swaps in its own look without touching the real state that voice.c reads. */
typedef struct {
    face_state_t state;
    face_activity_t activity;
    int expression;
    bool sleeping, alarm, pat, fake_voice, offline;
    face_event_t event;
    bool away;  // demo only: force the walk in the scene (V6)
} face_look_t;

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
    lv_obj_t *visor, *eye[2], *eye_hi[2], *mask[2], *lid[2];
    lv_obj_t *blush[2];
    lv_obj_t *ears[2];
    int ear_set_x[2], ear_set_y[2], ear_set_k[2];  // last values given to LVGL (redraw on change)
    float ear_twitch_t[2], next_twitch;
    lv_obj_t *core, *ring[N_RING];
    lv_obj_t *icon;  // bolt / battery / z / ?
    face_state_t state;
    face_pose_t cur;
    float t;              // seconds, rebased every hour (rebase_time)
    float frames;         // this tick's elapsed time in 33 ms frames (time-based easing)
    uint32_t last_tick_ms;

    // demo (CONFIG_FIDO_FACE_DEMO)
    int demo_i;
    const char *demo_name;
    face_look_t demo;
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
    int mood_applied;      // sky_mood_t last painted (-1 = none yet)
    sky_t sky_applied;
    lv_obj_t *glow;        // charging: teal strip on the ground
    lv_obj_t *think[N_THINK_DOTS];
    lv_image_dsc_t spark_img;
    lv_obj_t *sparks[N_SPARKS];
    float spark_t[N_SPARKS], spark_x0[N_SPARKS], next_spark_t;
    int body_set;          // rig y given to LVGL (crouch steps)
    // date events (D47)
    face_event_t event, event_shown;
    lv_obj_t *bulbs[N_BULBS];
    int bulb_phase;
    lv_obj_t *confetti[N_CONFETTI];
    float conf_t, conf_x0[N_CONFETTI], conf_speed[N_CONFETTI], next_burst;
    // FIDO in the scene (V6)
    int scene;            // scene_t
    int scene_step;
    float scene_t, far_x, far_next, walk_t;
    int far_dir, far_mode, walk_frame;
    lv_obj_t *far;
    const lv_image_dsc_t *far_src;
    int far_set_x, far_set_y;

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

/* Eases cur toward target. rate is the fraction covered per 33 ms frame (the v1 tuning); scaling
   it by the real elapsed time (F.frames) keeps the motion speed the same when frames run late. */
static float approach(float cur, float target, float rate)
{
    return cur + (target - cur) * (1.0f - powf(1.0f - rate, F.frames));
}

static void show(lv_obj_t *o, bool visible)
{
    if (lv_obj_is_hidden(o) == visible) {
        lv_obj_set_hidden(o, !visible);
    }
}

/* Setting a style redraws the object even when the value is the same. These skip unchanged
   values, so still parts of the face stop costing redraws (rule 2: small dirty regions). */
static void set_bg_opa(lv_obj_t *o, lv_opa_t v)
{
    if (lv_obj_get_style_bg_opa(o, 0) != v) {
        lv_obj_set_style_bg_opa(o, v, 0);
    }
}

static void set_shadow_opa(lv_obj_t *o, lv_opa_t v)
{
    if (lv_obj_get_style_shadow_opa(o, 0) != v) {
        lv_obj_set_style_shadow_opa(o, v, 0);
    }
}

static void set_bg_color(lv_obj_t *o, uint32_t hex)
{
    lv_color_t c = lv_color_hex(hex);
    if (!lv_color_eq(lv_obj_get_style_bg_color(o, 0), c)) {
        lv_obj_set_style_bg_color(o, c, 0);
    }
}

static void poke(void)
{
    F.last_activity = F.t;
}

void face_poke(void)
{
    poke();
}

/* ------------------------------------------------------------------ perf */

/* Logged every 5 s (M1b): frames rendered; render+flush time (average, worst, frames over the
   28 ms budget); the worst tick() cost; the worst gap between ticks. Averages alone hid spikes. */
static uint32_t s_frames, s_busy_ms, s_start_ms, s_worst_ms, s_over, s_worst_gap_ms;
static uint32_t s_worst_tick_us;

static void on_render_start(lv_event_t *e)
{
    (void)e;
    s_start_ms = lv_tick_get();
}

static void on_refr_ready(lv_event_t *e)
{
    (void)e;
    if (s_start_ms) {
        uint32_t ms = lv_tick_elaps(s_start_ms);
        s_frames++;
        s_busy_ms += ms;
        if (ms > s_worst_ms) s_worst_ms = ms;
        if (ms > FRAME_BUDGET_MS) s_over++;
        s_start_ms = 0;
    }
}

static void perf_log(lv_timer_t *t)
{
    (void)t;
    // Integers only: this runs on the LVGL task, whose stack is small.
    ESP_LOGI(TAG, "perf: %lu frames in 5 s, avg %lu ms, worst %lu ms, %lu over %d ms | tick worst %lu us, gap worst %lu ms%s%s",
             (unsigned long)s_frames, (unsigned long)(s_frames ? s_busy_ms / s_frames : 0),
             (unsigned long)s_worst_ms, (unsigned long)s_over, FRAME_BUDGET_MS,
             (unsigned long)s_worst_tick_us, (unsigned long)s_worst_gap_ms,
             F.demo_name ? " | look " : "", F.demo_name ? F.demo_name : "");
    s_frames = s_busy_ms = s_worst_ms = s_over = s_worst_gap_ms = s_worst_tick_us = 0;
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

/* ------------------------------------------------------------------ ear sprites (V2) */

/* Turning an LVGL object (transform_rotation) renders it into a layer and rotates it pixel by
   pixel on every frame: measured 35-40 ms frames while the ears moved (budget 28). So each angle
   is drawn once at boot into a small ARGB8888 image in PSRAM, and moving an ear only swaps the
   image. Angles in LVGL's sense (+ = clockwise), every EAR_STEP degrees. */
#define EAR_STEP 5
#define EAR_MIN_DEG (-70)
#define EAR_MAX_DEG 70
#define EAR_N ((EAR_MAX_DEG - EAR_MIN_DEG) / EAR_STEP + 1)
#define EAR_W 32
#define EAR_H 72
#define EAR_PIVOT_X 16  // the base, inside the head shell
#define EAR_PIVOT_Y 62

typedef struct {
    lv_image_dsc_t dsc;
    int16_t ox, oy;  // image top-left relative to the pivot
} ear_sprite_t;
static ear_sprite_t s_ears[EAR_N];

/* Signed distance from (x, y) to a rounded box (center cx, cy; half sizes hw, hh; radius r). */
static float rbox_sdf(float x, float y, float cx, float cy, float hw, float hh, float r)
{
    float qx = fabsf(x - cx) - (hw - r), qy = fabsf(y - cy) - (hh - r);
    float ox = fmaxf(qx, 0), oy = fmaxf(qy, 0);
    return sqrtf(ox * ox + oy * oy) + fminf(fmaxf(qx, qy), 0) - r;
}

static void make_ears(void)
{
    const float corners[4][2] = {{0, 0}, {EAR_W, 0}, {0, EAR_H}, {EAR_W, EAR_H}};
    for (int k = 0; k < EAR_N; k++) {
        float a = (EAR_MIN_DEG + k * EAR_STEP) * (float)M_PI / 180, c = cosf(a), sn = sinf(a);
        float x0 = 1e9f, y0 = 1e9f, x1 = -1e9f, y1 = -1e9f;
        for (int i = 0; i < 4; i++) {  // bounding box of the turned ear, around the pivot
            float x = corners[i][0] - EAR_PIVOT_X, y = corners[i][1] - EAR_PIVOT_Y;
            float rx = x * c - y * sn, ry = x * sn + y * c;
            x0 = fminf(x0, rx); x1 = fmaxf(x1, rx); y0 = fminf(y0, ry); y1 = fmaxf(y1, ry);
        }
        int ox = (int)floorf(x0) - 1, oy = (int)floorf(y0) - 1;
        int w = (int)ceilf(x1) + 1 - ox, h = (int)ceilf(y1) + 1 - oy;
        uint8_t *px = heap_caps_malloc((size_t)w * h * 4, MALLOC_CAP_SPIRAM);
        if (!px) {
            ESP_LOGE(TAG, "no PSRAM for ear sprites");
            return;
        }
        for (int py = 0; py < h; py++) {
            for (int pxx = 0; pxx < w; pxx++) {
                // pixel center back into the unturned ear's coordinates
                float x = ox + pxx + 0.5f, y = oy + py + 0.5f;
                float lx = x * c + y * sn + EAR_PIVOT_X, ly = -x * sn + y * c + EAR_PIVOT_Y;
                float shell = rbox_sdf(lx, ly, EAR_W / 2.0f, EAR_H / 2.0f, EAR_W / 2.0f,
                                       EAR_H / 2.0f, 16);
                float tip = rbox_sdf(lx, ly, 16, 12, 8, 6, 6);
                float cov = fminf(1, fmaxf(0, 0.5f - shell));    // edge coverage = antialiasing
                float t = fminf(1, fmaxf(0, 0.5f - tip));
                uint32_t r = (uint32_t)(((C_SHELL >> 16) & 0xFF) * (1 - t) + ((C_AMBER >> 16) & 0xFF) * t);
                uint32_t g = (uint32_t)(((C_SHELL >> 8) & 0xFF) * (1 - t) + ((C_AMBER >> 8) & 0xFF) * t);
                uint32_t b = (uint32_t)((C_SHELL & 0xFF) * (1 - t) + (C_AMBER & 0xFF) * t);
                uint8_t *p = px + 4 * (py * w + pxx);
                p[0] = (uint8_t)b;
                p[1] = (uint8_t)g;
                p[2] = (uint8_t)r;
                p[3] = (uint8_t)(cov * 255);
            }
        }
        ear_sprite_t *e = &s_ears[k];
        e->ox = (int16_t)ox;
        e->oy = (int16_t)oy;
        e->dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
        e->dsc.header.cf = LV_COLOR_FORMAT_ARGB8888;
        e->dsc.header.w = (uint32_t)w;
        e->dsc.header.h = (uint32_t)h;
        e->dsc.header.stride = (uint32_t)w * 4;
        e->dsc.data_size = (uint32_t)(w * h * 4);
        e->dsc.data = px;
    }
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

/* V3: the world answers the state with palette swaps painted once per change (never an overlay
   that every redraw would have to blend). */
typedef enum {
    MOOD_NORMAL = 0,
    MOOD_DIM,     // listening: the world steps back
    MOOD_BRIGHT,  // curious: a little more light
    MOOD_NIGHT,   // sleeping: night sky whatever the hour
    MOOD_BLACK,   // low battery: pure black, AMOLED pixels off
    MOOD_GRAY,    // offline: no color
} sky_mood_t;

static sky_mood_t mood_for(const face_look_t *L, bool asleep)
{
    if (L->state == FACE_LOW_BATTERY) return MOOD_BLACK;
    if (asleep) return MOOD_NIGHT;
    if (L->offline) return MOOD_GRAY;
    if (L->activity == FACE_LISTENING) return MOOD_DIM;
    if (L->state == FACE_IDLE && L->activity == FACE_ACTIVITY_NONE && L->expression == 2) {
        return MOOD_BRIGHT;
    }
    return MOOD_NORMAL;
}

static uint32_t tint(uint32_t c, sky_mood_t mood)
{
    int r = (c >> 16) & 0xFF, g = (c >> 8) & 0xFF, b = c & 0xFF;
    switch (mood) {
    case MOOD_DIM: r = r * 55 / 100; g = g * 55 / 100; b = b * 55 / 100; break;
    case MOOD_BRIGHT: r += (255 - r) * 15 / 100; g += (255 - g) * 15 / 100; b += (255 - b) * 15 / 100; break;
    case MOOD_GRAY: {
        int y = (r * 30 + g * 59 + b * 11) / 100 * 70 / 100;  // luma, a bit darker
        r = g = b = y;
        break;
    }
    default: break;
    }
    return (uint32_t)(r << 16 | g << 8 | b);
}

static void apply_sky(sky_mood_t mood)
{
    sky_t s = mood == MOOD_NIGHT ? SKY_NIGHT : F.sky;
    if (s == SKY_UNKNOWN || mood == MOOD_BLACK) {
        lv_obj_set_style_bg_color(F.scr, lv_color_hex(C_BG), 0);
        lv_obj_set_style_bg_grad_dir(F.scr, LV_GRAD_DIR_NONE, 0);
        show(F.ground, false);
        show(F.orb, false);
        for (int i = 0; i < N_STARS; i++) show(F.stars[i], false);
        for (int i = 0; i < 2; i++) show(F.clouds[i], false);
        return;
    }
    const sky_colors_t *c = &SKIES[s];
    lv_obj_set_style_bg_color(F.scr, lv_color_hex(tint(c->top, mood)), 0);
    lv_obj_set_style_bg_grad_color(F.scr, lv_color_hex(tint(c->bottom, mood)), 0);
    lv_obj_set_style_bg_grad_dir(F.scr, LV_GRAD_DIR_VER, 0);
    lv_obj_set_style_bg_color(F.ground, lv_color_hex(tint(c->ground, mood)), 0);
    show(F.ground, true);
    show(F.orb, F.time_known && mood != MOOD_NIGHT);  // asleep by day: no sun in a night sky
    for (int i = 0; i < N_STARS; i++) show(F.stars[i], s != SKY_DAY);
    for (int i = 0; i < 2; i++) show(F.clouds[i], s == SKY_DAY || s == SKY_DAWN);
}

/* Repaint only when the hour's sky or the mood changed. */
static void refresh_sky(sky_mood_t mood)
{
    if ((int)mood != F.mood_applied || F.sky != F.sky_applied) {
        F.mood_applied = (int)mood;
        F.sky_applied = F.sky;
        apply_sky(mood);
    }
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
    show(F.orb, F.mood_applied != MOOD_NIGHT && F.mood_applied != MOOD_BLACK);
}

/* Stars twinkle and clouds drift, unless FIDO is listening, thinking or speaking: then the world
   holds still so he is the only thing moving. */
static void tick_sky(float dt, bool still)
{
    sky_t s = F.mood_applied == MOOD_NIGHT ? SKY_NIGHT : F.sky;
    if (s == SKY_UNKNOWN || F.mood_applied == MOOD_BLACK || still) {
        return;
    }
    if (s != SKY_DAY) {  // slow twinkle (tiny areas to redraw)
        for (int i = 0; i < N_STARS; i++) {
            float tw = 0.55f + 0.45f * sinf(F.t * (0.7f + 0.13f * i) + i * 1.7f);
            float base = s == SKY_NIGHT ? 1.0f : 0.35f;
            // Steps of 32: each star changes about once a second instead of every frame. Every
            // change is a separate small area to redraw and send; 14 of them per frame cost
            // ~15 ms on average (V3).
            set_bg_opa(F.stars[i], (lv_opa_t)((int)(230 * tw * base) & ~31));
        }
    }
    if (s == SKY_DAY || s == SKY_DAWN) {  // clouds drift ~5 px/s and wrap around
        for (int i = 0; i < 2; i++) {
            F.cloud_x[i] += dt * (4.0f + 2.0f * i);
            if (F.cloud_x[i] > 500) F.cloud_x[i] = -130;
            lv_obj_set_x(F.clouds[i], (int32_t)F.cloud_x[i]);
        }
    }
}

/* ------------------------------------------------------------------ world reactions (V3) */

/* A four-point sparkle drawn once at boot, ARGB8888 in PSRAM (like the heart). */
static void make_spark(void)
{
    uint8_t *px = heap_caps_malloc(SPARK_PX * SPARK_PX * 4, MALLOC_CAP_SPIRAM);
    if (!px) {
        return;
    }
    const float c = SPARK_PX / 2.0f;
    for (int y = 0; y < SPARK_PX; y++) {
        for (int x = 0; x < SPARK_PX; x++) {
            float dx = fabsf(x + 0.5f - c) / c, dy = fabsf(y + 0.5f - c) / c;
            // |x|^0.5 + |y|^0.5 <= 1: a star with thin points; soft 1 px edge
            float d = sqrtf(dx) + sqrtf(dy);
            float a = fminf(1, fmaxf(0, (1.0f - d) * c * 0.5f + 0.5f));
            uint8_t *p = px + 4 * (y * SPARK_PX + x);
            p[0] = 0xC8;  // pale gold
            p[1] = 0xF0;
            p[2] = 0xFF;
            p[3] = (uint8_t)(a * 255);
        }
    }
    F.spark_img.header.magic = LV_IMAGE_HEADER_MAGIC;
    F.spark_img.header.cf = LV_COLOR_FORMAT_ARGB8888;
    F.spark_img.header.w = SPARK_PX;
    F.spark_img.header.h = SPARK_PX;
    F.spark_img.header.stride = SPARK_PX * 4;
    F.spark_img.data_size = SPARK_PX * SPARK_PX * 4;
    F.spark_img.data = px;
}

/* Date events (D47). The garland's bulbs blink in a slow chase: all change together a little
   more than once a second (one frame of tiny areas), never every frame. Confetti falls in short
   bursts (on arrival, every few minutes, on a double tap), with few pieces and only at the sides,
   because each moving piece is an area to redraw on every frame of the burst. */
static const uint32_t BULB_XMAS[] = {0xFF4D4D, 0x4DE07A, 0xFFB547, 0x4DF5D8};
static const uint32_t BULB_BDAY[] = {0xFF8FC7, 0x8FD3FF, 0xFFE08F, 0xB99CFF};

static void start_confetti(void)
{
    F.conf_t = CONFETTI_S;
    for (int i = 0; i < N_CONFETTI; i++) {
        // Only beside FIDO: a piece crossing his head forces the eye glows to be recomputed
        // (measured: 18 pieces anywhere averaged 41 ms a frame during a burst).
        F.conf_x0[i] = i % 2 ? frand(10, 96) : frand(372, 458);
        F.conf_speed[i] = frand(70, 130);  // px per second
        show(F.confetti[i], true);
    }
    F.next_burst = F.t + CONFETTI_EVERY_S;
}

static void tick_event(const face_look_t *L, bool asleep, float dt)
{
    face_event_t ev = L->state == FACE_LOW_BATTERY ? FACE_EVENT_NONE : L->event;
    if (ev != F.event_shown) {  // paint the garland once per change
        F.event_shown = ev;
        const uint32_t *pal = ev == FACE_EVENT_BIRTHDAY ? BULB_BDAY : BULB_XMAS;
        for (int i = 0; i < N_BULBS; i++) {
            show(F.bulbs[i], ev != FACE_EVENT_NONE);
            set_bg_color(F.bulbs[i], pal[i % 4]);  // no glow: a shadow is recomputed on every redraw
        }
        F.bulb_phase = -1;
        if (ev == FACE_EVENT_BIRTHDAY && !asleep) {
            start_confetti();
        }
    }
    if (ev != FACE_EVENT_NONE) {
        int phase = asleep ? 0 : (int)(F.t * 1.2f) % 3;
        if (phase != F.bulb_phase) {
            F.bulb_phase = phase;
            for (int i = 0; i < N_BULBS; i++) {
                bool on = asleep ? false : (i % 3) != phase;
                set_bg_opa(F.bulbs[i], on ? LV_OPA_COVER : LV_OPA_30);
            }
        }
    }
    if (ev == FACE_EVENT_BIRTHDAY && !asleep && F.t >= F.next_burst && F.conf_t <= 0) {
        start_confetti();
    }
    if (F.conf_t > 0) {
        F.conf_t -= dt;
        float age = CONFETTI_S - F.conf_t;
        // LVGL keeps at most 32 dirty areas per frame and redraws the whole screen past that
        // (~70 ms). Each move adds two (old and new place), so half the pieces move on each tick.
        static int parity;
        parity ^= 1;
        for (int i = 0; i < N_CONFETTI; i++) {
            if (F.conf_t > 0 && ev == FACE_EVENT_BIRTHDAY && (i & 1) != parity) {
                continue;
            }
            if (F.conf_t <= 0 || ev != FACE_EVENT_BIRTHDAY) {
                show(F.confetti[i], false);
                continue;
            }
            float y = -20 + age * F.conf_speed[i] - (i % 5) * 30;  // staggered start
            float x = F.conf_x0[i] + 14 * sinf(age * 3 + i);
            lv_obj_set_pos(F.confetti[i], (int32_t)x, (int32_t)y);
        }
        if (F.conf_t <= 0) {
            F.conf_t = 0;
        }
    }
}

/* ------------------------------------------------------------------ FIDO in the scene (V6) */

/* Far FIDO: a small FIDO that walks on the horizon while nobody is around, and runs to the
   front (three growing sizes, then the full FIDO) when called. Every pose is drawn once at boot
   from a few rounded boxes into ARGB8888 sprites in PSRAM, like the ears: moving him only swaps
   images and moves a small one. Level of detail: far away, a simple FIDO is enough. */
typedef struct {
    float cx, cy, hw, hh, r;  // rounded box in sprite units (a circle is hw == hh == r)
    uint32_t color;
} shape_t;

typedef enum { SCENE_HOME = 0, SCENE_LEAVING, SCENE_AWAY, SCENE_COMING } scene_t;
typedef enum { FAR_WALK = 0, FAR_SIT, FAR_LIE } far_mode_t;

static lv_image_dsc_t s_walk[2][4], s_sit[2], s_lie[2], s_front[N_FRONT];
static const float FRONT_SCALE[N_FRONT] = {1.0f, 1.7f, 2.6f};
static const int FRONT_BOTTOM[N_FRONT] = {FAR_GROUND_Y, 430, 458};

/* Paint shapes in order ("over" blending, antialiased edges) into a w x h sprite. */
static void raster(lv_image_dsc_t *d, int w, int h, float scale, const shape_t *sh, int n,
                   bool mirror)
{
    uint8_t *px = heap_caps_calloc((size_t)w * h, 4, MALLOC_CAP_SPIRAM);
    if (!px) {
        return;
    }
    for (int y = 0; y < h; y++) {
        for (int x = 0; x < w; x++) {
            float sx = ((mirror ? w - 1 - x : x) + 0.5f) / scale, sy = (y + 0.5f) / scale;
            float r = 0, g = 0, b = 0, a = 0;
            for (int k = 0; k < n; k++) {
                const shape_t *q = &sh[k];
                float d = rbox_sdf(sx, sy, q->cx, q->cy, q->hw, q->hh, q->r) * scale;
                float c = fminf(1, fmaxf(0, 0.5f - d));
                if (c <= 0) {
                    continue;
                }
                float na = c + a * (1 - c);
                float cr = (q->color >> 16) & 0xFF, cg = (q->color >> 8) & 0xFF, cb = q->color & 0xFF;
                r = (cr * c + r * a * (1 - c)) / na;
                g = (cg * c + g * a * (1 - c)) / na;
                b = (cb * c + b * a * (1 - c)) / na;
                a = na;
            }
            uint8_t *p = px + 4 * (y * w + x);
            p[0] = (uint8_t)b;
            p[1] = (uint8_t)g;
            p[2] = (uint8_t)r;
            p[3] = (uint8_t)(a * 255);
        }
    }
    d->header.magic = LV_IMAGE_HEADER_MAGIC;
    d->header.cf = LV_COLOR_FORMAT_ARGB8888;
    d->header.w = (uint32_t)w;
    d->header.h = (uint32_t)h;
    d->header.stride = (uint32_t)w * 4;
    d->data_size = (uint32_t)(w * h * 4);
    d->data = px;
}

/* Side view facing right, 64 x 56. step: leg offset for the walk (-3..3); pose: walk/sit/lie. */
static int side_shapes(shape_t *o, float step, far_mode_t pose)
{
    int n = 0;
    if (pose == FAR_LIE) {  // lying on the ground, eyes closed
        o[n++] = (shape_t){10, 46, 5, 2, 2, C_BODY};           // tail
        o[n++] = (shape_t){30, 47, 21, 7, 7, C_BODY};          // body
        o[n++] = (shape_t){51, 44, 11, 9, 8, C_SHELL};         // head
        o[n++] = (shape_t){43, 37, 7, 3, 3, C_SHELL};          // ear, drooped back
        o[n++] = (shape_t){54, 45, 7, 5, 4, C_VISOR};          // visor
        o[n++] = (shape_t){55, 45, 3, 1, 1, C_TEAL};           // closed eye
        return n;
    }
    if (pose == FAR_SIT) {
        o[n++] = (shape_t){8, 44, 5, 2, 2, C_BODY};            // tail on the ground
        o[n++] = (shape_t){20, 46, 9, 7, 6, C_LEG_BACK};       // folded back legs
        o[n++] = (shape_t){28, 36, 13, 11, 9, C_BODY};         // body, upright
        o[n++] = (shape_t){38, 47, 3, 7, 3, C_LEG};            // front legs
        o[n++] = (shape_t){45, 47, 3, 7, 3, C_LEG};
        o[n++] = (shape_t){38, 25, 3, 6, 2, C_COLLAR};
        o[n++] = (shape_t){45, 17, 12, 11, 9, C_SHELL};        // head
        o[n++] = (shape_t){40, 5, 4, 7, 4, C_SHELL};           // ear
        o[n++] = (shape_t){40, 1.5f, 2, 2, 2, C_AMBER};
        o[n++] = (shape_t){49, 18, 7, 6, 5, C_VISOR};
        o[n++] = (shape_t){51, 17, 2.5f, 2.5f, 2.5f, C_TEAL};
        return n;
    }
    float bob = fabsf(step) > 1 ? 0 : 1;  // the body dips a pixel between strides
    o[n++] = (shape_t){10, 27 + bob - step * 0.3f, 6, 2, 2, C_BODY};  // tail, wagging with the stride
    o[n++] = (shape_t){16 - step, 46, 3, 7, 3, C_LEG_BACK};          // far legs (darker)
    o[n++] = (shape_t){40 + step, 46, 3, 7, 3, C_LEG_BACK};
    o[n++] = (shape_t){30, 34 + bob, 18, 9, 9, C_BODY};              // body
    o[n++] = (shape_t){21 + step, 47, 3, 7, 3, C_LEG};               // near legs
    o[n++] = (shape_t){45 - step, 47, 3, 7, 3, C_LEG};
    o[n++] = (shape_t){41, 29 + bob, 3, 6, 2, C_COLLAR};
    o[n++] = (shape_t){49, 21 + bob, 12, 11, 9, C_SHELL};            // head
    o[n++] = (shape_t){44, 9 + bob, 4, 7, 4, C_SHELL};               // ear
    o[n++] = (shape_t){44, 5.5f + bob, 2, 2, 2, C_AMBER};
    o[n++] = (shape_t){53, 22 + bob, 7, 6, 5, C_VISOR};
    o[n++] = (shape_t){55, 21 + bob, 2.5f, 2.5f, 2.5f, C_TEAL};
    return n;
}

/* Front view, 64 x 60 at scale 1: running toward the camera. */
static int front_shapes(shape_t *o)
{
    int n = 0;
    o[n++] = (shape_t){24, 52, 5, 7, 4, C_LEG};
    o[n++] = (shape_t){40, 52, 5, 7, 4, C_LEG};
    o[n++] = (shape_t){32, 42, 16, 11, 10, C_BODY};
    o[n++] = (shape_t){32, 40, 4, 4, 4, C_PANEL};
    o[n++] = (shape_t){32, 40, 2.5f, 2.5f, 2.5f, C_TEAL};
    o[n++] = (shape_t){16, 9, 4, 8, 4, C_SHELL};
    o[n++] = (shape_t){48, 9, 4, 8, 4, C_SHELL};
    o[n++] = (shape_t){16, 4, 2.5f, 2.5f, 2.5f, C_AMBER};
    o[n++] = (shape_t){48, 4, 2.5f, 2.5f, 2.5f, C_AMBER};
    o[n++] = (shape_t){32, 22, 18, 15, 13, C_SHELL};
    o[n++] = (shape_t){32, 24, 13, 8, 7, C_VISOR};
    o[n++] = (shape_t){27, 24, 2.5f, 3.5f, 2.5f, C_TEAL};
    o[n++] = (shape_t){37, 24, 2.5f, 3.5f, 2.5f, C_TEAL};
    return n;
}

static void make_far_sprites(void)
{
    shape_t sh[16];
    static const float STEPS[4] = {3, 0, -3, 0};
    for (int f = 0; f < 4; f++) {
        int n = side_shapes(sh, STEPS[f], FAR_WALK);
        raster(&s_walk[0][f], FAR_W, FAR_H, 1, sh, n, false);
        raster(&s_walk[1][f], FAR_W, FAR_H, 1, sh, n, true);
    }
    int n = side_shapes(sh, 0, FAR_SIT);
    raster(&s_sit[0], FAR_W, FAR_H, 1, sh, n, false);
    raster(&s_sit[1], FAR_W, FAR_H, 1, sh, n, true);
    n = side_shapes(sh, 0, FAR_LIE);
    raster(&s_lie[0], FAR_W, FAR_H, 1, sh, n, false);
    raster(&s_lie[1], FAR_W, FAR_H, 1, sh, n, true);
    n = front_shapes(sh);
    for (int k = 0; k < N_FRONT; k++) {
        float sc = FRONT_SCALE[k];
        raster(&s_front[k], (int)(64 * sc), (int)(60 * sc), sc, sh, n, false);
    }
}

/* Show `src` with its bottom center at (cx, bottom). Only changes reach LVGL. */
static void far_show(const lv_image_dsc_t *src, int cx, int bottom)
{
    if (!src || !src->data) {
        return;
    }
    if (src != F.far_src) {
        F.far_src = src;
        lv_image_set_src(F.far, src);
    }
    int x = cx - (int)src->header.w / 2, y = bottom - (int)src->header.h;
    if (x != F.far_set_x || y != F.far_set_y) {
        F.far_set_x = x;
        F.far_set_y = y;
        lv_obj_set_pos(F.far, x, y);
    }
    show(F.far, true);
}

#define SCENE_STEP_S 0.12f  // each size of the run lasts this long

static void tick_scene(const face_look_t *L, bool asleep, float dt)
{
    // The real state always wins: anything FIDO has to show or say happens at the front.
    bool must_home = L->activity != FACE_ACTIVITY_NONE || L->alarm || L->state != FACE_IDLE ||
                     F.trick_t > 0 || F.pat_t > 0;
    bool away_now = F.scene == SCENE_AWAY || F.scene == SCENE_LEAVING;
    bool want_away;
#if CONFIG_FIDO_FACE_DEMO
    if (F.demo_name) {
        want_away = L->away && !must_home;
    } else
#endif
    {
        // Asleep he stays where he is (a nap pokes the idle clock); awake, a long quiet sends
        // him for a walk and any touch, word or event brings him back.
        want_away = !must_home && (asleep ? away_now : F.t - F.last_activity > AWAY_AFTER_S);
    }

    F.scene_t += dt;
    switch (F.scene) {
    case SCENE_HOME:
        if (want_away && s_front[N_FRONT - 1].data) {
            ESP_LOGI(TAG, "scene: going for a walk");
            F.scene = SCENE_LEAVING;
            F.scene_step = 0;
            F.scene_t = 0;
            show(F.rig, false);
            far_show(&s_front[N_FRONT - 1], 240, FRONT_BOTTOM[N_FRONT - 1]);
        }
        break;
    case SCENE_LEAVING:  // full -> big -> medium -> small, then he turns and walks
        if (!want_away) {
            F.scene = SCENE_COMING;
            F.scene_step = N_FRONT - 1 - F.scene_step;
            F.scene_t = 0;
            break;
        }
        if (F.scene_t >= SCENE_STEP_S) {
            F.scene_t = 0;
            if (++F.scene_step < N_FRONT) {
                int k = N_FRONT - 1 - F.scene_step;
                far_show(&s_front[k], 240, FRONT_BOTTOM[k]);
            } else {
                F.scene = SCENE_AWAY;
                F.far_x = 240;
                F.far_dir = (esp_random() % 2) ? 1 : -1;
                F.far_mode = FAR_WALK;
                F.far_next = F.t + frand(6, 12);
            }
        }
        break;
    case SCENE_AWAY:
        if (!want_away) {
            F.scene = SCENE_COMING;
            F.scene_step = 0;
            F.scene_t = 0;
            far_show(&s_front[0], (int)F.far_x, FRONT_BOTTOM[0]);
            break;
        }
        {
            int dir = F.far_dir > 0 ? 0 : 1;
            if (asleep) {
                F.far_mode = FAR_LIE;
            } else if (F.far_mode == FAR_LIE) {
                F.far_mode = FAR_SIT;
            }
            if (!asleep && F.t >= F.far_next) {  // now and then: sit for a bit, then walk on
                F.far_mode = F.far_mode == FAR_WALK ? FAR_SIT : FAR_WALK;
                F.far_next = F.t + (F.far_mode == FAR_SIT ? frand(3, 6) : frand(6, 14));
                if (F.far_mode == FAR_WALK && (esp_random() % 3) == 0) {
                    F.far_dir = -F.far_dir;
                }
            }
            if (F.far_mode == FAR_WALK) {
                F.far_x += F.far_dir * 22 * dt;  // px per second
                if (F.far_x < 40 || F.far_x > 440) {
                    F.far_dir = F.far_x < 40 ? 1 : -1;
                    F.far_x = fminf(440, fmaxf(40, F.far_x));
                }
                F.walk_t += dt;
                if (F.walk_t >= 0.16f) {
                    F.walk_t = 0;
                    F.walk_frame = (F.walk_frame + 1) % 4;
                }
                far_show(&s_walk[F.far_dir > 0 ? 0 : 1][F.walk_frame], (int)F.far_x, FAR_GROUND_Y);
            } else {
                far_show(F.far_mode == FAR_LIE ? &s_lie[dir] : &s_sit[dir], (int)F.far_x,
                         FAR_GROUND_Y);
            }
        }
        break;
    case SCENE_COMING:  // small -> medium -> big, sliding to the center, then the full FIDO
        if (F.scene_t >= SCENE_STEP_S) {
            F.scene_t = 0;
            if (++F.scene_step < N_FRONT) {
                int k = F.scene_step;
                int cx = (int)(F.far_x + (240 - F.far_x) * k / (float)(N_FRONT - 1));
                far_show(&s_front[k], cx, FRONT_BOTTOM[k]);
            } else {
                ESP_LOGI(TAG, "scene: back home");
                F.scene = SCENE_HOME;
                show(F.far, false);
                show(F.rig, true);
            }
        }
        break;
    default:
        break;
    }
}

static void tick_world(const face_look_t *L, bool asleep, float dt)
{
    // Happy: a few sparkles rise beside him.
    bool happy = !asleep && L->state == FACE_IDLE && L->activity == FACE_ACTIVITY_NONE &&
                 L->expression == 1 && F.spark_img.data && F.conf_t <= 0 &&  // not with confetti
                 F.scene == SCENE_HOME;
    if (happy && F.t >= F.next_spark_t) {
        for (int i = 0; i < N_SPARKS; i++) {
            if (F.spark_t[i] <= 0) {
                F.spark_t[i] = 1.8f;
                float side = (esp_random() % 2) ? 1.0f : -1.0f;
                F.spark_x0[i] = 240 + side * frand(120, 190) - SPARK_PX / 2;
                lv_obj_set_pos(F.sparks[i], (int32_t)F.spark_x0[i], 260);
                show(F.sparks[i], true);
                break;
            }
        }
        F.next_spark_t = F.t + frand(0.5f, 0.9f);
    }
    for (int i = 0; i < N_SPARKS; i++) {
        if (F.spark_t[i] <= 0) {
            continue;
        }
        F.spark_t[i] -= dt;
        if (F.spark_t[i] <= 0) {
            show(F.sparks[i], false);
            continue;
        }
        float p = 1 - F.spark_t[i] / 1.8f;  // 0 -> 1
        lv_obj_set_pos(F.sparks[i], (int32_t)(F.spark_x0[i] + 6 * sinf(p * 7 + i)),
                       (int32_t)(260 - p * 150));
        lv_obj_set_style_image_opa(F.sparks[i], (lv_opa_t)(255 * sinf((float)M_PI * p)), 0);
    }

    // Thinking: three small dots circle above the head.
    bool thinking = L->activity == FACE_THINKING;
    for (int i = 0; i < N_THINK_DOTS; i++) {
        show(F.think[i], thinking);
        if (thinking) {
            float a = F.t * 2.4f + i * 2 * (float)M_PI / N_THINK_DOTS;
            lv_obj_set_pos(F.think[i], (int32_t)(240 - 4 + 46 * cosf(a)),
                           (int32_t)(F.body_set + 6 + 9 * sinf(a)));
        }
    }

    // Charging: a faint teal strip on the ground, pulsing slowly.
    bool charging = L->state == FACE_CHARGING;
    show(F.glow, charging);
    if (charging) {
        float pulse = 0.5f + 0.5f * sinf(F.t * 2 * (float)M_PI * 0.4f);
        set_bg_opa(F.glow, (lv_opa_t)(((int)(40 + 140 * pulse)) & ~7));  // steps of 8: fewer redraws
    }

    tick_event(L, asleep, dt);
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
    int dy = F.body_set;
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
    if (dx < -110 && abs(dy) < 100 && F.g_start.x >= 400) {
        // From the right edge only, so a stroke on the head stays petting (D43).
        notify("screen", "swipe_left");
    } else if (dy > 110 && abs(dx) < 100) {
        open_status();
        notify("screen", "swipe_down");
    } else if (dy < -110 && abs(dx) < 100) {
        F.status_until = 0;
        notify("screen", "swipe_up");
    } else if (F.g_path < 30) {
        if (F.t - F.last_tap_t < 0.4f) {
            F.last_tap_t = -10;
            F.trick_t = 1.6f;  // double tap: a happy double hop with wiggling ears
            if (F.event == FACE_EVENT_BIRTHDAY) {
                start_confetti();
            }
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

/* F.t is a float: after a few days its 33 ms steps would round off and motion would stutter.
   Every hour, the clock and every timestamp kept against it move back by the same amount. */
static void rebase_time(void)
{
    float *stamps[] = {&F.t,           &F.next_blink,   &F.next_glance,         &F.last_tap_t,
                       &F.next_heart_t, &F.last_activity, &F.next_idle_act,     &F.status_until,
                       &F.next_status_refresh, &F.next_twitch, &F.next_spark_t, &F.next_burst,
                       &F.far_next};
    for (size_t i = 0; i < sizeof stamps / sizeof stamps[0]; i++) {
        *stamps[i] -= T_REBASE_S;
    }
}

static face_look_t current_look(void)
{
#if CONFIG_FIDO_FACE_DEMO
    if (F.demo_name) {
        return F.demo;
    }
#endif
    return (face_look_t){F.state, F.activity, F.expression, F.sleeping, F.alarm, false, false,
                         !F.wifi, F.event, false};
}

/* The look as numbers: base pose for the power state, then the Core's expression, the voice
   activity, sleep, idle life and touch reactions, in that order (later ones win). */
static face_pose_t target_pose(const face_look_t *L, bool asleep, float voice)
{
    face_pose_t target = POSES[L->state];
    if (L->state == FACE_IDLE) {  // the Core's expression modulates idle only (D25)
        switch (L->expression) {
        case 1:  // happy
            target.smile = 0.45f; target.blush = 0.45f;
            target.ear_lift = 2; target.ear_l = target.ear_r = 8;
            break;
        case 2:  // curious: one ear perked, the other tilted out
            target.eye_scale = 1.08f; target.asym = 0.12f;
            target.ear_lift = 4; target.ear_l = -10; target.ear_r = 25; target.tilt = 1;
            break;
        case 3:  // calm
            target.lid = 0.15f; target.breath = 0.15f;
            target.ear_lift = -2; target.ear_l = target.ear_r = 6;
            break;
        case 4:  // tired: ears hang
            target.lid = 0.35f; target.eye_opa = 0.8f; target.breath = 0.15f;
            target.ear_lift = -6; target.ear_l = target.ear_r = 35;
            break;
        default: break;
        }
        if (F.time_known && is_night_hour(F.hour)) {
            target.lid = fmaxf(target.lid, 0.2f);  // a little sleepy late at night
            target.ear_l = fmaxf(target.ear_l, 10);
            target.ear_r = fmaxf(target.ear_r, 10);
        }
    }
    switch (L->activity) {
    case FACE_LISTENING:  // big attentive eyes
        target.eye_scale = 1.15f; target.lid = 0; target.smile = 0; target.asym = 0;
        target.ear_lift = 12; target.ear_l = target.ear_r = -6;  // ears up and forward
        F.look_tx = F.look_ty = 0;
        break;
    case FACE_THINKING:  // smaller eyes looking up, drifting a little
        target.eye_scale = 0.85f; target.lid = 0.05f; target.smile = 0; target.breath = 0.5f;
        target.ear_lift = 2; target.ear_l = 0; target.ear_r = 14;  // one ear cocked
        F.look_tx = 8 + 4 * cosf(F.t * 1.6f); F.look_ty = -9 + 1.5f * sinf(F.t * 1.6f);
        break;
    case FACE_SPEAKING:
        target.eye_scale = 1.0f + 0.2f * voice; target.lid = 0; target.breath = 0.4f;
        target.ear_lift = 3; target.ear_l = target.ear_r = 4;
        break;
    case FACE_CONFUSED:  // unequal eyes, one half shut, looking aside
        target.eye_scale = 0.95f; target.wink = 0.55f; target.asym = 0.08f; target.smile = 0;
        target.ear_lift = 0; target.ear_l = 32; target.ear_r = -8;  // one ear down, one up
        target.tilt = -1;
        F.look_tx = 14; F.look_ty = -4;
        break;
    default:
        break;
    }
    if (asleep) {
        target.lid = 0.9f; target.smile = 0; target.blush = 0; target.eye_opa = 0.45f;
        target.breath = 0.08f; target.wink = 0; target.asym = 0;
        target.ear_lift = -12; target.ear_l = target.ear_r = 65;  // ears flat to the sides
        F.look_tx = 0; F.look_ty = 6;
    }
    if (F.yawn_t > 0) {  // eyes squeeze shut and open wide
        float a = sinf((float)M_PI * (1 - F.yawn_t / 2.2f));
        target.lid = fmaxf(target.lid, 0.65f * a);
        target.smile = fmaxf(target.smile, 0.4f * a);
        target.ear_l += 25 * a;
        target.ear_r += 25 * a;
    }
    if (F.stretch_t > 0) {
        // A stretch: ears up, eyes squeezed. The body stays put: moving it redraws most of the
        // screen (V3).
        float a = sinf((float)M_PI * (1 - F.stretch_t / 2.0f));
        target.ear_lift += 10 * a;
        target.lid = fmaxf(target.lid, 0.5f * a);
    }
    if (F.sweep_t > 0) {
        F.look_tx = 20 * cosf((float)M_PI * F.sweep_t / 2.4f);
        F.look_ty = -3;
    }
    if (F.pat_t > 0) {  // affection: eyes closed in a smile, cheeks glowing
        target.smile = fmaxf(target.smile, 0.85f);
        target.blush = 1.0f;
        target.lid = fminf(target.lid, 0.1f);
        target.wink = 0;
        target.ear_lift = -10; target.ear_l = target.ear_r = 55;  // ears back, flattened
    }
    if (F.trick_t > 0) {
        target.smile = 0.8f; target.blush = 0.8f; target.lid = 0;
        target.ear_lift = 6; target.ear_l = target.ear_r = 0;
    }
    if (L->alarm) {
        target.eye_scale = 1.25f; target.lid = 0; target.smile = 0; target.eye_opa = 1;
        target.blush = 0; target.wink = 0; target.asym = 0;
        target.ear_lift = 14; target.ear_l = target.ear_r = -10;
        F.look_tx = 0; F.look_ty = -4;
    }
    return target;
}

/* Two pill eyes. Each has its own size (asym), a lid from the top (wink adds to the right one)
   and a visor-colored disc rising from below (smile) that leaves a happy "∩". */
static void draw_eyes(float blink)
{
    float lid_both = fminf(1.0f, F.cur.lid + blink * (1 - F.cur.lid));
    lv_opa_t opa = (lv_opa_t)(255 * F.cur.eye_opa);
    for (int i = 0; i < 2; i++) {
        float s = F.cur.eye_scale * (i == 0 ? 1 + F.cur.asym : 1 - F.cur.asym);
        int w = (int)(EYE_W * s), h = (int)(EYE_H * s);
        // V4: a real head rotation measured 80-122 ms frames (every blink re-renders and turns the
        // whole head), so the tilt is faked: one eye a few px higher than the other.
        int tilt_dy = (int)lroundf(F.cur.tilt * TILT_PX) * (i == 0 ? -1 : 1);
        int cx = EYE_X[i] + (int)F.look_x, cy = EYE_Y + (int)F.look_y + tilt_dy;
        int x = cx - w / 2, y = cy - h / 2;
        lv_obj_set_pos(F.eye[i], x, y);
        lv_obj_set_size(F.eye[i], w, h);
        set_bg_opa(F.eye[i], opa);
        set_shadow_opa(F.eye[i], (lv_opa_t)(150 * F.cur.eye_opa));
        lv_obj_set_pos(F.eye_hi[i], cx + w / 5 - 4, y + h / 6);

        float lid = i == 1 ? fminf(1.0f, lid_both + F.cur.wink * (1 - lid_both)) : lid_both;
        lv_obj_set_pos(F.lid[i], x - 4, 0);
        lv_obj_set_size(F.lid[i], w + 8, (int32_t)(lid * (y + h + 2)));

        int d = (int)(w * 1.6f);
        lv_obj_set_pos(F.mask[i], cx - d / 2, (int32_t)(y + h - F.cur.smile * h * 0.8f));
        lv_obj_set_size(F.mask[i], d, d);
    }
}

/* Ears (V2): each turns around its base (eased pose angle plus quick extras: a random twitch, a
   happy wag, the trick's wiggle, the alarm's shiver) and rises or drops with ear_lift. Each angle
   is a pre-drawn sprite (make_ears); LVGL only hears about a new sprite or position, so still
   ears cost nothing. */
static void draw_ears(const face_look_t *L, bool asleep, float voice, float dt, float hop)
{
    bool calm_idle = !asleep && L->activity == FACE_ACTIVITY_NONE && !L->alarm && F.pat_t <= 0 &&
                     F.trick_t <= 0;
    if (calm_idle && F.t >= F.next_twitch) {
        F.ear_twitch_t[esp_random() % 2] = 0.3f;
        F.next_twitch = F.t + frand(4, 10);
    }
    for (int i = 0; i < 2; i++) {
        float rot = i == 0 ? F.cur.ear_l : F.cur.ear_r;
        float lift = F.cur.ear_lift;
        if (F.ear_twitch_t[i] > 0) {
            F.ear_twitch_t[i] -= dt;
            rot += 14 * sinf((float)M_PI * fmaxf(0, F.ear_twitch_t[i]) / 0.3f);
        }
        float side = i == 0 ? 1.0f : -1.0f;  // the two ears move in opposite phase
        if (F.trick_t > 0) {
            rot += 18 * side * sinf(F.t * 2 * (float)M_PI * 3);
        } else if (L->alarm) {
            rot += 7 * side * sinf(F.t * 2 * (float)M_PI * 6);
        } else if (calm_idle && L->state == FACE_IDLE && L->expression == 1) {
            rot += 5 * side * sinf(F.t * 2 * (float)M_PI * 1.2f);  // happy wag
        }
        if (L->activity == FACE_SPEAKING) {
            lift += 6 * voice;
        }
        int deg = (int)lroundf(rot);
        int lv_deg = i == 0 ? -deg : deg;  // LVGL sense: + = clockwise; the left ear mirrors
        int k = (int)lroundf((float)(lv_deg - EAR_MIN_DEG) / EAR_STEP);
        k = k < 0 ? 0 : (k >= EAR_N ? EAR_N - 1 : k);
        if (!s_ears[k].dsc.data) {
            continue;  // sprites missing (no PSRAM): keep the ears as they are
        }
        // pivot in rig coordinates: the base of each ear inside the head shell
        int pivot_x = 120 + (i == 0 ? 20 : 188) + EAR_PIVOT_X;
        int pivot_y = (int)lroundf(14 + hop + 8 - lift) + EAR_PIVOT_Y;
        int x = pivot_x + s_ears[k].ox, y = pivot_y + s_ears[k].oy;
        if (k != F.ear_set_k[i]) {
            F.ear_set_k[i] = k;
            lv_image_set_src(F.ears[i], &s_ears[k].dsc);
        }
        if (x != F.ear_set_x[i] || y != F.ear_set_y[i]) {
            F.ear_set_x[i] = x;
            F.ear_set_y[i] = y;
            lv_obj_set_pos(F.ears[i], x, y);
        }
    }
}

/* Chest core: breathes (opacity follows a slow sine). The ring of dots keeps the old status jobs:
   voice level, charge fill, low battery, alarm. */
static void draw_chest(const face_look_t *L, bool asleep, float voice)
{
    float br = 0.5f + 0.5f * sinf(F.t * 2 * (float)M_PI * F.cur.breath);
    float level = asleep ? 0.2f + 0.25f * br : 0.45f + 0.55f * br;
    if (L->activity == FACE_SPEAKING) {
        level = fminf(1.0f, 0.5f + 1.5f * voice);
    }
    uint32_t core = (L->alarm || L->state == FACE_LOW_BATTERY) ? C_AMBER : C_TEAL;
    set_bg_color(F.core, core);
    if (!lv_color_eq(lv_obj_get_style_shadow_color(F.core, 0), lv_color_hex(core))) {
        lv_obj_set_style_shadow_color(F.core, lv_color_hex(core), 0);
    }
    set_bg_opa(F.core, (lv_opa_t)(255 * level * F.cur.eye_opa));
    set_shadow_opa(F.core, (lv_opa_t)(200 * level * F.cur.eye_opa));

    for (int i = 0; i < N_RING; i++) {
        uint32_t color = C_TEAL;
        lv_opa_t opa = LV_OPA_20;
        if (L->alarm) {
            color = C_AMBER;
            opa = fmodf(F.t * 4, 2.0f) < 1.0f ? LV_OPA_COVER : LV_OPA_20;
        } else if (asleep) {
            opa = 0;
        } else if (L->activity == FACE_LISTENING) {
            opa = LV_OPA_COVER;
        } else if (L->activity == FACE_THINKING) {  // a light running around the ring
            float d = fabsf(fmodf(F.t * 8.0f, N_RING) - i);
            d = fminf(d, N_RING - d);
            opa = d < 1.5f ? (lv_opa_t)(LV_OPA_20 + (1 - d / 1.5f) * 200) : LV_OPA_20;
        } else if (L->activity == FACE_SPEAKING) {
            opa = i < (int)(voice * 2.5f * N_RING + 0.5f) ? LV_OPA_COVER : LV_OPA_20;
        } else if (L->state == FACE_CHARGING) {  // fills up slowly, then starts over
            int lit = (int)fmodf(F.t * 1.2f, N_RING + 1);
            opa = i < lit ? LV_OPA_COVER : LV_OPA_20;
        } else if (L->state == FACE_LOW_BATTERY) {
            color = C_RED;
            opa = (i == 0 && fmodf(F.t, 1.0f) < 0.5f) ? LV_OPA_COVER : (i == 0 ? LV_OPA_30 : 0);
        }
        set_bg_color(F.ring[i], color);
        set_bg_opa(F.ring[i], opa);
    }
}

#if CONFIG_FIDO_FACE_DEMO
/* Demo: every look in turn, 10 s each, so each state can be seen and measured (the perf line
   names the look). Only the drawing changes: the real state, sleep and timers stay as they are. */
typedef struct {
    const char *name;
    face_look_t look;
} demo_step_t;

static const demo_step_t DEMO[] = {
    {"neutral", {.state = FACE_IDLE}},
    {"happy", {.state = FACE_IDLE, .expression = 1}},
    {"curious", {.state = FACE_IDLE, .expression = 2}},
    {"calm", {.state = FACE_IDLE, .expression = 3}},
    {"tired", {.state = FACE_IDLE, .expression = 4}},
    {"listening", {.state = FACE_IDLE, .activity = FACE_LISTENING}},
    {"thinking", {.state = FACE_IDLE, .activity = FACE_THINKING}},
    {"speaking", {.state = FACE_IDLE, .activity = FACE_SPEAKING, .fake_voice = true}},
    {"confused", {.state = FACE_IDLE, .activity = FACE_CONFUSED}},
    {"affection", {.state = FACE_IDLE, .pat = true}},
    {"sleeping", {.state = FACE_IDLE, .sleeping = true}},
    {"charging", {.state = FACE_CHARGING}},
    {"low_battery", {.state = FACE_LOW_BATTERY}},
    {"alarm", {.state = FACE_IDLE, .alarm = true}},
    {"offline", {.state = FACE_IDLE, .offline = true}},
    {"christmas", {.state = FACE_IDLE, .event = FACE_EVENT_CHRISTMAS}},
    {"birthday", {.state = FACE_IDLE, .event = FACE_EVENT_BIRTHDAY, .expression = 1}},
    {"wander", {.state = FACE_IDLE, .away = true}},
    {"wander_nap", {.state = FACE_IDLE, .away = true, .sleeping = true}},
};

static void demo_next(lv_timer_t *t)
{
    (void)t;
    const demo_step_t *s = &DEMO[F.demo_i];
    F.demo = s->look;
    F.demo_name = s->name;
    F.demo_i = (F.demo_i + 1) % (int)(sizeof DEMO / sizeof DEMO[0]);
    ESP_LOGI(TAG, "demo: %s", s->name);
}
#endif

static void tick(lv_timer_t *timer)
{
    (void)timer;
    int64_t t0 = esp_timer_get_time();

    // M1a: motion follows the real elapsed time, so late frames do not slow the animation down.
    uint32_t now = lv_tick_get();
    uint32_t gap = F.last_tick_ms ? lv_tick_diff(now, F.last_tick_ms) : TICK_MS;
    F.last_tick_ms = now;
    if (gap > s_worst_gap_ms) s_worst_gap_ms = gap;
    const float dt = (gap < MAX_DT_MS ? gap : MAX_DT_MS) / 1000.0f;
    F.frames = dt / (TICK_MS / 1000.0f);
    F.t += dt;
    if (F.t > T_REBASE_S + 60) {
        rebase_time();
    }

    face_look_t L = current_look();
    bool asleep = L.sleeping && L.activity == FACE_ACTIVITY_NONE;
    float voice = F.voice_level;
    if (L.fake_voice) {
        voice = 0.4f * fabsf(sinf(F.t * 11) * sinf(F.t * 2.7f + 1));
    }
    if (L.pat) {
        F.pat_t = 0.5f;
        if (F.t >= F.next_heart_t) {
            spawn_heart();
            F.next_heart_t = F.t + 0.6f;
        }
    }
    tick_idle(dt, asleep);

    face_pose_t target = target_pose(&L, asleep, voice);
    if (F.pat_t > 0) F.pat_t -= dt;
    if (F.trick_t > 0) F.trick_t -= dt;

    F.cur.body_y = approach(F.cur.body_y, target.body_y, 0.12f);
    F.cur.lid = approach(F.cur.lid, target.lid, 0.2f);
    F.cur.smile = approach(F.cur.smile, target.smile, 0.2f);
    F.cur.eye_scale = approach(F.cur.eye_scale, target.eye_scale, 0.15f);
    F.cur.eye_opa = approach(F.cur.eye_opa, target.eye_opa, 0.1f);
    F.cur.breath = approach(F.cur.breath, target.breath, 0.1f);
    F.cur.blush = approach(F.cur.blush, target.blush, 0.12f);
    F.cur.wink = approach(F.cur.wink, target.wink, 0.2f);
    F.cur.asym = approach(F.cur.asym, target.asym, 0.15f);
    F.cur.ear_lift = approach(F.cur.ear_lift, target.ear_lift, 0.18f);
    F.cur.tilt = approach(F.cur.tilt, target.tilt, 0.15f);
    F.cur.ear_l = approach(F.cur.ear_l, target.ear_l, 0.18f);
    F.cur.ear_r = approach(F.cur.ear_r, target.ear_r, 0.18f);

    // Body: the crouch moves the whole character, which redraws most of the screen (~66 ms a frame).
    // So it lands in CROUCH_STEP px steps: two slow frames per crouch instead of ~30 (V3).
    int body = (int)lroundf(F.cur.body_y / CROUCH_STEP) * CROUCH_STEP;
    if (body != F.body_set) {
        F.body_set = body;
        lv_obj_set_y(F.rig, body);
    }

    // Head hops only for the short double-tap trick. Moving the 240x210 head redraws all of it
    // every frame: measured 32-34 ms average when it hopped through petting and the alarm
    // (budget 28), so those now use eyes, cheeks, hearts, ears and the ring instead.
    float hop = 0;
    if (F.trick_t > 0) {
        hop = -fabsf(sinf(F.t * 2 * (float)M_PI * 1.25f)) * 16;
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
        blink = F.blink_t > 0 ? sinf((1 - F.blink_t / 0.26f) * (float)M_PI) : 0;
    }

    // Glances.
    if (L.state == FACE_IDLE && L.activity == FACE_ACTIVITY_NONE && F.t >= F.next_glance &&
        F.sweep_t <= 0 && !asleep) {
        bool center = (esp_random() % 3) == 0;
        F.look_tx = center ? 0 : frand(-20, 20);
        F.look_ty = center ? 0 : frand(-8, 8);
        F.next_glance = F.t + frand(1.5f, 4.0f);
    }
    F.look_x = approach(F.look_x, F.look_tx, 0.18f);
    F.look_y = approach(F.look_y, F.look_ty, 0.18f);

    draw_eyes(blink);

    // Cheeks: amber glow, only when there is something to show.
    for (int i = 0; i < 2; i++) {
        show(F.blush[i], F.cur.blush > 0.02f);
        lv_opa_t b = (lv_opa_t)(230 * F.cur.blush);
        set_bg_opa(F.blush[i], b);
        set_shadow_opa(F.blush[i], b);
    }

    draw_ears(&L, asleep, voice, dt, hop);

    draw_chest(&L, asleep, voice);

    // Timer chip blinks while the alarm rings.
    if (F.alarm) {
        lv_obj_set_style_text_opa(F.chip, fmodf(F.t * 3, 2.0f) < 1.0f ? LV_OPA_COVER : LV_OPA_30,
                                  0);
    }

    bool still = L.activity == FACE_LISTENING || L.activity == FACE_THINKING ||
                 L.activity == FACE_SPEAKING;
    refresh_sky(mood_for(&L, asleep));
    tick_sky(dt, still);
    tick_scene(&L, asleep, dt);
    tick_world(&L, asleep, dt);
    tick_hearts(dt);
    tick_status();

    uint32_t us = (uint32_t)(esp_timer_get_time() - t0);
    if (us > s_worst_tick_us) s_worst_tick_us = us;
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
    // Date-event garland along the top, behind FIDO (D47); painted by tick_event.
    for (int i = 0; i < N_BULBS; i++) {
        float f = i / (float)(N_BULBS - 1);
        int x = (int)(28 + f * 424) - 5, y = (int)(14 + 22 * sinf((float)M_PI * f)) - 5;
        F.bulbs[i] = box(scr, x, y, 10, 10, LV_RADIUS_CIRCLE, 0xFFFFFF);
        show(F.bulbs[i], false);
    }

    // Charging glow on the ground's top edge (V3).
    F.glow = box(scr, 110, 398, 260, 4, 2, C_TEAL);
    lv_obj_set_style_bg_opa(F.glow, 0, 0);
    show(F.glow, false);
    F.sky = SKY_UNKNOWN;
    F.mood_applied = -1;
    F.sky_applied = SKY_UNKNOWN;
    refresh_sky(MOOD_NORMAL);
}

static void build_overlays(lv_obj_t *scr)
{
    // World reactions in front of the sky (V3): sparkles (happy), dots (thinking).
    make_spark();
    for (int i = 0; i < N_SPARKS; i++) {
        F.sparks[i] = lv_image_create(scr);
        lv_image_set_src(F.sparks[i], &F.spark_img);
        lv_obj_set_clickable(F.sparks[i], false);
        show(F.sparks[i], false);
    }
    for (int i = 0; i < N_CONFETTI; i++) {  // birthday confetti (D47), in front of everything
        F.confetti[i] = box(scr, 0, -40, i % 2 ? 6 : 8, i % 2 ? 10 : 6, 1, BULB_BDAY[i % 4]);
        show(F.confetti[i], false);
    }
    for (int i = 0; i < N_THINK_DOTS; i++) {
        F.think[i] = box(scr, 240, 20, 8, 8, LV_RADIUS_CIRCLE, C_TEAL);
        lv_obj_set_style_bg_opa(F.think[i], LV_OPA_80, 0);
        show(F.think[i], false);
    }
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

    // FIDO in the scene (V6): the far FIDO, hidden while the full one is home.
    make_far_sprites();
    F.far = lv_image_create(scr);
    lv_obj_set_clickable(F.far, false);
    show(F.far, false);
    F.far_set_x = F.far_set_y = -1000;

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

    // Body with side vents.
    box(F.rig, 132, 222, 216, 134, 46, C_BODY);
    for (int i = 0; i < 3; i++) {
        box(F.rig, 146, 268 + i * 10, 14, 3, 1, C_DETAIL);
        box(F.rig, 320, 268 + i * 10, 14, 3, 1, C_DETAIL);
    }

    // Chest: a dark round panel, the breathing core, and a ring of 8 status dots (radius 20).
    lv_obj_t *panel = box(F.rig, 240 - 27, 298 - 27, 54, 54, LV_RADIUS_CIRCLE, C_PANEL);
    for (int i = 0; i < N_RING; i++) {
        float a = -(float)M_PI / 2 + i * 2 * (float)M_PI / N_RING;
        F.ring[i] = box(panel, (int)lroundf(27 + 20 * cosf(a)) - 3,
                        (int)lroundf(27 + 20 * sinf(a)) - 3, 6, 6, LV_RADIUS_CIRCLE, C_TEAL);
        lv_obj_set_style_bg_opa(F.ring[i], LV_OPA_20, 0);
    }
    F.core = box(panel, 27 - 9, 27 - 9, 18, 18, LV_RADIUS_CIRCLE, C_TEAL);
    lv_obj_set_style_shadow_color(F.core, lv_color_hex(C_TEAL), 0);
    lv_obj_set_style_shadow_width(F.core, 14, 0);

    // Collar and "F" tag.
    box(F.rig, 196, 212, 88, 20, 10, C_COLLAR);
    lv_obj_t *tag = box(F.rig, 231, 229, 18, 18, 9, C_TAG);
    lv_obj_t *f = lv_label_create(tag);
    lv_label_set_text(f, "F");
    lv_obj_set_style_text_color(f, lv_color_hex(0x7A5410), 0);
    lv_obj_center(f);

    // Ears (V2): sprites in the rig, drawn behind the head, so they can turn past the head's box
    // without making the head group bigger. draw_ears places them on the first tick.
    make_ears();
    for (int i = 0; i < 2; i++) {
        F.ears[i] = lv_image_create(F.rig);
        lv_obj_set_clickable(F.ears[i], false);
        F.ear_set_k[i] = -1;
    }
    F.next_twitch = 5.0f;

    // Head group at (120, 14): shell and visor. It moves as one small area.
    F.head = lv_obj_create(F.rig);
    lv_obj_remove_style_all(F.head);
    lv_obj_set_pos(F.head, 120, 14);
    lv_obj_set_size(F.head, 240, 210);
    lv_obj_set_clickable(F.head, false);
    lv_obj_set_scrollable(F.head, false);
    box(F.head, 8, 56, 224, 150, 58, C_SHELL);
    box(F.head, 88, 69, 64, 3, 1, C_SEAM);                        // forehead seam
    box(F.head, 14, 124, 8, 8, LV_RADIUS_CIRCLE, C_DETAIL);       // side bolts
    box(F.head, 218, 124, 8, 8, LV_RADIUS_CIRCLE, C_DETAIL);

    // Cheeks: amber glows beside the visor, hidden until happy or petted.
    for (int i = 0; i < 2; i++) {
        F.blush[i] = box(F.head, i ? 199 : 15, 163, 26, 14, LV_RADIUS_CIRCLE, C_AMBER);
        lv_obj_set_style_shadow_color(F.blush[i], lv_color_hex(C_AMBER), 0);
        lv_obj_set_style_shadow_width(F.blush[i], 12, 0);
        lv_obj_set_style_bg_opa(F.blush[i], 0, 0);
        lv_obj_set_style_shadow_opa(F.blush[i], 0, 0);
        show(F.blush[i], false);
    }

    // Visor: children are clipped to its rounded shape. Drawing order inside it: eyes,
    // highlights, smile discs, lids (draw_eyes moves them every frame).
    F.visor = box(F.head, 35, 84, 170, 98, 44, C_VISOR);
    lv_obj_set_style_border_color(F.visor, lv_color_hex(C_VISOR_EDGE), 0);
    lv_obj_set_style_border_width(F.visor, 4, 0);
    lv_obj_set_style_clip_corner(F.visor, true, 0);

    for (int i = 0; i < 2; i++) {
        F.eye[i] = box(F.visor, EYE_X[i] - EYE_W / 2, EYE_Y - EYE_H / 2, EYE_W, EYE_H,
                       LV_RADIUS_CIRCLE, C_TEAL);
        lv_obj_set_style_shadow_color(F.eye[i], lv_color_hex(C_TEAL), 0);
        lv_obj_set_style_shadow_width(F.eye[i], 16, 0);
    }
    for (int i = 0; i < 2; i++) {
        F.eye_hi[i] = box(F.visor, EYE_X[i] + 4, EYE_Y - 16, 8, 8, LV_RADIUS_CIRCLE, 0xFFFFFF);
        lv_obj_set_style_bg_opa(F.eye_hi[i], LV_OPA_80, 0);
    }
    for (int i = 0; i < 2; i++) {
        F.mask[i] = box(F.visor, EYE_X[i] - 27, 120, 54, 54, LV_RADIUS_CIRCLE, C_VISOR);
    }
    for (int i = 0; i < 2; i++) {
        F.lid[i] = box(F.visor, EYE_X[i] - 21, 0, 42, 0, 0, C_VISOR);
    }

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

#if CONFIG_FIDO_FACE_DEMO
    ESP_LOGW(TAG, "face demo on: cycling every look (CONFIG_FIDO_FACE_DEMO)");
    demo_next(NULL);
    lv_timer_create(demo_next, 10000, NULL);
#endif
}

/* 2.0: the eyes stay teal in every state; low battery shows in the lids, the amber core and the
   red ring dot (draw_chest). */
void face_set_state(face_state_t state)
{
    F.state = state;
    switch (state) {
    case FACE_CHARGING:
        lv_label_set_text(F.icon, LV_SYMBOL_CHARGE);
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_AMBER), 0);
        break;
    case FACE_LOW_BATTERY:
        lv_label_set_text(F.icon, LV_SYMBOL_BATTERY_1);
        lv_obj_set_style_text_color(F.icon, lv_color_hex(C_RED), 0);
        break;
    default:
        lv_label_set_text(F.icon, "");  // V3: sleep shows in the eyes, ears and night sky, no "z"
        break;
    }
}

void face_set_activity(face_activity_t activity)
{
    F.activity = activity;
    F.voice_level = 0;
    poke();
    face_set_state(F.state);  // V3: confusion shows in the eyes and ears, no "?"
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
    face_set_state(F.state);
}

void face_set_event(face_event_t event)
{
    F.event = event;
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
    (void)first;
    F.sky = sky_for(hour);  // tick() repaints when it changed (refresh_sky)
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
