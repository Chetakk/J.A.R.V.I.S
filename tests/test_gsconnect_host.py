from unittest import mock

from gi.repository import GLib

from system import gsconnect_host as host


def _add(nid, title, body):
    host._call(None, None, None, None, "AddNotification",
               GLib.Variant("(ssa{sv})", ("g", nid, {"title": GLib.Variant("s", title), "body": GLib.Variant("s", body)})),
               mock.Mock())


def test_a_resent_notification_pops_up_once(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "SHOWN", str(tmp_path / "shown.json"))
    host._shown.clear()
    calls = []
    with mock.patch.object(host, "_desktop", lambda c, m, a, t: calls.append(m) or GLib.Variant("(u)", (7,))):
        _add("a", "WhatsApp", "Rupa: hi")
        _add("a", "WhatsApp", "Rupa: hi")
        _add("b", "WhatsApp", "Rupa: hi")
        assert calls == ["Notify"]
        host._call(None, None, None, None, "RemoveNotification", GLib.Variant("(ss)", ("g", "a")), mock.Mock())
        assert calls == ["Notify"]  # "b" still shows it
        host._call(None, None, None, None, "RemoveNotification", GLib.Variant("(ss)", ("g", "b")), mock.Mock())
        _add("c", "WhatsApp", "Rupa: new")
    assert calls == ["Notify", "CloseNotification", "Notify"]


def test_a_restart_remembers_what_was_shown(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "SHOWN", str(tmp_path / "shown.json"))
    host._shown.clear()
    calls = []
    with mock.patch.object(host, "_desktop", lambda c, m, a, t: calls.append(m) or GLib.Variant("(u)", (7,))):
        _add("a|1", "WhatsApp", "Rupa: hi")
        host._shown.clear()  # JARVIS restarts
        host._shown.update(host._load())
        _add("a|1", "WhatsApp", "Rupa: hi")  # the phone sends it again on reconnect
    assert calls == ["Notify"]
