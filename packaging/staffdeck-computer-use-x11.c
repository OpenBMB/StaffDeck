/* StaffDeck Computer Use. One window-scoped operation per X11 connection. */
#include <X11/XKBlib.h>
#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/XTest.h>
#include <X11/extensions/Xcomposite.h>
#include <X11/keysym.h>
#include <xkbcommon/xkbcommon.h>

#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_WINDOWS 256
#define MAX_TEXT 200

static volatile sig_atomic_t stopped;
static int x_error;

static void stop(int signum) {
    (void)signum;
    stopped = 1;
}

static int record_error(Display *display, XErrorEvent *event) {
    (void)display;
    x_error = event->error_code;
    return 0;
}

static int fail(const char *message) {
    fprintf(stderr, "%s\n", message);
    return 1;
}

static void clean_text(char *out, size_t capacity, const char *text) {
    size_t i = 0;
    for (; i + 1 < capacity && text[i]; ++i) {
        unsigned char c = (unsigned char)text[i];
        out[i] = c < 32 || c == 127 ? ' ' : (char)c;
    }
    out[i] = '\0';
}

static unsigned char *property(Display *d, Window w, const char *name, Atom type,
                               int format, long limit, unsigned long *count) {
    Atom atom = XInternAtom(d, name, True);
    if (atom == None) return NULL;
    unsigned char *data = NULL;
    Atom actual;
    int actual_format;
    unsigned long remaining;
    if (XGetWindowProperty(d, w, atom, 0, limit, False, type, &actual, &actual_format,
                           count, &remaining, &data) == Success &&
        actual_format == format && *count && data)
        return data;
    if (data) XFree(data);
    return NULL;
}

typedef struct {
    XWindowAttributes geometry;
    char app[128];
    unsigned long pid;
} Target;

static bool inspect(Display *d, Window w, Target *target) {
    if (!XGetWindowAttributes(d, w, &target->geometry) ||
        target->geometry.map_state != IsViewable || target->geometry.class != InputOutput ||
        target->geometry.override_redirect || w == target->geometry.root)
        return false;
    XClassHint identity = {0};
    if (!XGetClassHint(d, w, &identity)) return false;
    clean_text(target->app, sizeof target->app, identity.res_class ? identity.res_class : "");
    if (identity.res_name) XFree(identity.res_name);
    if (identity.res_class) XFree(identity.res_class);
    if (!target->app[0]) return false;
    unsigned long count;
    unsigned char *pid = property(d, w, "_NET_WM_PID", XA_CARDINAL, 32, 1, &count);
    target->pid = pid ? *(const unsigned long *)pid : 0;
    if (pid) XFree(pid);
    return true;
}

static bool is_panel(Display *d, Window window) {
    unsigned long count;
    unsigned char *data = property(d, window, "_NET_WM_WINDOW_TYPE", XA_ATOM, 32, 8, &count);
    if (!data) return false;
    Atom desktop = XInternAtom(d, "_NET_WM_WINDOW_TYPE_DESKTOP", True);
    Atom dock = XInternAtom(d, "_NET_WM_WINDOW_TYPE_DOCK", True);
    bool panel = false;
    for (unsigned long i = 0; i < count; ++i) {
        Atom type = ((const Atom *)data)[i];
        if (type == desktop || type == dock) panel = true;
    }
    XFree(data);
    return panel;
}

static int list_windows(Display *d, Window root) {
    unsigned long count;
    Window *windows = (Window *)property(d, root, "_NET_CLIENT_LIST", XA_WINDOW, 32,
                                         MAX_WINDOWS, &count);
    if (!windows) {
        Window actual_root, parent;
        unsigned int children;
        if (!XQueryTree(d, root, &actual_root, &parent, &windows, &children))
            return fail("Could not list the local X11 windows.");
        count = children;
    }
    for (unsigned long i = 0; i < count && i < MAX_WINDOWS; ++i) {
        Window window = windows[i];
        Target target;
        if (!inspect(d, window, &target) || is_panel(d, window)) continue;
        char title[241] = "";
        unsigned long size;
        unsigned char *utf8 = property(d, window, "_NET_WM_NAME", AnyPropertyType, 8, 60, &size);
        if (utf8) {
            clean_text(title, sizeof title, (const char *)utf8);
            XFree(utf8);
        } else {
            char *legacy = NULL;
            if (XFetchName(d, window, &legacy) && legacy) {
                clean_text(title, sizeof title, legacy);
                XFree(legacy);
            }
        }
        printf("%lu\t%s\t%lu\t%s\n", window, target.app, target.pid, title);
    }
    if (windows) XFree(windows);
    return 0;
}

