/* Fixed Copy/Paste requests on the caller's compositor, never an input service. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <strings.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>
#include "foreign-toplevel.h"
#include "virtual-keyboard.h"

static struct wl_seat *seat;
static struct zwp_virtual_keyboard_manager_v1 *manager;
static struct zwlr_foreign_toplevel_manager_v1 *toplevels;
static uint32_t seat_id, manager_id, toplevels_id;
static int global_lost;
/* Which window has activation decides which chord is a Copy: terminals bind
   the semantic XF86Copy/XF86Paste keys, everything else the Ctrl chords. The
   guest desktop's own keyboard shortcut never sees which guest window is
   focused, so this is the only place the two chords can be told apart. */
#define MAX_TOPLEVELS 64
static int toplevels_seen;
static char activated_app[128];
static void global(void *data, struct wl_registry *registry, uint32_t id,
                   const char *interface, uint32_t version) {
    (void)data; (void)version;
    if (!global_lost && !seat && version >= 1 && !strcmp(interface, "wl_seat")) {
        seat = wl_registry_bind(registry, id, &wl_seat_interface, 1);
        seat_id = id;
    }
    if (!global_lost && !manager && version >= 1 && !strcmp(interface, "zwp_virtual_keyboard_manager_v1")) {
        manager = wl_registry_bind(registry, id, &zwp_virtual_keyboard_manager_v1_interface, 1);
        manager_id = id;
    }
    if (!global_lost && !toplevels && version >= 1 &&
        !strcmp(interface, "zwlr_foreign_toplevel_manager_v1")) {
        toplevels = wl_registry_bind(registry, id, &zwlr_foreign_toplevel_manager_v1_interface, 1);
        toplevels_id = id;
    }
}
static void removed(void *data, struct wl_registry *registry, uint32_t id) {
    (void)data; (void)registry;
    if (id == seat_id && seat) { global_lost = 1; wl_seat_destroy(seat); seat = NULL; }
    if (id == manager_id && manager) {
        global_lost = 1;
        zwp_virtual_keyboard_manager_v1_destroy(manager); manager = NULL;
    }
    if (id == toplevels_id && toplevels) {
        zwlr_foreign_toplevel_manager_v1_destroy(toplevels); toplevels = NULL;
    }
}
static const struct wl_registry_listener listener = {global, removed};
struct toplevel_state {
    struct zwlr_foreign_toplevel_handle_v1 *handle;
    char app_id[128];
    int activated;
};
static struct toplevel_state toplevel[MAX_TOPLEVELS];
static void handle_app_id(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle,
                          const char *app_id) {
    (void)handle;
    struct toplevel_state *state = data;
    snprintf(state->app_id, sizeof state->app_id, "%s", app_id);
}
static void handle_title(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle,
                         const char *title) {
    (void)data; (void)handle; (void)title;
}
static void handle_output_enter(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle,
                                struct wl_output *output) {
    (void)data; (void)handle; (void)output;
}
static void handle_output_leave(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle,
                                struct wl_output *output) {
    (void)data; (void)handle; (void)output;
}
static void handle_state(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle,
                         struct wl_array *state) {
    (void)handle;
    struct toplevel_state *toplevel_state = data;
    uint32_t *value;
    toplevel_state->activated = 0;
    wl_array_for_each(value, state) {
        if (*value == ZWLR_FOREIGN_TOPLEVEL_HANDLE_V1_STATE_ACTIVATED) toplevel_state->activated = 1;
    }
}
static void handle_done(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle) {
    (void)handle;
    struct toplevel_state *state = data;
    if (state->activated && state->app_id[0]) {
        snprintf(activated_app, sizeof activated_app, "%s", state->app_id);
    }
}
static void handle_closed(void *data, struct zwlr_foreign_toplevel_handle_v1 *handle) {
    struct toplevel_state *state = data;
    zwlr_foreign_toplevel_handle_v1_destroy(handle);
    state->handle = NULL;
    state->app_id[0] = 0;
}
static const struct zwlr_foreign_toplevel_handle_v1_listener handle_listener = {
    .title = handle_title,
    .app_id = handle_app_id,
    .output_enter = handle_output_enter,
    .output_leave = handle_output_leave,
    .state = handle_state,
    .done = handle_done,
    .closed = handle_closed,
};
static void manager_toplevel(void *data, struct zwlr_foreign_toplevel_manager_v1 *manager_,
                             struct zwlr_foreign_toplevel_handle_v1 *handle) {
    (void)data; (void)manager_;
    if (toplevels_seen >= MAX_TOPLEVELS) {
        zwlr_foreign_toplevel_handle_v1_destroy(handle);
        return;
    }
    toplevel[toplevels_seen].handle = handle;
    toplevel[toplevels_seen].app_id[0] = 0;
    toplevel[toplevels_seen].activated = 0;
    zwlr_foreign_toplevel_handle_v1_add_listener(handle, &handle_listener,
                                                 &toplevel[toplevels_seen]);
    toplevels_seen++;
}
static void manager_finished(void *data, struct zwlr_foreign_toplevel_manager_v1 *manager_) {
    (void)data; (void)manager_;
}
static const struct zwlr_foreign_toplevel_manager_v1_listener manager_listener = {
    .toplevel = manager_toplevel,
    .finished = manager_finished,
};
/* Terminals keep Ctrl+C for SIGINT and bind the semantic Copy/Paste keys. */
static int terminal(const char *app_id) {
    static const char *const ids[] = {
        "foot", "footclient", "kitty", "alacritty", "wezterm", "ghostty", "konsole",
        "terminator", "tilix", "xterm", "rxvt", "st-", "urxvt", "gnome-terminal",
        "org.gnome.Console", "kgx", "com.raggesilver.BlackBox", "tmux", NULL,
    };
    for (int i = 0; ids[i]; i++) {
        if (strcasestr(app_id, ids[i])) return 1;
    }
    return 0;
}
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    int cut = !strcmp(argv[1], "cut");
    int copy = !strcmp(argv[1], "copy") || !strcmp(argv[1], "copy-foot");
    int foot = !strcmp(argv[1], "copy-foot") || !strcmp(argv[1], "paste-foot");
    if (!copy && !cut && strcmp(argv[1], "paste") && !foot) return 2;
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) return 1;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !seat || !manager) return 1;
    if (toplevels) {
        zwlr_foreign_toplevel_manager_v1_add_listener(toplevels, &manager_listener, NULL);
        /* Toplevels and their state arrive right after the bind; a missing
           protocol (or compositor) simply leaves the chord unchanged. */
        for (int i = 0; i < 3 && !activated_app[0]; i++) {
            if (wl_display_roundtrip(display) < 0) break;
        }
    }
    struct xkb_context *context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    if (!context) return 1;
    struct xkb_rule_names names = {.rules="evdev", .model="pc105", .layout="us"};
    struct xkb_keymap *map = xkb_keymap_new_from_names(context, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
    if (!map) return 1;
    char *text = xkb_keymap_get_as_string(map, XKB_KEYMAP_FORMAT_TEXT_V1);
    FILE *file = tmpfile();
    if (!text || !file) return 1;
    size_t size = strlen(text) + 1;
    if (fwrite(text, 1, size, file) != size || fflush(file)) return 1;
    struct zwp_virtual_keyboard_v1 *keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(manager, seat);
    zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fileno(file), size);
    if (wl_display_roundtrip(display) < 0 || global_lost) return 1;
    xkb_mod_index_t ctrl = xkb_keymap_mod_get_index(map, XKB_MOD_NAME_CTRL);
    if (ctrl == XKB_MOD_INVALID || ctrl >= 32) return 1;
    /* Standard evdev codes with a complete, stable keymap (not wtype's tiny
       per-command map, which reuses keycode 1 for unrelated keys). */
    /* evdev KEY_COPY/KEY_PASTE map to XF86Copy/XF86Paste in the full map.
       Foot binds those semantic keys without modifiers; never send SIGINT. */
    if (!foot && !cut && terminal(activated_app)) foot = 1;
    const char *diagnostics = getenv("MBOX_DIAGNOSTICS");
    if (diagnostics && !strcmp(diagnostics, "1")) {
        fprintf(stderr, "mbox diag [clipboard-key] app=%s chord=%s\n",
                activated_app[0] ? activated_app : "(none)", foot ? "semantic" : "ctrl");
    }
    uint32_t code = foot ? (copy ? 133 : 135) : (cut ? 45 : copy ? 46 : 47);
    zwp_virtual_keyboard_v1_modifiers(keyboard, foot ? 0 : 1u << ctrl, 0, 0, 0);
    zwp_virtual_keyboard_v1_key(keyboard, 0, code, WL_KEYBOARD_KEY_STATE_PRESSED);
    zwp_virtual_keyboard_v1_key(keyboard, 0, code, WL_KEYBOARD_KEY_STATE_RELEASED);
    zwp_virtual_keyboard_v1_modifiers(keyboard, 0, 0, 0, 0);
    if (wl_display_roundtrip(display) < 0 || global_lost) return 1;
    zwp_virtual_keyboard_v1_destroy(keyboard);
    wl_display_roundtrip(display);
    fclose(file); free(text); xkb_keymap_unref(map); xkb_context_unref(context);
    wl_display_disconnect(display);
    return 0;
}
