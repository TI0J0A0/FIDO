#include "face.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "esp_log.h"
#include "esp_random.h"
#include "lvgl.h"

/* Palette from avatar/v1/index.html */
#define C_BG 0x000000      // pure black: AMOLED pixels off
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

#define TICK_MS 33
#define N_SEGS 5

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

static struct {
    /* The body only moves when the look changes (crouch). Moving all 480x480 every frame
       redraws the whole screen and, without tear protection, reads as trembling. Frequent
       motion stays in small areas: the head group, the eye, the ears, the chest. */
    lv_obj_t *rig;
    lv_obj_t *head;
    lv_obj_t *visor, *eye, *eye_hi, *lid, *cheek;
    lv_obj_t *ears[2];
    lv_obj_t *segs[N_SEGS];
    lv_obj_t *icon;  // bolt / battery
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

static float approach(float cur, float target, float rate)
{
    return cur + (target - cur) * rate;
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

/* ------------------------------------------------------------------ touch */

static void on_press(lv_event_t *e)
{
    lv_point_t p;
    lv_indev_get_point(lv_indev_active(), &p);
    int dy = (int)F.cur.body_y;
    const char *region;
    if (p.x >= 128 && p.x <= 352 && p.y >= 70 + dy && p.y <= 220 + dy) {
        region = "head";
        F.pat_t = 1.2f;  // cosmetic only: never changes the operational state
    } else if (p.x >= 132 && p.x <= 348 && p.y > 220 + dy && p.y <= 356 + dy) {
        region = "body";
        F.pat_t = 0.6f;
    } else {
        region = "elsewhere";
    }
    // Look toward the touch.
    F.look_tx = fmaxf(-14, fminf(14, (p.x - 240) / 12.0f));
    F.look_ty = fmaxf(-8, fminf(8, (p.y - 147) / 16.0f));
    F.next_glance = F.t + 1.5f;
    if (F.on_touch) {
        F.on_touch(region);
    }
}

/* ------------------------------------------------------------------ animation */

static void tick(lv_timer_t *timer)
{
    (void)timer;
    const float dt = TICK_MS / 1000.0f;
    F.t += dt;
    face_pose_t target = POSES[F.state];
    if (F.state == FACE_IDLE) {  // the Core's expression modulates idle only (D25)
        switch (F.expression) {
        case 1: target.cheek = 0.35f; break;
        case 2: target.eye_scale = 1.1f; break;
        case 3: target.lid = 0.15f; target.glow_speed = 0.15f; break;
        case 4: target.lid = 0.35f; target.eye_opa = 0.8f; break;
        default: break;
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
    bool asleep = F.sleeping && F.activity == FACE_ACTIVITY_NONE;
    if (asleep) {
        target.lid = 0.9f; target.cheek = 0; target.eye_opa = 0.45f; target.glow_speed = 0.08f;
        F.look_tx = 0; F.look_ty = 6;
    }
    if (F.pat_t > 0) {
        F.pat_t -= dt;
        target.cheek = fmaxf(target.cheek, 0.55f);
        target.lid = fminf(target.lid, 0.1f);
    }

    F.cur.body_y = approach(F.cur.body_y, target.body_y, 0.12f);
    F.cur.lid = approach(F.cur.lid, target.lid, 0.2f);
    F.cur.cheek = approach(F.cur.cheek, target.cheek, 0.2f);
    F.cur.eye_scale = approach(F.cur.eye_scale, target.eye_scale, 0.15f);
    F.cur.eye_opa = approach(F.cur.eye_opa, target.eye_opa, 0.1f);
    F.cur.glow_speed = approach(F.cur.glow_speed, target.glow_speed, 0.1f);

    // Body: only the eased crouch, so it settles and then stays still.
    lv_obj_set_y(F.rig, (int32_t)lroundf(F.cur.body_y));

    // Head hops while patted (small area to redraw).
    float hop = F.pat_t > 0 ? -fabsf(sinf(F.t * 2 * (float)M_PI * 2.5f)) * 8 : 0;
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
    if (F.state == FACE_IDLE && F.activity == FACE_ACTIVITY_NONE && F.t >= F.next_glance) {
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

    // Ears: each twitches on its own rhythm; flat while patted; droopy on low battery.
    for (int i = 0; i < 2; i++) {
        float y = 8;
        if (F.activity == FACE_LISTENING) {
            y -= 12;
        } else if (asleep || F.pat_t > 0 || F.state == FACE_LOW_BATTERY) {
            y += 12;
        } else if (fmodf(F.t + i * 3.1f, i ? 8.3f : 6.7f) < 0.35f) {
            y -= 10;
        }
        lv_obj_set_y(F.ears[i], (int32_t)y);
    }

    // Chest panel: idle scan, charging fill, low-battery blink.
    for (int i = 0; i < N_SEGS; i++) {
        uint32_t color = C_TEAL;
        lv_opa_t opa = LV_OPA_20;
        if (asleep) {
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
}

/* ------------------------------------------------------------------ build */

void face_create(face_touch_cb_t on_touch)
{
    F.on_touch = on_touch;
    F.cur = POSES[FACE_IDLE];
    F.next_blink = 2.0f;
    F.next_glance = 3.0f;

    lv_obj_t *scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, lv_color_hex(C_BG), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_set_scrollable(scr, false);
    lv_obj_add_event_cb(scr, on_press, LV_EVENT_PRESSED, NULL);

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
    lv_label_set_text(F.icon, "");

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
    face_set_state(F.state);  // power icon wins; otherwise "z" while sleeping
}

bool face_is_sleeping(void)
{
    return F.sleeping;
}