static unsigned char color(unsigned long pixel, unsigned long mask) {
    unsigned long value = pixel & mask;
    if (!mask) return 0;
    while (!(mask & 1)) {
        mask >>= 1;
        value >>= 1;
    }
    return (unsigned char)((uint64_t)value * 255 / mask);
}

static int screenshot(Display *d, Window w, const XWindowAttributes *geometry) {
    int width = geometry->width, height = geometry->height;
    if (width <= 0 || height <= 0 || (uint64_t)width * height > 16777216 ||
        geometry->visual->class != TrueColor)
        return fail("The selected window's size or color format cannot be captured.");

    XCompositeRedirectWindow(d, w, CompositeRedirectAutomatic);
    Pixmap pixmap = XCompositeNameWindowPixmap(d, w);
    XImage *image = XGetImage(d, pixmap, geometry->border_width, geometry->border_width,
                              (unsigned int)width, (unsigned int)height, AllPlanes, ZPixmap);
    XFreePixmap(d, pixmap);
    XCompositeUnredirectWindow(d, w, CompositeRedirectAutomatic);
    XUngrabServer(d);
    XSync(d, False);
    if (!image || x_error) {
        if (image) XDestroyImage(image);
        return fail("Could not capture the selected window. Confirm it is visible.");
    }

    int out_width = width, out_height = height;
    while (out_width > 1600 || out_height > 1600 || out_width * out_height > 630000) {
        if (out_width > 1) out_width = (out_width + 1) * 4 / 5;
        if (out_height > 1) out_height = (out_height + 1) * 4 / 5;
    }
    printf("%d %d %d %d\n", width, height, out_width, out_height);
    unsigned char row[1600 * 3];
    for (int y = 0; y < out_height && !stopped; ++y) {
        for (int x = 0; x < out_width; ++x) {
            unsigned long pixel = XGetPixel(image, x * width / out_width, y * height / out_height);
            row[3 * x] = color(pixel, geometry->visual->red_mask);
            row[3 * x + 1] = color(pixel, geometry->visual->green_mask);
            row[3 * x + 2] = color(pixel, geometry->visual->blue_mask);
        }
        if (fwrite(row, 3, (size_t)out_width, stdout) != (size_t)out_width) break;
    }
    XDestroyImage(image);
    return stopped || ferror(stdout);
}

static bool point_in_window(Display *d, Window root, Window selected, int x, int y) {
    Window window = root;
    for (int depth = 0; depth < 32; ++depth) {
        if (window == selected) return true;
        Window child;
        int translated_x, translated_y;
        if (!XTranslateCoordinates(d, root, window, x, y, &translated_x, &translated_y, &child) ||
            child == None)
            return false;
        window = child;
    }
    return false;
}

static bool focused(Display *d, Window selected) {
    Window window;
    int revert;
    XGetInputFocus(d, &window, &revert);
    for (int depth = 0; depth < 32 && window != None && window != PointerRoot; ++depth) {
        if (window == selected) return true;
        Window root, parent, *children = NULL;
        unsigned int count;
        if (!XQueryTree(d, window, &root, &parent, &children, &count)) return false;
        if (children) XFree(children);
        window = parent;
    }
    return false;
}

static int click(Display *d, Window w, const XWindowAttributes *geometry, int argc, char **argv) {
    if (argc != 9) return fail("Invalid click arguments.");
    long width = strtol(argv[5], NULL, 10), height = strtol(argv[6], NULL, 10);
    long x = strtol(argv[7], NULL, 10), y = strtol(argv[8], NULL, 10);
    if (width != geometry->width || height != geometry->height)
        return fail("The window was resized. Capture it again before clicking.");
    if (x < 0 || x >= width || y < 0 || y >= height)
        return fail("The point is outside the selected window.");
    Window root = geometry->root, child;
    int root_x, root_y;
    if (!XTranslateCoordinates(d, w, root, (int)x, (int)y, &root_x, &root_y, &child) ||
        !point_in_window(d, root, w, root_x, root_y))
        return fail("The target point is covered or is outside the visible desktop.");

    Window pointer_root;
    int pointer_x, pointer_y, window_x, window_y;
    unsigned int state;
    unsigned int buttons = Button1Mask | Button2Mask | Button3Mask | Button4Mask | Button5Mask;
    if (!XQueryPointer(d, root, &pointer_root, &child, &pointer_x, &pointer_y,
                       &window_x, &window_y, &state) || (state & buttons) || stopped)
        return fail("The local pointer is not available.");
    if (!XTestFakeMotionEvent(d, XScreenNumberOfScreen(geometry->screen), root_x, root_y, 0))
        return fail("The local pointer could not move.");
    int down = XTestFakeButtonEvent(d, 1, True, 0);
    int up = XTestFakeButtonEvent(d, 1, False, 0);
    return down && up ? 0 : fail("The local click could not be dispatched.");
}

