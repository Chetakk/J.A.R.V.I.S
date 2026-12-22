"""system/desktop.py on Hyprland: windows, placing and keys go through hyprctl (system/hypr.py), mocked here."""
import importlib

import pytest

from system import desktop, hypr

CLIENTS = [
    {"address": "0xa", "mapped": True, "title": "Old", "class": "foot", "workspace": {"id": 1}, "focusHistoryID": 1,
     "stableId": "10", "monitor": 0, "at": [100, 50], "size": [500, 400], "pid": 11},
    {"address": "0xb", "mapped": True, "title": "Front", "class": "Code", "workspace": {"id": -98}, "focusHistoryID": 0,
     "stableId": "20", "monitor": 0, "at": [900, 50], "size": [600, 400], "pid": 22},
]
MONITORS = [{"id": 0, "focused": True, "x": 3840, "y": 0, "width": 1920, "height": 1080, "scale": 1,
             "reserved": [60, 10, 10, 10]}]


@pytest.fixture
def hyprland(monkeypatch):
    sent = []
    monkeypatch.setattr(hypr, "ON", True)
    monkeypatch.setattr(hypr, "get", lambda what: {"clients": CLIENTS, "monitors": MONITORS,
                                                    "activewindow": CLIENTS[1]}.get(what, {}))
    monkeypatch.setattr(hypr, "dispatch", lambda lua: sent.append(lua) or True)
    importlib.reload(desktop)
    yield sent
    monkeypatch.undo()
    importlib.reload(desktop)


def test_windows_front_last_and_special_workspace_is_none(hyprland):
    wins = desktop.windows()
    assert [w.title for w in wins] == ["Old", "Front"]
    assert wins[1].workspace is None and wins[0].workspace == 1 and wins[1].wm_class == "code"
    assert [w.title for w in desktop.windows(stacking=False)] == ["Old", "Front"]


def test_left_half_of_the_monitor_without_the_bar(hyprland):
    desktop.place(desktop.windows()[0], "left")
    assert hyprland[-3:] == ["hl.dsp.window.float({action = 'set', window = 'address:0xa'})",
                             "hl.dsp.window.resize({x = 925, y = 1060, window = 'address:0xa'})",
                             "hl.dsp.window.move({x = 3900, y = 10, window = 'address:0xa'})"]


def test_keys_go_to_the_focused_window(hyprland):
    desktop.keys("ctrl+shift+Tab")
    assert hyprland == ["hl.dsp.window.send_shortcut({mods = 'CTRL SHIFT', key = 'Tab', window = 'address:0xb'})"]


def test_maximise_is_fullscreen_maximized(hyprland):
    desktop.set_state(desktop.windows()[0], 1, "_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ")
    assert hyprland == ["hl.dsp.window.fullscreen({mode = 'maximized', action = 'set', window = 'address:0xa'})"]


def test_frozen_is_what_hyprlands_dialog_names(hyprland, monkeypatch):
    monkeypatch.setattr(hypr, "not_responding", lambda: {("Front", "code")})
    assert [w.title for w in desktop.unresponsive(desktop.windows())] == ["Front"]


def test_click_moves_clicks_and_moves_back(hyprland, monkeypatch):
    ran = []
    monkeypatch.setattr(hypr, "get", lambda what: {"x": 5, "y": 6} if what == "cursorpos" else {})
    monkeypatch.setattr(hypr, "run", ran.append)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
    desktop.click(4000, 300, button=3)
    assert hyprland == ["hl.dsp.cursor.move({x = 4000, y = 300})", "hl.dsp.cursor.move({x = 5, y = 6})"]
    assert ran == [["wlrctl", "pointer", "click", "right"]]


def test_a_jarvis_window_left_on_the_laptop_goes_back_to_the_external_screen(monkeypatch):
    mons = [{"id": 0, "name": "eDP-1", "x": 3840, "y": 0, "activeWorkspace": {"id": 1}},
            {"id": 1, "name": "HDMI-A-1", "x": 5760, "y": 0, "activeWorkspace": {"id": 2}}]
    bar = {"address": "0xj", "class": "Jarvis.py", "mapped": True, "monitor": 0, "at": [5446, 984], "floating": True,
           "pinned": True, "tags": ["jarvis"], "workspace": {"id": 1, "name": "1"}}
    sent = []
    monkeypatch.setattr(hypr, "_ruled", ["HDMI-A-1"])
    monkeypatch.setattr(hypr, "get", lambda what: {"monitors": mons, "clients": [bar], "workspaces": []}.get(what, {}))
    monkeypatch.setattr(hypr, "dispatch", lambda lua: sent.append(lua) or True)

    def once(s):  # one round of the loop, then stop it
        if getattr(once, "done", False):
            raise SystemExit
        once.done = True
    monkeypatch.setattr("time.sleep", once)
    with pytest.raises(SystemExit):
        hypr.hide_over_fullscreen()
    assert sent == ["hl.dsp.window.pin({action = 'unset', window = 'address:0xj'})",
                    "hl.dsp.window.move({workspace = '2', follow = false, window = 'address:0xj'})",
                    "hl.dsp.window.move({x = 7366, y = 984, window = 'address:0xj'})",
                    "hl.dsp.window.pin({action = 'set', window = 'address:0xj'})"]
