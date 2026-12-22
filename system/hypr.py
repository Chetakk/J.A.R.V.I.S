"""Hyprland (Wayland): what JARVIS asks of the window manager there, through hyprctl. Hyprland 0.57+ takes Lua
dispatchers (`hyprctl dispatch "hl.dsp.window.close({window = 'address:0x...'})"`); system/desktop.py uses these
in place of its X11 calls when ON."""
import glob
import json
import os
import re
import subprocess

ON = bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))


def get(what):
    """hyprctl -j <what> (clients, activewindow, activeworkspace, monitors) as JSON; {} or [] when it fails."""
    try:
        out = subprocess.run(["hyprctl", "-j", what], capture_output=True, text=True, timeout=3).stdout
        return json.loads(out or "null") or {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def dispatch(lua):
    """Run one Lua dispatcher, e.g. "hl.dsp.focus({workspace = '3'})". True if Hyprland said ok."""
    try:
        out = subprocess.run(["hyprctl", "dispatch", lua], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    if out.strip() != "ok":
        print("[hypr] %s: %s" % (lua, out.strip()[:200]))
    return out.strip() == "ok"


def window(fn, address, **args):
    """dispatch hl.dsp.window.<fn>({..., window = 'address:<address>'}); values are numbers, booleans or plain words."""
    args["window"] = "address:%s" % address
    fields = ", ".join("%s = %s" % (k, str(v).lower() if isinstance(v, bool) else v if isinstance(v, (int, float))
                                    else "'%s'" % str(v).replace("\\", "").replace("'", "")) for k, v in args.items())
    return dispatch("hl.dsp.window.%s({%s})" % (fn, fields))


def run(cmd):
    try:
        subprocess.run(cmd, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def shell(*args):
    """caelestia shell <args> (its IPC: lock lock / lock unlock / lock isLocked); its output, or ""."""
    try:
        return subprocess.run(["caelestia", "shell"] + list(args), capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def lock():
    shell("lock", "lock")


def unlock():
    shell("lock", "unlock")
    return not locked()


def locked():
    return shell("lock", "isLocked") == "true"


def screenshot(path, geometry=None):
    """grim: the whole screen (every monitor), or `geometry` (x, y, w, h in Hyprland's layout), to a PNG."""
    region = ["-g", "%d,%d %dx%d" % tuple(geometry)] if geometry else []
    subprocess.run(["grim"] + region + [path], timeout=10, stderr=subprocess.DEVNULL)


# JARVIS's own windows (bar, chat, cards; XWayland, class "Jarvis.py"): floating on every workspace, no border or
# Hyprland animation; no blur, shadow or dim either (each window is bigger than the card it draws, for its glow, and
# Hyprland's blur behind the see-through margin showed as a grey box around every card), never taking the focus as they appear, and the glass's own see-through (not the theme's).
UI_RULE = ("hl.window_rule({ name = 'jarvis-ui', match = { class = '^Jarvis\\\\.py$' }, float = true, pin = true, "
           "decorate = false, no_blur = true, no_shadow = true, no_dim = true, no_anim = true, no_initial_focus = true, "
           "opacity = '1 override', tag = '+jarvis'%s })")  # tag: Caelestia's bar skips it (bar.workspaces.ignoredTags)
_ruled = [None]  # the monitor the rule last named


def add_ui_rule():
    """Hyprland forgets rules added at run time when its config reloads: JARVIS adds it again when its UI starts (and
    hide_over_fullscreen when a window comes out tiled). It names JARVIS's monitor: a new X11 window's first
    position is only honoured on the monitor it opens on, which is otherwise the focused one (the chat aimed at
    the external screen opened on the laptop's, shifted)."""
    m = _jarvis_monitor(get("monitors") or [])
    _ruled[0] = (m or {}).get("name")
    rule = UI_RULE % (", monitor = '%s'" % _ruled[0] if _ruled[0] else "")
    try:
        subprocess.run(["hyprctl", "eval", rule], capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass

_area = [0.0, None]


def _jarvis_monitor(mons):
    """The monitor JARVIS's UI goes on: an external one when connected (the laptop's own panel is eDP), else it."""
    return next((m for m in mons if not m.get("name", "").startswith("eDP")), mons[0] if mons else None)


def usable():
    """(x, y, w, h) in XWayland's coordinates of JARVIS's monitor (external if any) without what bars reserve (Caelestia's: left,
    top, right, bottom), or None.
    Kept 2 s: JARVIS's UI asks while it animates."""
    import time
    if time.time() - _area[0] > 2:
        mons = get("monitors") or []
        m = _jarvis_monitor(mons)
        if m:
            left, top, right, bottom = (m.get("reserved") or [0, 0, 0, 0])[:4]
            scale = m.get("scale") or 1
            # in X11 (XWayland) coordinates: they count from the top left of all the monitors together
            ox, oy = min(n["x"] for n in mons), min(n["y"] for n in mons)
            _area[1] = (m["x"] - ox + left, m["y"] - oy + top, int(m["width"] / scale) - left - right,
                        int(m["height"] / scale) - top - bottom)
        _area[0] = time.time()
    return _area[1]


_wall = [0.0, None]


def wallpaper_uri():
    """Caelestia's wallpaper as a file:// URI (or None), kept 30 s: the bar's frosted glass blurs it, as it blurs
    GNOME's on the desktop."""
    import time
    if time.time() - _wall[0] > 30:
        path = shell("wallpaper", "get")
        _wall[:] = [time.time(), "file://" + path if path.startswith("/") and os.path.isfile(path) else None]
    return _wall[1]


HIDDEN = "special:jarvis-hidden"


def hide_over_fullscreen():
    """Forever, every second: a JARVIS window Hyprland tiled (its config reloaded, so UI_RULE is gone) floats again,
    and while JARVIS's monitor shows a fullscreen app, JARVIS's windows wait on a hidden
    workspace (not drawn, not clickable); after, they come back pinned. Hyprland draws pinned windows over
    fullscreen ones and has no rule against it (GNOME keeps its dock under them)."""
    import time
    while True:
        time.sleep(1)
        try:
            mons = get("monitors") or []
            m = _jarvis_monitor(mons)
            if (m or {}).get("name") != _ruled[0]:  # a monitor came or went: new windows open on the right one
                add_ui_rule()
            ws = (m or {}).get("activeWorkspace", {}).get("id")
            full = any(w.get("id") == ws and w.get("hasfullscreen") for w in get("workspaces") or [])
            for c in get("clients") or []:
                if c.get("class") != "Jarvis.py" or not c.get("mapped"):
                    continue
                away = c["workspace"].get("name") == HIDDEN
                here = next((n for n in mons if n.get("id") == c.get("monitor")), None)
                if m and here and here.get("id") != m.get("id") and not away:
                    # its screen went (asleep, replugged): Hyprland put it on the other one, and it stays there
                    # (a pinned window stays on its workspace's monitor however far it's moved: unpin, move it over, pin)
                    window("pin", c["address"], action="unset")
                    window("move", c["address"], workspace=str(m.get("activeWorkspace", {}).get("id")), follow=False)
                    window("move", c["address"], x=c["at"][0] + m["x"] - here["x"], y=c["at"][1] + m["y"] - here["y"])
                    window("pin", c["address"], action="set")
                    continue
                if "jarvis" not in (c.get("tags") or []):
                    # the config reloaded: UI_RULE and all it set are gone, and a rule added again reaches new windows
                    # only (this one got its border and blur back, a grey box). Set by hand, they outlast later reloads.
                    add_ui_rule()
                    for prop, value in (("decorate", 0), ("no_blur", 1), ("no_shadow", 1), ("no_dim", 1), ("no_anim", 1)):
                        window("set_prop", c["address"], prop=prop, value=str(value))
                    window("tag", c["address"], tag="+jarvis")
                if not c.get("floating") or not (c.get("pinned") or away or full):
                    # tiled or unpinned: Hyprland's config reloaded, which drops UI_RULE (and pins)
                    add_ui_rule()
                    window("float", c["address"], action="set")
                    if not away and not full:
                        window("pin", c["address"], action="set")
                if full and not away:
                    window("pin", c["address"], action="unset")
                    window("move", c["address"], workspace=HIDDEN, follow=False)
                elif not full and away:
                    window("move", c["address"], workspace=str(ws), follow=False)
                    window("pin", c["address"], action="set")
        except Exception as e:  # never let the thread die
            print("[hypr] fullscreen watch: %r" % e)


def not_responding():
    """{(window title, class lowercased)} of the apps Hyprland's "not responding" dialog is up for."""
    found = set()
    for cmdline in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(cmdline, "rb") as f:
                args = f.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if args and os.path.basename(args[0]) == "hyprland-dialog" and "--text" in args:
            m = re.match(r"An application (.*) - (.*?) is not responding\.", args[args.index("--text") + 1])
            if m:
                found.add((m.group(1), m.group(2).lower()))
    return found