typedef struct {
    KeyCode code;
    bool shift;
} Stroke;

static int type_text(Display *d, Window w, const uint32_t *text, size_t length) {
    if (!focused(d, w))
        return fail("The selected window does not have keyboard focus. Click its input first.");
    XkbStateRec state;
    if (XkbGetState(d, XkbUseCoreKbd, &state) != Success || state.base_mods || state.latched_mods)
        return fail("The local keyboard is busy. Release modifier keys and try again.");
    int min_key, max_key;
    XDisplayKeycodes(d, &min_key, &max_key);
    KeyCode shift_key = XKeysymToKeycode(d, XK_Shift_L);
    Stroke strokes[MAX_TEXT] = {{0}};
    for (size_t i = 0; i < length; ++i) {
        for (unsigned int shift = 0; shift <= 1 && !strokes[i].code; ++shift) {
            if (shift && !shift_key) break;
            unsigned int modifiers = XkbBuildCoreState(
                state.lookup_mods | (shift ? ShiftMask : 0), state.group);
            for (int key = min_key; key <= max_key; ++key) {
                KeySym symbol;
                unsigned int consumed;
                if (XkbLookupKeySym(d, (KeyCode)key, modifiers, &consumed, &symbol) &&
                    xkb_keysym_to_utf32((xkb_keysym_t)symbol) == text[i]) {
                    strokes[i] = (Stroke){.code = (KeyCode)key, .shift = shift != 0};
                    break;
                }
            }
        }
        if (!strokes[i].code)
            return fail("The current X11 keyboard layout cannot type one of these characters.");
    }
    for (size_t i = 0; i < length && !stopped; ++i) {
        if (strokes[i].shift) XTestFakeKeyEvent(d, shift_key, True, 0);
        int down = XTestFakeKeyEvent(d, strokes[i].code, True, 0);
        int up = XTestFakeKeyEvent(d, strokes[i].code, False, 0);
        if (strokes[i].shift) XTestFakeKeyEvent(d, shift_key, False, 0);
        if (!down || !up) return fail("The local keystrokes could not be dispatched.");
    }
    return stopped ? fail("Typing was stopped.") : 0;
}

int main(int argc, char **argv) {
    if (argc < 2) return fail("Expected an X11 operation.");
    signal(SIGTERM, stop);
    uint32_t text[MAX_TEXT];
    size_t length = 0;
    if (!strcmp(argv[1], "type")) {
        uint32_t value;
        int parsed;
        while ((parsed = scanf("%" SCNu32, &value)) == 1 && length < MAX_TEXT)
            text[length++] = value;
        if (parsed != EOF || !length) return fail("Invalid text input.");
    }
    Display *display = XOpenDisplay(NULL);
    if (!display) return fail("Could not connect to the local X11 desktop.");
    XSetErrorHandler(record_error);
    int first, error, major, minor;
    if (!XTestQueryExtension(display, &first, &error, &major, &minor) ||
        !XCompositeQueryExtension(display, &first, &error)) {
        XCloseDisplay(display);
        return fail("The local display needs X11 Composite and XTEST.");
    }

    int result;
    if (!strcmp(argv[1], "list")) {
        result = list_windows(display, DefaultRootWindow(display));
    } else if (argc >= 5) {
        Window window = strtoul(argv[2], NULL, 10);
        Target target;
        XGrabServer(display);
        if (!inspect(display, window, &target) || is_panel(display, window) ||
            strcmp(target.app, argv[3]) || target.pid != strtoul(argv[4], NULL, 10)) {
            result = fail("The approved window changed. List the windows and select it again.");
        } else if (!strcmp(argv[1], "screenshot")) {
            result = screenshot(display, window, &target.geometry);
        } else if (!strcmp(argv[1], "click")) {
            result = click(display, window, &target.geometry, argc, argv);
        } else if (!strcmp(argv[1], "type")) {
            result = type_text(display, window, text, length);
        } else {
            result = fail("Unknown X11 operation.");
        }
        XUngrabServer(display);
    } else {
        result = fail("Select an authorized window first.");
    }
    XSync(display, False);
    XCloseDisplay(display);
    if (!result && x_error && strcmp(argv[1], "list"))
        return fail("The X11 window changed during the operation.");
    return result;
}
