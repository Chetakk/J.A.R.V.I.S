"""GSConnect without GNOME Shell (Hyprland): JARVIS starts GSConnect's service itself and plays the part of GNOME's
notification server (org.gtk.Notifications), which GSConnect sends the phone's notifications to.

On GNOME, gnome-shell owns org.gtk.Notifications; system/notifications.py reads GSConnect's AddNotification calls off
the bus ("<device>|<Android key>" ids, which reply and dismiss need). Elsewhere nobody owns it, so those calls would
fail; here JARVIS owns it, and shows each one through the desktop's own notifications (Caelestia's popups). Those go
out as app "GSConnect (JARVIS)", which system/notifications.py skips (its own), so nothing is counted twice."""
import json
import os
import subprocess
import threading

from gi.repository import Gio, GLib

EXTENSION = os.path.expanduser("~/.local/share/gnome-shell/extensions/gsconnect@andyholmes.github.io")
DAEMON = os.path.join(EXTENSION, "service", "daemon.js")
BUS = "org.gnome.Shell.Extensions.GSConnect"
APP = "GSConnect (JARVIS)"
XML = """<node><interface name="org.gtk.Notifications">
  <method name="AddNotification"><arg type="s" direction="in"/><arg type="s" direction="in"/>
    <arg type="a{sv}" direction="in"/></method>
  <method name="RemoveNotification"><arg type="s" direction="in"/><arg type="s" direction="in"/></method>
</interface></node>"""
SHOWN = os.path.expanduser("~/.local/share/jarvis/phone-popups.json")  # kept so a restart doesn't pop them all up again
_shown = {}  # (app id, notification id) -> (the desktop's notification number, its title and body), to replace or close it


def _load():
    try:
        with open(SHOWN) as f:
            return {tuple(k.split("\n", 1)): (n, tuple(text)) for k, (n, text) in json.load(f).items()}
    except (OSError, ValueError, TypeError):
        return {}


def _save():
    try:
        with open(SHOWN, "w") as f:
            json.dump({"\n".join(k): [n, list(text)] for k, (n, text) in _shown.items()}, f)
    except OSError as e:
        print("[gsconnect] couldn't save the shown notifications: %s" % e)


def _desktop(conn, method, args, reply_type):
    return conn.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                          "org.freedesktop.Notifications", method, args, GLib.VariantType(reply_type),
                          Gio.DBusCallFlags.NONE, 5000, None)


def _call(conn, sender, path, iface, method, params, invocation):
    try:
        if method == "AddNotification":
            app, nid, n = params.unpack()
            text = (str(n.get("title", "")), str(n.get("body", "")))
            same = next((shown for shown in _shown.values() if shown[1] == text), None)
            if same:  # the phone re-sends one each time WhatsApp updates its summary: one popup, not one a resend
                _shown[(app, nid)] = same
            else:
                number = _desktop(conn, "Notify", GLib.Variant("(susssasa{sv}i)", (
                    APP, _shown.get((app, nid), (0,))[0], "phone", *text, [],
                    {"urgency": GLib.Variant("y", 2 if n.get("priority") in ("urgent", "high") else 1)}, -1)), "(u)")
                _shown[(app, nid)] = (number.unpack()[0], text)
        elif method == "RemoveNotification":
            gone = _shown.pop(tuple(params.unpack()), None)
            if gone and all(shown[0] != gone[0] for shown in _shown.values()):  # (another id may share its popup)
                _desktop(conn, "CloseNotification", GLib.Variant("(u)", (gone[0],)), "()")
        _save()
    except GLib.Error as e:
        print("[gsconnect] couldn't show a notification: %s" % e.message)
    invocation.return_value(None)


def _serve():
    ctx = GLib.MainContext()
    ctx.push_thread_default()
    info = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]

    def acquired(conn, name):
        conn.register_object("/org/gtk/Notifications", info, _call, None, None)

    Gio.bus_own_name(Gio.BusType.SESSION, "org.gtk.Notifications", Gio.BusNameOwnerFlags.NONE, acquired, None,
                     lambda conn, name: print("[gsconnect] org.gtk.Notifications is taken: phone notifications "
                                              "go to whoever has it"))
    GLib.MainLoop(ctx).run()


def running():
    return subprocess.run(["busctl", "--user", "status", BUS], capture_output=True).returncode == 0


def start():
    """Serve org.gtk.Notifications and start GSConnect's service (if it's installed and not already running)."""
    if not os.path.exists(DAEMON):
        return
    _shown.update(_load())
    threading.Thread(target=_serve, name="gtk-notifications", daemon=True).start()
    if not running():  # (GNOTIFICATION_BACKEND=gtk: GLib would otherwise use the freedesktop one, losing the ids)
        subprocess.Popen(["gjs", "-m", DAEMON], cwd=EXTENSION, env=dict(os.environ, GNOTIFICATION_BACKEND="gtk"),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        print("[gsconnect] started GSConnect's service")
