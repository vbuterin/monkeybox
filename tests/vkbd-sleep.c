/* Persistent zwp_virtual_keyboard_v1: real keymap via libxkbcommon, then sleep. */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>
#include <sys/mman.h>
#include <zwp-virtual-keyboard-unstable-v1-client-protocol.h>

static struct wl_seat *seat;
static struct zwp_virtual_keyboard_manager_v1 *mgr;
static void rh(void *data, struct wl_registry *reg, uint32_t name, const char *iface, uint32_t ver) {
	if (!strcmp(iface, zwp_virtual_keyboard_manager_v1_interface.name))
		mgr = wl_registry_bind(reg, name, &zwp_virtual_keyboard_manager_v1_interface, 1);
	else if (!strcmp(iface, wl_seat_interface.name))
		seat = wl_registry_bind(reg, name, &wl_seat_interface, ver < 7 ? ver : 7);
}
static void rh2(void *a, struct wl_registry *reg, uint32_t name) {}
static const struct wl_registry_listener rl = { rh, rh2 };

int main(void) {
	struct xkb_context *ctx = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
	struct xkb_keymap *km = xkb_keymap_new_from_names(ctx, NULL, XKB_KEYMAP_COMPILE_NO_FLAGS);
	if (!km) { fprintf(stderr, "keymap compile failed\n"); return 1; }
	const char *map = xkb_keymap_get_as_string(km, XKB_KEYMAP_FORMAT_TEXT_V1);
	size_t len = strlen(map);

	struct wl_display *d = wl_display_connect(NULL);
	if (!d) { fprintf(stderr, "no display\n"); return 1; }
	struct wl_registry *r = wl_display_get_registry(d);
	wl_registry_add_listener(r, &rl, NULL);
	wl_display_roundtrip(d);
	if (!mgr || !seat) { fprintf(stderr, "no manager/seat: %p %p\n", (void*)mgr, (void*)seat); return 1; }
	struct zwp_virtual_keyboard_v1 *kb =
		zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(mgr, seat);
	int fd = memfd_create("vkbd-keymap", 0);
	if (write(fd, map, len) < 0) {}
	lseek(fd, 0, SEEK_SET);
	zwp_virtual_keyboard_v1_keymap(kb, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fd, (uint32_t)len);
	if (wl_display_roundtrip(d) < 0) { fprintf(stderr, "keymap rejected\n"); return 1; }
	fprintf(stderr, "vkbd attached (%zu bytes), sleeping\n", len);
	while (1) sleep(3600);
}
