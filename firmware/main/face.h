#pragma once
/*
 * FIDO's face on the 480x480 AMOLED: the avatar v1 character (avatar/README.md, D25)
 * rebuilt from plain LVGL objects.
 *
 * Like the HTML prototype, every look is a small table of numbers (face_pose_t). A timer
 * eases the current numbers toward the target pose, then adds procedural motion:
 * breathing, blinks, glances, the chest scan.
 *
 * Call face_* functions with the BSP display lock held (bsp_display_lock), except from
 * LVGL callbacks, which already run under it.
 */
#include <stdbool.h>

typedef enum {
    FACE_IDLE = 0,
    FACE_CHARGING,
    FACE_LOW_BATTERY,
} face_state_t;

/* What FIDO is doing in a voice turn. Overrides the idle look while active. */
typedef enum {
    FACE_ACTIVITY_NONE = 0,
    FACE_LISTENING,  // button held: ears up, eye wide, chest steady
    FACE_THINKING,   // waiting for the Core: small eye circling, fast chest scan
    FACE_SPEAKING,   // playing the reply: eye and chest follow the voice level
    FACE_CONFUSED,   // something failed (no Wi-Fi, gateway error): "?" and a tilted look
} face_activity_t;

typedef void (*face_touch_cb_t)(const char *region);

void face_create(face_touch_cb_t on_touch);
void face_set_state(face_state_t state);
void face_set_activity(face_activity_t activity);
void face_set_voice_level(float level);  // 0..1, while speaking
/* Expression decided by the Core (neutral, happy, curious, calm, tired). Unknown = neutral. */
void face_set_expression(const char *expression);
/* Sleeping (voice command "vai dormir", D36): eye nearly closed and dim, no blinks or glances,
   ears down, chest dark, a "z". Voice activities still show over it. */
void face_set_sleeping(bool sleeping);
bool face_is_sleeping(void);
