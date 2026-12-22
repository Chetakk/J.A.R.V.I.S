"""JARVIS UI: a glass voice bar with the orb at its left (ui/bar.py), a chat panel and a top-right tray icon.

GTK 3 is already part of the system, so this adds no downloads. The orb only animates while
JARVIS is busy; when idle nothing is redrawn.
"""
import collections
import json
import math
import os
import re
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402
try:  # the tray icon; a machine without it still runs JARVIS, with no tray icon
    gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3  # noqa: E402
except (ValueError, ImportError):
    try:  # newer Ubuntu has only Ayatana's, the same API (its typelib may be in ~/.local/share/jarvis/typelib: jarvis.py)
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator3  # noqa: E402
    except (ValueError, ImportError):
        AppIndicator3 = None
import cairo  # noqa: E402

from system.browser import on_link  # noqa: E402
from system.terminal import RUN_DIR  # noqa: E402
from voice.level import level as mic_level  # noqa: E402

STATE_FILE = os.path.expanduser("~/.local/share/jarvis/ui.json")
LABELS = {"idle": "Ready", "listening": "Listening…", "thinking": "Thinking…", "claude": "Asking Claude…",
          "speaking": "Speaking…", "off": "Voice off", "starting": "Starting…"}
ANIMATED = {"listening", "thinking", "claude", "speaking", "starting"}
MUTED = {"voice": "voice muted", "speaker": "speaker muted", "mic": "not listening"}
LONG_CLAUDE = 10  # seconds of Claude before the dock comes back
ORB_FADE = 0.3  # seconds the orb takes to cross-fade from one state to the next
CLAUDE_RGB = (0.85, 0.47, 0.34)  # Claude's warm orange, as in the chat bubbles
PANEL_W, PANEL_H = 390, 640
GLOW = 12  # the .panel margin: transparent room round the chat and cards for their glow, like the bar's
CHAT_KEEP = 200  # messages kept in the panel
HISTORY_FILE = os.path.expanduser("~/.local/share/jarvis/chat.json")
HISTORY_KEEP = 50  # messages saved for after a restart (not the "heard" lines)
TIME_GAP = 600  # a quiet gap this long (seconds) puts the time in the chat

CSS = b"""
.panel { background-color: rgba(255, 255, 255, 0.05); border-radius: 16px; margin: 12px;
         background-image: linear-gradient(to bottom, rgba(255, 255, 255, 0.09), rgba(255, 255, 255, 0) 90px);
         border: 1px solid rgba(255, 255, 255, 0.30); border-top-color: rgba(255, 255, 255, 0.42);
         border-bottom-color: rgba(255, 255, 255, 0.18);
         box-shadow: 0 0 12px rgba(255, 255, 255, 0.10), 0 0 3px rgba(255, 255, 255, 0.12); }
.panel * { font-size: 11pt; }
.panel scrolledwindow, .panel viewport, .panel list { background-color: transparent; }
.panel entry { background-color: rgba(255, 255, 255, 0.07); color: #f2f2f2; border-radius: 12px;
               border: 1px solid rgba(255, 255, 255, 0.16); box-shadow: none;
               padding: 7px 12px; min-height: 20px; }
.panel entry:focus { border-color: rgba(255, 255, 255, 0.34); }
.panel scrolledwindow undershoot.top, .panel scrolledwindow undershoot.bottom { background: none; }
.panel scrollbar slider { background-color: rgba(255, 255, 255, 0.22); min-width: 4px; }
.title { color: #f4f4f4; font-weight: bold; font-size: 11pt; }
.status { color: rgba(255, 255, 255, 0.5); font-size: 9.5pt; }
.header { padding: 0 4px 8px 4px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); }
.dot { color: rgba(255, 255, 255, 0.35); font-size: 9pt; }
.dot.live { color: #ffffff; }
.bubble { border-radius: 13px; padding: 6px 11px; }
.bubble label selection { background-color: rgba(255, 255, 255, 0.28); }
.you { background-color: rgba(255, 255, 255, 0.24); color: #f6f6f6; border-bottom-right-radius: 4px; }
.jarvis { background-color: rgba(20, 21, 24, 0.38); color: #f2f2f2;
          border: 1px solid rgba(255, 255, 255, 0.09); border-bottom-left-radius: 4px; }
.claude { background-color: rgba(217, 119, 87, 0.10); border: 1px solid rgba(217, 119, 87, 0.30);
          border-bottom-left-radius: 4px; }
.you label { color: #f6f6f6; }
.jarvis label { color: #f2f2f2; }
.claude label { color: #f2e6e1; }
.sender { color: #e08a6d; font-size: 8.5pt; font-weight: bold; }
.heard { color: rgba(255, 255, 255, 0.4); font-style: italic; font-size: 9pt; }
.sys { color: rgba(255, 255, 255, 0.45); font-size: 9pt; }
.time { color: rgba(255, 255, 255, 0.38); font-size: 8.5pt; }
.typing label { color: rgba(255, 255, 255, 0.75); }
.panel expander arrow { color: rgba(255, 255, 255, 0.4); min-width: 12px; min-height: 12px; }
.panel button.jump { background: rgba(36, 38, 44, 0.92); background-image: none; color: #f2f2f2; border-radius: 12px;
                     border: 1px solid rgba(255, 255, 255, 0.22); box-shadow: none; padding: 2px 12px; min-height: 0; }
.panel button.jump label { font-size: 9.5pt; }
"""
# ui.look in settings.yaml: "glass" (the default above, glowing glass like the bar), "smoke" (the same glass with a
# dark tint under it, so white text stays readable over a bright page) or "solid" (dark and opaque).
LOOK_CSS = {"smoke": b".panel { background-color: rgba(16, 17, 20, 0.40); }",
            "solid": b"""
.panel { background-color: rgba(30, 31, 34, 0.985); border-color: rgba(255, 255, 255, 0.12); }
.you { background-color: rgba(255, 255, 255, 0.16); }
.jarvis { background-color: rgba(255, 255, 255, 0.05); }
"""}
# The orb's glass for each look: centre and edge colours, sheen, rim when idle / active.
ORB_LOOK = {"glass": ((1, 1, 1, 0.08), (1, 1, 1, 0.02), 0.09, (0.26, 0.42)),  # clear glass, no tint
            "smoke": ((1, 1, 1, 0.08), (1, 1, 1, 0.02), 0.09, (0.26, 0.42)),  # the orb stays clear glass
            "solid": ((0.34, 0.34, 0.36, 0.95), (0.11, 0.11, 0.12, 0.90), 0.09, (0.22, 0.45))}

# Tray icons: white/grey rings, one per state, plus the two that say what's muted. A slash through the ring
# means you won't hear JARVIS (its voice muted, or the speaker muted); grey means it can't hear you (mic muted).
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" viewBox="0 0 22 22">
<circle cx="11" cy="11" r="8.5" fill="none" stroke="#{ring}" stroke-width="1.6" {dash}/>
<circle cx="11" cy="11" r="{core}" fill="#{fill}"/>{slash}</svg>"""
SLASH = ('<line x1="4.6" y1="17.4" x2="17.4" y2="4.6" stroke="#{ring}" stroke-width="2.2" '
         'stroke-linecap="round"/>')
DEAF = dict(ring="777777", fill="777777")  # the microphone is muted: JARVIS can't hear you at all
ICONS = {"idle": dict(ring="bbbbbb", core=2.6, fill="ffffff", dash=""),
         "listening": dict(ring="ffffff", core=4.2, fill="ffffff", dash=""),
         "thinking": dict(ring="ffffff", core=2.6, fill="bbbbbb", dash='stroke-dasharray="4 3"'),
         "claude": dict(ring="e08a6d", core=3.4, fill="e08a6d", dash='stroke-dasharray="2 2"'),
         "speaking": dict(ring="ffffff", core=3.6, fill="ffffff", dash=""),
         "off": dict(ring="777777", core=2.2, fill="777777", dash=""),
         "starting": dict(ring="999999", core=2.2, fill="999999", dash='stroke-dasharray="1 3"')}


def bar_mode(claude_for, active, chat, lingering, cards, compact, stay=False):
    """The voice bar: "full" (the dock is hidden), "compact" (the orb in the corner, the dock back) or "hidden".
    compact: it never leaves the corner; stay ("always on"): it goes back to the corner when idle instead of going."""
    if compact or claude_for > LONG_CLAUDE:
        return "compact"  # compact mode is ticked, or a long Claude run mustn't keep the dock away for minutes
    if active or chat or lingering:
        return "full"
    return "compact" if cards or stay else "hidden"


def stamp(at, now=None):
    """The time put in the chat after a quiet gap: "14:32", "Yesterday 14:32", "Mon 9 Nov 14:32"."""
    day = lambda t: time.localtime(t)[:3]  # noqa: E731
    now = time.time() if now is None else now
    clock = time.strftime("%H:%M", time.localtime(at))
    if day(at) == day(now):
        return clock
    return ("Yesterday " if day(at) == day(now - 86400) else time.strftime("%a %-d %b ", time.localtime(at))) + clock


def _markup(text):
    """A chat line as markup by the card's formatter (**bold**, `code`, [links](...)), or None if it won't parse."""
    from ui.card import _inline  # ui.card imports this module
    markup = _inline(text)
    try:
        Pango.parse_markup(re.sub(r"</?a\b[^>]*>", "", markup), -1, "\0")  # <a href> is the label's, not Pango's
    except GLib.Error:
        return None  # "**a *b** c*" and the like: shown as it was typed
    return markup


def _selection(label):
    """(start, end) of what's selected in a label, or None. GTK gives (selected?, start, end): Ctrl+C read it as
    (start, end), so it copied the wrong part of a message, or nothing."""
    ok, start, end = label.get_selection_bounds()
    return (min(start, end), max(start, end)) if ok and start != end else None


def _icon_name(state, silent, deaf):
    """The tray icon for a state and what's muted; _build_tray writes one SVG per combination."""
    return "jarvis-%s%s%s" % (state, "-silent" if silent else "", "-deaf" if deaf else "")


def screen_area(work=True, below=0):
    """The screen JARVIS's windows go on: monitor 0's work area (work=False: all of it). On Hyprland, the focused
    monitor without Caelestia's bar and border (XWayland doesn't know they're there); `below` is added to its
    height there, so a window placed by the whole-screen sum (the bar, half in GNOME's dock) sits just above them."""
    from system import hypr
    area = hypr.usable() if hypr.ON else None
    if area:  # (8 px in from each side: clear of Caelestia's rounded frame)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = area[0] + 8, area[1], area[2] - 16, area[3] + below
        return rect
    mon = Gdk.Display.get_default().get_monitor(0)
    return mon.get_workarea() if work else mon.get_geometry()


def _make_transparent(win):
    screen = win.get_screen()
    visual = screen.get_rgba_visual()
    if visual and screen.is_composited():
        win.set_visual(visual)
    win.set_app_paintable(True)


def _clear(cr):
    cr.set_source_rgba(0, 0, 0, 0)
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)


def _bump(p, a, b):
    """0 -> 1 -> 0 as p goes from a to b; 0 outside."""
    q = (p - a) / (b - a)
    return math.sin(math.pi * q) if 0 < q < 1 else 0.0


def _ease(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


PEEK = ((0, 0), (0.25, 1), (0.5, 1), (0.62, 0.5), (0.8, 0.5), (1, 0))  # how far off to the side, over the peek


def eye_look(layers, r, t, beat):
    """The idle eyes' look for `layers` [(mood, strength 0..1, style)], as numbers that blend: moves and sizes add
    up, scales multiply, so any mix (one dance move fading into the next, a talk mood over the music, falling
    asleep) changes smoothly. The moods: from talk happy ^ ^ that bounce, sad drooping lids and a slow sigh, angry
    lids slanting in with a tremble, stressed small darting eyes and a sweat drop; from music, with headphones on,
    the dance and sway moves; from the computer busy squinting and scanning as if reading (straining sweats too), hot
    drooping and wobbling with a sweat drop, squeezed pressed thin and fidgety, sleepy half shut with z's; and asleep
    (voice off): closed ‿ ‿ breathing slowly."""
    L = dict(dx=0.0, dy=0.0, ew=1.0, eh=1.0, gap=1.0, bright=1.0, inner=0.0, outer=0.0, up=0.0, down=0.0, tilt=0.0,
             phones=0.0, drop=0.0, zz=0.0, notes=0.0, shades=0.0, wink=0.0, heart=0.0, sparkle=0.0, peek=0.0,
             band=0.0, swirl=0.0, coffee=0.0, worry=0.0)
    lift = [0.0, 0.0]
    roam = 1 - min(1.0, sum(k for mood, k, _s in layers if mood == "watching"))  # watching the pointer: no darting
    for mood, k, style in layers:
        if not mood or k <= 0:
            continue
        if mood == "happy":
            L["dy"] -= r * 0.05 * abs(math.sin(t * 5)) * k
            L["up"] += k
        elif mood == "sad":  # a slow sigh: sinking a little, then back
            L["dy"] += r * (0.05 + 0.025 * (0.5 - 0.5 * math.cos(t * 1.4))) * k
            L["outer"] += 0.5 * k
            L["bright"] *= 1 - 0.3 * k
        elif mood == "angry":
            L["dx"] += r * 0.02 * math.sin(t * 45) * k
            L["inner"] += 0.55 * k
        elif mood == "confident":  # a job done: shades slide down, head cocked a little, a slow cool nod
            L["shades"] = max(L["shades"], k)
            L["tilt"] += 0.09 * k
            L["dy"] += r * 0.025 * math.sin(t * 1.6) * k
            L["outer"] += 0.2 * k
        elif mood == "wink":  # the idle tricks get their progress 0..1 as `style`
            L["wink"] = max(L["wink"], k * min(1.0, 3 * _bump(style, 0, 1)))
        elif mood == "yawn":  # squeezing shut while stretching tall, then a slow blink
            a = _bump(style, 0.0, 0.7)
            L["eh"] *= (1 + 0.6 * a * k) * (1 - 0.9 * _bump(style, 0.75, 1.0) * k)
            L["ew"] *= 1 - 0.15 * a * k
            L["up"] += k * min(1.0, 1.6 * _bump(style, 0.15, 0.7))
            L["dy"] -= r * 0.05 * a * k
        elif mood == "look":  # wandering to each corner and back, curious
            e = _ease(min(style / 0.15, (1 - style) / 0.15)) * k * roam
            L["dx"] += r * 0.14 * math.sin(2 * math.pi * style) * e
            L["dy"] -= r * 0.08 * math.sin(4 * math.pi * style) * e
        elif mood == "bored":  # lids half down, the eyes rolling up and over once
            e = _ease(min(style / 0.2, (1 - style) / 0.2)) * k
            L["inner"] += 0.45 * e
            L["outer"] += 0.45 * e
            ang, roll = math.pi * max(0.0, min(1.0, (style - 0.35) / 0.4)), _bump(style, 0.35, 0.75) * k
            L["dx"] += r * 0.07 * math.cos(ang) * roll
            L["dy"] -= r * 0.08 * math.sin(ang) * k
        elif mood == "heart":
            L["heart"] = max(L["heart"], k * min(1.0, 4 * _bump(style, 0, 1)))
        elif mood == "sparkle":
            L["sparkle"] = max(L["sparkle"], k * min(1.0, 3 * _bump(style, 0, 1)))
        elif mood == "peek":  # sliding off the side, peeking back in with one eye, then home
            i = next(n for n in range(1, len(PEEK)) if style <= PEEK[n][0])
            (a0, f0), (a1, f1) = PEEK[i - 1], PEEK[i]
            L["dx"] += r * 1.4 * (f0 + (f1 - f0) * _ease((style - a0) / (a1 - a0))) * k
            L["peek"] = max(L["peek"], k)
        elif mood == "dozing":  # slowly drooping shut, then jolting awake
            sink = _ease(style / 0.7) if style < 0.72 else 0.0
            jolt = _bump(style, 0.72, 0.9)
            L["eh"] *= (1 - 0.85 * sink * k) * (1 + 0.35 * jolt * k)
            L["dy"] += r * (0.05 * sink - 0.04 * jolt) * k
        elif mood == "concerned":  # you've worked too long: wide eyes looking up at you under worried brows
            L["worry"] = max(L["worry"], k)
            L["eh"] *= 1 + 0.1 * k
            L["tilt"] += 0.1 * k
            L["dy"] -= r * (0.03 + 0.04 * _bump(t % 6 / 6, 0.7, 1.0)) * k
        elif mood == "hustle":  # on a roll: headband on, eyes set, a quick nod at each request (style: secs since)
            L["band"] = max(L["band"], k)
            L["eh"] *= 1 - 0.2 * k
            L["inner"] += 0.35 * k
            L["dy"] += r * 0.08 * _bump(style or 9.0, 0, 0.5) * k
        elif mood == "worn":  # worn out: droopy, uneven, swirly eyes; shakes it off at the end (style: secs left)
            left = 9.0 if style is None else style
            L["swirl"] = max(L["swirl"], k * max(0.0, min(1.0, (left - 0.4) / 1.0)))
            L["outer"] += 0.4 * k
            L["eh"] *= 1 - 0.3 * k
            L["dy"] += r * 0.04 * k
            lift[0] += r * 0.05 * k
            L["dx"] += r * 0.08 * math.sin(t * 40) * _bump(left, 0.0, 1.6) * k
        elif mood == "late":  # working past midnight: half-shut eyes and a steaming coffee
            L["dy"] += r * 0.03 * k
            L["inner"] += 0.45 * k
            L["outer"] += 0.45 * k
            L["bright"] *= 1 - 0.15 * k
            L["coffee"] = max(L["coffee"], k)
        elif mood == "stressed":
            L["dx"] += r * 0.06 * math.sin(t * 7) * math.sin(t * 2.3) * k * roam
            L["eh"] *= 1 - 0.3 * k
            L["drop"] = max(L["drop"], k)
        elif mood == "dance":
            hop = (1 - beat % 1) ** 2  # 1 on the beat, falling back till the next
            swing = math.sin(math.pi * beat)  # one way, then the other, a beat each
            L["phones"] = max(L["phones"], k)
            if style == "nod":  # dips down on the beat, like nodding along
                L["dy"] += r * 0.09 * hop * k
                L["eh"] *= 1 - 0.3 * hop * k
            elif style == "groove":  # happy ^ ^ that bounce and tilt side to side
                L["up"] += k
                L["tilt"] += 0.28 * swing * k
                L["dy"] -= r * 0.06 * hop * k
            elif style == "seesaw":  # one eye up while the other's down, swapping every beat
                lift[0] -= r * 0.09 * swing * k
                lift[1] += r * 0.09 * swing * k
            elif style == "pulse":  # eyes and glow swell on the beat
                L["ew"] *= 1 + 0.3 * hop * k
                L["eh"] *= 1 + 0.25 * hop * k
                L["bright"] *= 1 + 0.3 * hop * k
            else:  # "hop": up on the beat, a step aside every beat
                L["dy"] -= r * 0.08 * hop * k
                L["eh"] *= 1 - 0.15 * hop * k
                L["dx"] += r * 0.06 * swing * k
        elif mood == "sway":  # relaxed, never sad: slow music is calm, not gloomy
            slow = math.sin(math.pi * beat / 2)  # one way over two beats, then back
            L["phones"] = max(L["phones"], k)
            if style == "smile":  # soft ^ ^, rocking gently
                L["up"] += k
                L["tilt"] += 0.12 * slow * k
            else:  # "notes": closed ‿ ‿, lost in it, swaying a little, little notes drifting up
                L["down"] += k
                L["dx"] += r * 0.06 * slow * k
                L["notes"] = max(L["notes"], k)
        elif mood in ("busy", "straining"):  # squinting, eyes scanning slowly across as if reading
            L["eh"] *= 1 - 0.45 * k
            L["inner"] += 0.15 * k
            L["dx"] += r * 0.07 * math.sin(t * 1.3) * k * roam
            if mood == "straining":
                L["drop"] = max(L["drop"], k)
        elif mood == "hot":
            L["dy"] += r * 0.06 * k
            L["outer"] += 0.35 * k
            L["dx"] += r * 0.015 * math.sin(t * 9) * k
            L["eh"] *= 1 + 0.1 * math.sin(t * 3) * k
            L["drop"] = max(L["drop"], k)
        elif mood == "squeezed":
            L["ew"] *= 1 - 0.35 * k
            L["eh"] *= 1 + 0.08 * k
            L["gap"] *= 1 - 0.25 * k
            L["dx"] += r * 0.04 * math.sin(t * 8) * k
        elif mood == "sleepy":
            L["dy"] += r * 0.04 * k
            L["inner"] += 0.5 * k
            L["outer"] += 0.5 * k
            L["bright"] *= 1 - 0.2 * k
            L["zz"] = max(L["zz"], k)
        elif mood == "asleep":  # closed, dim, rising and falling with slow breaths
            L["down"] += k
            L["dy"] += r * (0.03 * math.sin(t * math.pi / 2) - 0.02) * k
            L["bright"] *= 1 - (0.45 - 0.1 * math.sin(t * math.pi / 2)) * k
    L["inner"], L["outer"] = min(L["inner"], 0.9), min(L["outer"], 0.9)
    L["up"], L["down"] = min(L["up"], 1.0), min(L["down"], 1.0)
    L["lift"] = lift
    return L


class UI:
    """All methods are safe to call from any thread."""

    def __init__(self, cfg, on_text, on_command, is_speaking):
        from system import hypr
        if hypr.ON:
            hypr.add_ui_rule()
            threading.Thread(target=hypr.hide_over_fullscreen, name="hide-over-fullscreen", daemon=True).start()
        self.on_text = on_text          # typed text from the chat panel
        self.on_command = on_command    # menu actions, sent as slash commands / phrases
        self.is_speaking = is_speaking
        self.state = "starting"
        self._shown = None
        self._voice = 0.0  # the mic level, smoothed: jumps up with your voice, eases back down
        self._claude_since = None  # when the current Claude run began

        provider = Gtk.CssProvider()
        self.look = cfg.get("look") if cfg.get("look") in ORB_LOOK else "glass"
        provider.load_from_data(CSS + LOOK_CSS.get(self.look, b""))
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._prefs = self._load_prefs()
        bar = self._prefs.get("bar") or ("compact" if self._prefs.get("compact") else None)  # "compact": older saves
        self.orb_mode = {"compact": True, "always": "always", "auto": "auto"}.get(bar, cfg.get("orb", "auto"))
        # orb_mode: "auto" | "always" (the corner when idle) | True (compact) | False
        self.orb_hide_after = float(cfg.get("orb_hide_after", 4))
        self.hide_after = float(cfg.get("hide_after", 60))  # the chat and each card alike
        self._quiet_since = None  # JARVIS idle and you not on the chat or card since then
        self._ticked = None  # the last quiet tick, for counting each card's own quiet time
        self._busy_at = 0.0  # when JARVIS was last busy, or the chat or the bar last in use
        self.mutes = {"voice": False, "mic": False, "speaker": False}  # kept up to date by set_mutes()
        self.timers = {}  # card id -> (what it's for, end, total s) of each running timer, counted down by the compact bar
        self.extras = {}  # what the idle compact bar may add after "Ready" (ui/extras.py keeps it fresh)
        from ui.bar import Bar  # needs the names above, so imported here
        self.bar = Bar(self, bool(self._prefs.get("understood", True)))
        from ui import blocks
        blocks.ORB = self._paint_orb  # the dashboard's ```hero shows the same orb, mood and eye
        self._build_panel()
        from ui.card import Deck
        self._chat_on = False
        self.card = Deck(self.bar.top, lambda: self._chat_on, self.panel.move, self.on_command,  # a choice = said it
                         lambda: self.bar.mode == "compact")
        self._build_tray()
        if cfg.get("chat", False):
            self._set_chat(True)
        GLib.timeout_add(200, self._refresh)

    # --- thread-safe API ---

    def set_state(self, state):
        GLib.idle_add(self._set_state, state)

    def set_mutes(self, voice=None, mic=None, speaker=None):
        """What's muted now: the tray icon and its check boxes follow."""
        GLib.idle_add(self._set_mutes, voice, mic, speaker)

    def set_timer(self, card_id, what, end=None):
        """A timer running till `end` (None: it's done or cancelled); `what` it's for, "" for a plain one."""
        if end:
            self.timers[card_id] = (what, end, end - time.time())
        else:
            self.timers.pop(card_id, None)

    def set_extras(self, extras):
        """From ui/extras.py's thread: one dict swapped in whole, so the bar never sees it half done."""
        self.extras = extras
        self.bar.alerts = extras.get("alerts", 0)

    def add_chat(self, who, text, private=False):
        """A line in the chat. private: shown, but not saved for after a restart (a secret, a private note)."""
        GLib.idle_add(self._add_chat, who, text, None, not private)
        GLib.idle_add(self.bar.said, who, text)

    def feel(self, text):
        """Your words that never reach the chat ("Jarvis, thanks"): the eyes still react to them."""
        GLib.idle_add(self.bar._feel, "you", text)

    def forget_request(self):
        """The request being handled turned out private: unsave its lines, back to your words that asked it."""
        GLib.idle_add(self._forget_request)

    def show_understood(self, text):
        """What JARVIS took your words to mean, on the voice bar."""
        GLib.idle_add(self.bar.set_understood, text)

    def set_understood(self, on=None):
        """Show or hide that on the bar (None flips it); remembered across restarts."""
        GLib.idle_add(self._set_understood, on)

    def hint(self, text, seconds=8):
        """Why JARVIS won't hear you right now ("Music's on: say Jarvis first"), on the idle bar for a few seconds."""
        GLib.idle_add(self.bar.show_hint, text, seconds)

    def count_ignored(self):
        GLib.idle_add(self.bar.add_ignored)

    def follow_timer(self, seconds):
        """JARVIS listens without the name for this long: the bar counts it down."""
        GLib.idle_add(self.bar.follow, seconds)

    def show_chat(self, on=None):
        GLib.idle_add(self._set_chat, on)

    def show_heard(self, text):
        """What you just said, in the typing box ("" clears it); never over words you're typing yourself."""
        GLib.idle_add(self._show_heard, text)
        GLib.idle_add(self.bar.heard, text)

    def _show_heard(self, text):
        if self.entry.get_text() in ("", getattr(self, "_heard_text", "")):
            self.entry.set_text(text)
            self.entry.set_position(-1)
        self._heard_text = text
        return False

    def show_orb(self, on=None):
        GLib.idle_add(self._set_orb, on)

    def show_card(self, card=None):
        """Open a card ({"title", "text" markdown, "image" path}) beside any already up; one with the id of a card
        on screen updates it in place. None shows the last one again."""
        def show():
            self._quiet_since = None  # the chat's full time again; the card's own clock restarts in Card.show
            return self.card.show(card)
        GLib.idle_add(show)

    def show_cards(self, cards):
        """Several cards at once, side by side."""
        def show():
            self._quiet_since = None
            return self.card.show_many(cards)
        GLib.idle_add(show)

    def close_card(self, card_id=None, every=False):
        """Close the newest card, the one with `card_id`, or every card (pinned copies stay)."""
        GLib.idle_add(lambda: self.card.close(card_id, every))

    def card_visible(self):
        return self.card.visible

    def card_open(self, card_id):
        """Is the card with this id on screen (newest or not)?"""
        return card_id in self.card.ids() or any((w.last or {}).get("id") == card_id for w in self.card.pins)

    def current_card(self):
        """The card on screen opened or used last (or the last shown), or None."""
        return self.card.current()

    def open_cards(self):
        """Every card on screen, the current one first."""
        return self.card.cards()

    def use_card(self, card):
        """Make `card` (one of open_cards) the current one, before running one of its buttons."""
        self.card.use(card)

    def card_step(self, delta):
        """-1: the previous card from the history, +1: the next one."""
        GLib.idle_add(self.card.step, delta)

    def pin_card(self):
        GLib.idle_add(self.card.pin)

    def unpin_cards(self):
        GLib.idle_add(self.card.unpin_all)

    def run(self):
        Gtk.main()
        if self._saving:
            self._save_history()
        self.bar.show_dock(wait=True)

    def quit(self):
        GLib.idle_add(Gtk.main_quit)

    # --- orb ---

    def _paint_orb(self, cr, w, h, at=None):
        """The orb in a w x h box; at: its centre on screen when it's drawn somewhere else (the dashboard), for its
        eyes to look at the pointer from there."""
        self._orb_at_screen = at
        cx, cy, r = w / 2, h / 2, min(w, h) / 2 - 3
        t = time.time()
        s = self._shown[0] if self._shown else "idle"  # _shown is (state, silent, deaf)
        tau = 2 * math.pi

        # A glass ball, tinted like the chat panel, with a soft sheen across the top.
        centre, edge, shine, _rim = ORB_LOOK[getattr(self, "look", "glass")]
        grad = cairo.RadialGradient(cx, cy - r * 0.35, 0, cx, cy, r)
        grad.add_color_stop_rgba(0, *centre)
        grad.add_color_stop_rgba(1, *edge)
        cr.arc(cx, cy, r, 0, tau)
        cr.set_source(grad)
        cr.fill()
        sheen = cairo.RadialGradient(cx, cy - r * 0.62, 0, cx, cy - r * 0.62, r * 0.62)
        sheen.add_color_stop_rgba(0, 1, 1, 1, shine)
        sheen.add_color_stop_rgba(1, 1, 1, 1, 0)
        cr.arc(cx, cy, r - 1, 0, tau)
        cr.set_source(sheen)
        cr.fill()

        # A new state cross-fades in over the old one, growing in a little, so nothing jumps.
        if s != getattr(self, "_orb_to", s):
            self._orb_from, self._orb_at = self._orb_to, t
        self._orb_to = s
        p = min(1.0, (t - getattr(self, "_orb_at", 0.0)) / ORB_FADE)
        if p < 1:
            for state, alpha, scale in ((self._orb_from, 1 - p, 1 + 0.06 * p), (s, p, 0.88 + 0.12 * p)):
                cr.push_group()
                self._orb_content(cr, state, cx, cy, r, t, scale)
                cr.pop_group_to_source()
                cr.paint_with_alpha(alpha)
        else:
            self._orb_content(cr, s, cx, cy, r, t)

    def _orb_content(self, cr, s, cx, cy, r, t, scale=1.0):
        """The rim and what's inside the orb for state `s`; the inside drawn `scale` times its size."""
        tau = 2 * math.pi
        rim = ORB_LOOK[getattr(self, "look", "glass")][3]
        glow = 0.5 + 0.5 * math.sin(t * 2.2)
        cr.set_line_width(1.3)
        if s == "claude":
            cr.set_source_rgba(*CLAUDE_RGB, 0.45 + 0.45 * glow)
        else:
            cr.set_source_rgba(1, 1, 1, rim[0] if s in ("idle", "off") else rim[1])
        cr.arc(cx, cy, r - 0.65, 0, tau)
        cr.stroke()
        cr.save()
        cr.translate(cx, cy)
        cr.scale(scale, scale)
        cr.translate(-cx, -cy)

        if s == "listening":
            # Like Google's: four white bars in a row that jump with your voice and idle as bobbing dots.
            heard = mic_level()
            self._voice += (heard - self._voice) * (0.6 if heard > self._voice else 0.15)
            v, bw, gap = self._voice, r * 0.15, r * 0.09
            x0 = cx - (4 * bw + 3 * gap) / 2 + bw / 2
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(bw)
            for k in range(4):
                wobble = 0.5 + 0.5 * math.sin(t * 11 + k * 1.9)
                tall = r * (0.05 * math.sin(t * 4 + k * 0.8) + v * (0.35 + 0.45 * wobble) * (1.0 if k in (1, 2) else 0.75))
                x = x0 + k * (bw + gap)
                cr.set_source_rgba(1, 1, 1, 0.95)
                cr.move_to(x, cy - max(tall, 0) / 2 - 0.01)
                cr.line_to(x, cy + max(tall, 0) / 2 + 0.01)
                cr.stroke()
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
        elif s == "thinking":
            # A comet: a bright head with a fading tail that stretches and shrinks as it spins.
            a, span, n = t * 5.0, 2.0 + 0.6 * math.sin(t * 1.7), 16
            for i in range(n):
                f = (i + 1) / n
                cr.set_source_rgba(1, 1, 1, 0.95 * f ** 1.4)
                cr.set_line_width(1.0 + 1.8 * f)
                cr.arc(cx, cy, r * 0.62, a - span * (1 - i / n), a - span * (1 - f))
                cr.stroke()
            cr.arc(cx + r * 0.62 * math.cos(a), cy + r * 0.62 * math.sin(a), 1.6, 0, tau)
            cr.fill()
            self._core(cr, cx, cy, r * 0.14, 0.5 + 0.1 * math.sin(t * 3))
        elif s == "claude":
            # Claude is answering: a warm halo that breathes and a slowly turning, shimmering star.
            halo = cairo.RadialGradient(cx, cy, r * 0.5, cx, cy, r)
            halo.add_color_stop_rgba(0, *CLAUDE_RGB, 0)
            halo.add_color_stop_rgba(1, *CLAUDE_RGB, 0.18 + 0.30 * glow)
            cr.arc(cx, cy, r - 1, 0, tau)
            cr.set_source(halo)
            cr.fill()
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(2.4)
            for k in range(8):
                ang = t * 0.8 + k * tau / 8
                reach = r * (0.30 + 0.10 * math.sin(t * 3 + k * 0.9))
                cr.set_source_rgba(0.96, 0.66, 0.54, 0.65 + 0.3 * math.sin(t * 3 + k * 0.9))
                cr.move_to(cx + r * 0.09 * math.cos(ang), cy + r * 0.09 * math.sin(ang))
                cr.line_to(cx + reach * math.cos(ang), cy + reach * math.sin(ang))
                cr.stroke()
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
            self._core(cr, cx, cy, r * 0.08, 0.8)
        elif s == "starting":
            # Eight dots lighting up in turn, like a loading spinner.
            head = t * 9
            for k in range(8):
                lit = 1 - ((head - k) % 8) / 8
                ang = k * tau / 8 - math.pi / 2
                cr.set_source_rgba(1, 1, 1, 0.12 + 0.75 * lit ** 2)
                cr.arc(cx + r * 0.56 * math.cos(ang), cy + r * 0.56 * math.sin(ang), 1.4 + 1.3 * lit, 0, tau)
                cr.fill()
            self._core(cr, cx, cy, r * 0.12, 0.35)
        elif s == "speaking":
            # A sound wave wrapped into a circle, wobbling around the pulsing core.
            amp = r * (0.03 + 0.035 * abs(math.sin(t * 7)))
            for base, alpha, phase in ((0.50, 0.75, 0.0), (0.42, 0.35, 1.7)):
                for j in range(65):
                    th = tau * j / 64
                    rr = r * base + amp * (0.7 * math.sin(3 * th + t * 5 + phase) + 0.3 * math.sin(4 * th - t * 7))
                    (cr.line_to if j else cr.move_to)(cx + rr * math.cos(th), cy + rr * math.sin(th))
                cr.close_path()
                cr.set_source_rgba(1, 1, 1, alpha)
                cr.set_line_width(1.5)
                cr.stroke()
            if self.bar.layers:  # a talk mood: its eyes inside the wave instead of the core
                self._pet_eyes(cr, cx, cy, r * 0.72, 1.0, 0.85 + 0.15 * abs(math.sin(t * 9)), t=t, layers=self.bar.layers)
            else:
                self._core(cr, cx, cy, r * (0.18 + 0.07 * abs(math.sin(t * 9)) + 0.03 * math.sin(t * 23)), 0.95)
        elif s == "off":
            # JARVIS's voice off: the eyes are shut, asleep, breathing.
            self._pet_eyes(cr, cx, cy, r, 1.0, 1.0, t=t, layers=[("asleep", 1.0, None)])
        else:
            # Idle: a pet's eyes that breathe, blink and now and then glance aside; moods and sleep are looks they
            # blend between (bar.layers).
            from ui.bar import _breath, _eyes  # ui.bar imports this module
            at = getattr(self, "_orb_at_screen", None)
            gx, gy = self.bar.gaze_from(*at) if at else self.bar.gaze
            self._pet_eyes(cr, cx + gx * r * 0.13, cy + gy * r * 0.10, r, _eyes(t)[0], 0.78 + 0.22 * _breath(t),
                           t=t, beat=self.bar.beat, layers=self.bar.layers)
        cr.restore()

    @staticmethod
    def _pet_eyes(cr, cx, cy, r, awake, bright, mood=None, k=0.0, t=0.0, beat=0.0, style=None, layers=None):
        """Two glowing eyes in the look `eye_look` makes of `layers` [(mood, strength, style)] (or of one mood): any
        mix of looks is drawn, so one fades into the next with no jump."""
        from ui.blocks import _round_rect
        L = eye_look(layers if layers is not None else [(mood, k, style)], r, t, beat)
        ew, gap, bright = r * 0.21 * L["ew"], r * 0.26 * L["gap"], bright * L["bright"]
        eh = max(r * 0.06, r * 0.40 * awake) * L["eh"]  # shut, it's a flat line
        drop_x, drop_y, base_x, base_y = cx + r * 0.55, cy - r * 0.42, cx, cy
        cx, cy = cx + L["dx"], cy + L["dy"]
        inner, outer, up, down = L["inner"], L["outer"], L["up"], L["down"]
        eh0 = eh
        if L["peek"] > 0.01:  # peeking: the eyes vanish past the orb's edge
            cr.save()
            cr.arc(base_x, base_y, r * 0.93, 0, 2 * math.pi)
            cr.clip()
        if L["tilt"]:
            cr.save()
            cr.translate(cx, cy)
            cr.rotate(L["tilt"])
            cr.translate(-cx, -cy)
        mid = cy
        if L["phones"] > 0.01:  # headphones: a band over the top, a cup on each side
            hy = mid + r * 0.04
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(r * 0.09)
            cr.set_source_rgba(1, 1, 1, 0.7 * L["phones"])
            cr.arc(cx, hy, r * 0.68, math.pi * 1.1, math.pi * 1.9)
            cr.stroke()
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
            for side in (-1, 1):  # chunkier and rounder than the eyes, so they read as cups, not more eyes
                _round_rect(cr, cx + side * r * 0.68 - r * 0.12, hy - r * 0.15, r * 0.24, r * 0.32, r * 0.11)
                cr.set_source_rgba(1, 1, 1, 0.55 * L["phones"])
                cr.fill()
        for side in (-1, 1):
            x, cy = cx + side * gap, mid + L["lift"][(side + 1) // 2]
            up_s = min(1.0, up + (L["wink"] if side == 1 else 0.0))  # the wink closes the right eye only
            # the pills fade, and flatten, as ^ ^ or ‿ ‿ (or hearts) come in: eyes closing into them
            shape = max(0.0, 1 - up_s - down) * (1 - L["heart"]) * (1 - L["swirl"])
            eh = eh0 * (1 - 0.75 * min(1.0, up_s + down))
            glow = cairo.RadialGradient(x, cy, 0, x, cy, r * 0.42)
            glow.add_color_stop_rgba(0, 1, 1, 1, 0.28 * bright)
            glow.add_color_stop_rgba(1, 1, 1, 1, 0)
            cr.arc(x, cy, r * 0.42, 0, 2 * math.pi)
            cr.set_source(glow)
            cr.fill()
            if shape > 0.01:
                cr.save()
                if inner or outer:  # the lid: keep what's below a slanted line, inner end towards the nose
                    top = cy - eh / 2
                    cr.move_to(x - side * ew, top + inner * eh)
                    cr.line_to(x + side * ew, top + outer * eh)
                    cr.line_to(x + side * ew, cy + eh)
                    cr.line_to(x - side * ew, cy + eh)
                    cr.close_path()
                    cr.clip()
                _round_rect(cr, x - ew / 2, cy - eh / 2, ew, eh, min(ew, eh) / 2)
                cr.set_source_rgba(1, 1, 1, 0.95 * bright * shape)
                cr.fill()
                cr.restore()
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(r * 0.21 * 0.6)
            for weight, start, y in ((up_s, 1.12, cy + r * 0.06), (down, 0.12, cy - r * 0.05)):  # ^ ^ and ‿ ‿
                if weight > 0.01:
                    cr.set_source_rgba(1, 1, 1, 0.95 * bright * min(1.0, weight))
                    cr.arc(x + side * r * 0.03, y, r * 0.21 * 0.68, math.pi * start, math.pi * (start + 0.76))
                    cr.stroke()
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
            if L["worry"] > 0.01:  # a worried brow over each eye, its inner end raised
                by = cy - eh0 / 2 - r * 0.1
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.set_line_width(r * 0.06)
                cr.move_to(x + side * ew * 0.9, by + r * 0.03)
                cr.curve_to(x + side * ew * 0.3, by - r * 0.01, x - side * ew * 0.3, by - r * 0.05, x - side * ew * 0.8,
                            by - r * 0.1)
                cr.set_source_rgba(1, 1, 1, 0.9 * bright * L["worry"])
                cr.stroke()
                cr.set_line_cap(cairo.LINE_CAP_BUTT)
            if L["swirl"] > 0.01:  # @ @: a spiral turning in each eye
                cr.set_line_width(r * 0.05)
                for i in range(49):
                    a = i / 48 * 5 * math.pi
                    rr = r * 0.17 * i / 48
                    (cr.line_to if i else cr.move_to)(x + rr * math.cos(a + t * 4 * side), cy + rr * math.sin(a + t * 4 * side))
                cr.set_source_rgba(1, 1, 1, 0.9 * bright * L["swirl"])
                cr.stroke()
            if L["heart"] > 0.01:  # ♥ eyes, beating
                hs = r * 0.19 * (1 + 0.12 * abs(math.sin(t * 7))) * (0.6 + 0.4 * L["heart"])
                cr.move_to(x, cy + hs * 0.9)
                cr.curve_to(x - hs * 1.3, cy + hs * 0.1, x - hs * 0.8, cy - hs, x, cy - hs * 0.35)
                cr.curve_to(x + hs * 0.8, cy - hs, x + hs * 1.3, cy + hs * 0.1, x, cy + hs * 0.9)
                cr.set_source_rgba(1, 1, 1, 0.95 * bright * L["heart"])
                cr.fill()
            if L["sparkle"] > 0.01:  # a ✦ twinkling at each eye's top corner
                ss = r * 0.17 * L["sparkle"] * (0.6 + 0.4 * math.sin(t * 9 + side))
                sx, sy0 = x + ew * 0.55, cy - eh0 * 0.45
                for i in range(8):
                    a = i * math.pi / 4 + t * 1.5
                    (cr.line_to if i else cr.move_to)(sx + ss * (1 if i % 2 == 0 else 0.28) * math.cos(a),
                                                      sy0 + ss * (1 if i % 2 == 0 else 0.28) * math.sin(a))
                cr.close_path()
                cr.set_source_rgba(1, 1, 1, 0.95 * L["sparkle"])
                cr.fill()
        if L["band"] > 0.01:  # a headband across the top, its knot's tails flapping on the right
            by = mid - r * 0.36
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(r * 0.11)
            cr.set_source_rgba(1, 1, 1, 0.8 * L["band"])
            cr.move_to(cx - r * 0.72, by + r * 0.06)
            cr.curve_to(cx - r * 0.3, by - r * 0.05, cx + r * 0.3, by - r * 0.05, cx + r * 0.72, by + r * 0.06)
            cr.stroke()
            cr.set_line_width(r * 0.06)
            for n, (dx, dy) in enumerate(((0.3, 0.12), (0.22, 0.28))):
                wave = r * 0.05 * math.sin(t * 9 + n * 1.3)
                cr.move_to(cx + r * 0.6, by + r * 0.04)
                cr.curve_to(cx + r * (0.6 + dx * 0.5), by + r * dy * 0.4 + wave, cx + r * (0.6 + dx * 0.8),
                            by + r * dy * 0.8 - wave, cx + r * (0.6 + dx), by + r * dy + wave)
                cr.stroke()
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
        if L["shades"] > 0.01:  # sunglasses dropping in from above: dark lenses, a bridge, arms, a glint sweeping across
            s = L["shades"]
            sy, lw, lh = mid + r * 0.01 - (1 - s) * r * 0.45, r * 0.44, r * 0.38  # big enough to hide the eyes
            cr.set_line_width(r * 0.05)
            cr.set_source_rgba(1, 1, 1, 0.9 * s)
            cr.move_to(cx - gap + lw / 2, sy - lh * 0.25)
            cr.line_to(cx + gap - lw / 2, sy - lh * 0.25)
            for side in (-1, 1):
                cr.move_to(cx + side * (gap + lw / 2), sy - lh * 0.3)
                cr.line_to(cx + side * r * 0.7, sy - lh * 0.45)
            cr.stroke()
            for side in (-1, 1):
                x = cx + side * gap
                cr.move_to(x - lw / 2, sy - lh / 2)  # flat top, rounded bottom: the classic shape
                cr.line_to(x + lw / 2, sy - lh / 2)
                cr.curve_to(x + lw / 2, sy + lh * 0.4, x + lw * 0.2, sy + lh / 2, x, sy + lh / 2)
                cr.curve_to(x - lw * 0.2, sy + lh / 2, x - lw / 2, sy + lh * 0.4, x - lw / 2, sy - lh / 2)
                cr.close_path()
                cr.set_source_rgba(0.04, 0.05, 0.09, 0.92 * s)
                cr.fill_preserve()
                cr.set_source_rgba(1, 1, 1, 0.9 * s)
                cr.stroke()
                p = (t % 2.6) / 0.7  # the glint: one sweep, then a pause
                if p < 1:
                    cr.save()
                    cr.rectangle(x - lw / 2, sy - lh / 2, lw, lh)
                    cr.clip()
                    gx = x - lw * 0.8 + p * lw * 1.6
                    cr.move_to(gx, sy - lh / 2)
                    cr.line_to(gx + lw * 0.14, sy - lh / 2)
                    cr.line_to(gx - lw * 0.06, sy + lh / 2)
                    cr.line_to(gx - lw * 0.2, sy + lh / 2)
                    cr.close_path()
                    cr.set_source_rgba(1, 1, 1, 0.6 * s * math.sin(math.pi * p))
                    cr.fill()
                    cr.restore()
        if L["tilt"]:
            cr.restore()
        if L["notes"] > 0.01:  # little notes drifting up
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            for i in range(2):
                p = (beat / 4 + i * 0.5) % 1
                cr.set_font_size(r * (0.32 + 0.1 * p))
                cr.set_source_rgba(1, 1, 1, 0.85 * L["notes"] * math.sin(math.pi * p))
                cr.move_to(base_x + (1 - 2 * i) * r * (0.3 + 0.15 * p) - r * 0.08, base_y - r * (0.3 + 0.35 * p))
                cr.show_text("♪")
            cr.new_path()
        if L["zz"] > 0.01:  # z's floating up and away
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            for i in range(2):
                p = (t / 2.5 + i * 0.5) % 1
                cr.set_font_size(r * (0.16 + 0.12 * p))
                cr.set_source_rgba(1, 1, 1, 0.8 * L["zz"] * (1 - p))
                cr.move_to(base_x + r * (0.32 + 0.2 * p), base_y - r * (0.22 + 0.4 * p))
                cr.show_text("z")
            cr.new_path()
        if L["coffee"] > 0.01:  # a coffee cup at the bottom right, steam curling up
            c, ux, uy = L["coffee"], base_x + r * 0.42, base_y + r * 0.28
            from ui.blocks import _round_rect as rrect
            rrect(cr, ux, uy, r * 0.22, r * 0.2, r * 0.05)
            cr.set_source_rgba(1, 1, 1, 0.85 * c)
            cr.fill()
            cr.set_line_width(r * 0.04)
            cr.arc(ux + r * 0.22, uy + r * 0.09, r * 0.055, -math.pi / 2, math.pi / 2)
            cr.stroke()
            for n in range(2):
                p = (t / 2.0 + n * 0.5) % 1
                sx = ux + r * (0.06 + 0.1 * n)
                cr.move_to(sx, uy - r * 0.03)
                cr.curve_to(sx + r * 0.05, uy - r * 0.08, sx - r * 0.05, uy - r * 0.13, sx + r * 0.02 * math.sin(t * 3 + n),
                            uy - r * (0.12 + 0.08 * p))
                cr.set_source_rgba(1, 1, 1, 0.6 * c * (1 - p))
                cr.stroke()
        if L["drop"] > 0.01:  # a sweat drop sliding down the side
            p = t % 1.6 / 1.6
            x, y, s = drop_x, drop_y + r * 0.25 * p, r * 0.09
            cr.move_to(x, y - s * 1.6)
            cr.curve_to(x + s, y - s * 0.4, x + s, y + s, x, y + s)
            cr.curve_to(x - s, y + s, x - s, y - s * 0.4, x, y - s * 1.6)
            cr.set_source_rgba(1, 1, 1, 0.75 * L["drop"] * (1 - 0.6 * p))
            cr.fill()
        if L["peek"] > 0.01:
            cr.restore()

    @staticmethod
    def _core(cr, cx, cy, radius, alpha):
        g = cairo.RadialGradient(cx, cy, 0, cx, cy, radius * 2.2)
        g.add_color_stop_rgba(0, 1, 1, 1, alpha)
        g.add_color_stop_rgba(0.45, 1, 1, 1, alpha * 0.55)
        g.add_color_stop_rgba(1, 1, 1, 1, 0)
        cr.arc(cx, cy, radius * 2.2, 0, 2 * math.pi)
        cr.set_source(g)
        cr.fill()

    # --- chat panel ---

    def _build_panel(self):
        w = self.panel = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        _make_transparent(w)
        w.connect("draw", lambda widget, cr: _clear(cr) or False)
        w.set_decorated(False)
        w.set_keep_above(True)
        w.set_skip_taskbar_hint(True)
        w.set_skip_pager_hint(True)
        w.set_type_hint(Gdk.WindowTypeHint.DOCK)  # not tiled or outlined by Pop Shell; still takes typing
        w.set_default_size(PANEL_W, PANEL_H)
        w.stick()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.get_style_context().add_class("panel")
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        inner.set_border_width(14)
        box.pack_start(inner, True, True, 0)

        header = Gtk.Box(spacing=8)
        header.get_style_context().add_class("header")
        self.dot = Gtk.Label(label="\u25cf")
        self.dot.get_style_context().add_class("dot")
        name = Gtk.Label(label="JARVIS")
        name.get_style_context().add_class("title")
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.get_style_context().add_class("status")
        header.pack_start(self.dot, False, False, 0)
        header.pack_start(name, False, False, 0)
        header.pack_start(self.title, True, True, 0)
        inner.pack_start(header, False, False, 0)

        self.msgs = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.msgs.set_margin_end(6)  # room for the scrollbar
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.msgs)
        adj = self._adj = scroll.get_vadjustment()
        self._at_bottom = True  # follow new messages unless scrolled up to read
        self._last_kind = self._last_at = None
        self._heard_run = []  # the "heard" lines in a row at the bottom, folded into one line once there are two
        self._typing_row = self._typing_timer = self._selected_label = self._saving = None
        self._history = collections.deque(maxlen=HISTORY_KEEP)  # [who, text, time] saved to HISTORY_FILE
        adj.connect("value-changed", self._scrolled)
        adj.connect("changed", lambda a: self._at_bottom and a.set_value(a.get_upper() - a.get_page_size()))
        over = Gtk.Overlay()
        over.add(scroll)
        self.jump = Gtk.Button(label="↓ New")  # scrolled up and something new came: back to the bottom
        self.jump.get_style_context().add_class("jump")
        self.jump.set_halign(Gtk.Align.CENTER)
        self.jump.set_valign(Gtk.Align.END)
        self.jump.set_margin_bottom(6)
        self.jump.set_no_show_all(True)
        self.jump.connect("clicked", lambda _b: self._to_bottom())
        over.add_overlay(self.jump)
        inner.pack_start(over, True, True, 0)

        self.entry = Gtk.Entry(placeholder_text="Type to JARVIS...")
        self.entry.connect("activate", self._entry_send)
        self.entry.connect("changed", lambda _e: setattr(self, "_quiet_since", None))  # typing counts
        inner.pack_start(self.entry, False, False, 0)
        w.add(box)
        w.connect("key-press-event", self._panel_key)
        # Any click in the panel asks for the keyboard first, before the box or a message takes the click: a
        # "button-press-event" on the window only came when nothing inside handled the click, so clicking the box
        # (or selecting text for Ctrl+C) after using another window left the keys going there.
        self._clicks = Gtk.GestureMultiPress.new(w)
        self._clicks.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self._clicks.connect("pressed", lambda *_: self._take_focus())
        w.connect("map-event", lambda *_: GLib.idle_add(self._take_focus))
        self._load_history()

    def _panel_key(self, _w, ev):
        if ev.keyval == Gdk.KEY_Escape:
            return self._set_chat(False)
        if ev.keyval in (Gdk.KEY_Up, Gdk.KEY_Down) and self.entry.has_focus():
            return self._recall(-1 if ev.keyval == Gdk.KEY_Up else 1)
        ctrl = ev.state & Gdk.ModifierType.CONTROL_MASK
        if ctrl and ev.keyval in (Gdk.KEY_c, Gdk.KEY_C) and not self.entry.get_selection_bounds():
            # The entry keeps the focus, so Ctrl+C would copy nothing: copy what's selected in the chat,
            # or with Shift (or nothing selected) the whole chat.
            picked = [lbl.get_text()[b[0]:b[1]] for lbl in self._chat_labels() for b in [_selection(lbl)] if b]
            text = "\n".join(picked) if picked and not ev.state & Gdk.ModifierType.SHIFT_MASK else self._chat_text()
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
            return True
        return False

    def _recall(self, step):
        """Up/Down in the typing box walk through what you sent before, like a terminal; Down past the newest clears it."""
        sent = getattr(self, "_sent", [])
        if not sent:
            return True
        at = getattr(self, "_sent_at", None)
        at = (len(sent) if at is None else at) + step
        if at >= len(sent):
            self._sent_at = None
            self.entry.set_text("")
            return True
        self._sent_at = max(0, at)
        self.entry.set_text(sent[self._sent_at])
        self.entry.set_position(-1)
        return True

    def _chat_labels(self):
        found = []

        def walk(widget):
            if isinstance(widget, Gtk.Label) and hasattr(widget, "chat_who"):
                found.append(widget)
            elif isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    walk(child)
        walk(self.msgs)
        return found

    def _chat_text(self):
        names = {"you": "You", "heard": "You", "jarvis": "JARVIS", "claude": "Claude"}
        return "\n".join("%s: %s" % (names[l.chat_who], l.get_text()) if l.chat_who in names else l.get_text()
                         for l in self._chat_labels())

    def _label_menu(self, label, menu):
        """Right-click a message: besides Copy, copy the whole conversation."""
        item = Gtk.MenuItem(label="Copy whole chat")
        item.connect("activate", lambda _i: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(self._chat_text(), -1))
        menu.append(Gtk.SeparatorMenuItem())
        menu.append(item)
        menu.show_all()

    def _take_focus(self, *_):
        """A dock window never gets keyboard focus from the window manager by itself: after you've clicked
        another window, clicking the chat (or opening it) has to ask for it, or typing and editing do nothing."""
        win = self.panel.get_window()
        if win:
            win.focus(Gtk.get_current_event_time())  # the click's time; none (CURRENT_TIME) when it opens
        if not self.entry.has_focus():
            self.entry.grab_focus_without_selecting()
        return False

    def _set_chat(self, on):
        on = (not self.panel.get_visible()) if on is None else on
        self._chat_on = on
        self.card._place()  # the chat and the cards share one centred row
        if on:
            self._quiet_since = None  # full time on screen
            self.panel.show_all()
            self.panel.present()
            self.entry.grab_focus()
            self.bar.ignored = 0  # you're looking at them now
        else:
            self.panel.hide()
        self.bar.poke()  # its arrow points the other way now
        if hasattr(self, "chat_item"):
            self.chat_item.handler_block_by_func(self._menu_chat)
            self.chat_item.set_active(on)
            self.chat_item.handler_unblock_by_func(self._menu_chat)
        return False

    def _set_orb(self, on):
        """Show/hide the orb by hand; this switches it out of auto mode until restart."""
        self.orb_mode = bool((not self.bar.win.get_visible()) if on is None else on)
        self._refresh()
        return False

    def long_claude(self):
        """How many seconds Claude has been at it, once that's long enough to give the dock back; else 0."""
        spent = time.time() - self._claude_since if self._claude_since else 0
        return spent if spent > LONG_CLAUDE else 0

    def _set_understood(self, on):
        on = (not self.bar.show_understood) if on is None else bool(on)
        self.bar.show_understood = on
        self.bar.poke()
        self._save_pref("understood", on)
        if self.understood_item.get_active() != on:
            self.understood_item.handler_block_by_func(self._menu_understood)
            self.understood_item.set_active(on)
            self.understood_item.handler_unblock_by_func(self._menu_understood)
        return False

    def _touching(self):
        """The pointer is on the chat or the card, or there's half-typed text in the chat."""
        if self.panel.get_visible() and self.entry.get_text():
            return True
        _screen, px, py = Gdk.Display.get_default().get_default_seat().get_pointer().get_position()
        for w in [self.panel] + self.card.windows():
            gw = w.get_window()
            if w.get_visible() and gw:
                _ok, x, y = gw.get_origin()
                if x <= px < x + gw.get_width() and y <= py < y + gw.get_height():
                    return True
        return False

    def _auto_hide(self, active):
        """While JARVIS is busy or you're on the chat or card, nothing hides and every clock stops. The chat hides
        after hide_after quiet seconds, and so does each card, counted from when it opened (or last updated), so
        the earliest goes first. The bar stays full-size while JARVIS is busy, the chat is open or you're on it, and
        orb_hide_after seconds more; then it shrinks to the orb in the corner while a card is up, or goes. Pinned
        copies stay."""
        chat, card, now = self.panel.get_visible(), self.card.visible, time.time()
        hovered = bool(self.bar.hover)
        if active or chat or hovered and self.bar.mode == "full":  # hovering the corner bar mustn't pull it out; a click does
            self._busy_at = now
        if active or hovered or self._touching() or not (chat or card):
            self._quiet_since = self._ticked = None
        else:
            self._quiet_since = self._quiet_since or now
            step, self._ticked = now - (self._ticked or now), now
            if card:
                self.card.age(step, self.hide_after)
                card = self.card.visible
            if chat and now - self._quiet_since >= self.hide_after:
                self._set_chat(False)
                chat = False
        mode = bar_mode(self.long_claude(), active, chat, now - self._busy_at < self.orb_hide_after, card,
                        self.orb_mode is True, self.orb_mode == "always")
        self.bar.set_mode("hidden" if self.orb_mode is False else mode)

    def _entry_send(self, entry):
        text = entry.get_text().strip()
        entry.set_text("")
        self._sent_at = None
        if text:
            self._sent = [t for t in getattr(self, "_sent", []) if t != text][-49:] + [text]
            self.on_text(text)

    def _add_chat(self, who, text, at=None, save=True):
        kind = who if who in ("you", "jarvis", "claude", "heard") else "sys"
        at = at or time.time()
        if save and kind != "heard":
            self._history.append([kind, text, at])
            self._save_history_soon()
        if kind == "you":  # Up / Down in the box bring back what you said as well as what you typed
            self._sent = [t for t in getattr(self, "_sent", []) if t != text][-49:] + [text]
        if self._last_at is None or at - self._last_at > TIME_GAP:
            mark = Gtk.Label(label=stamp(at))
            mark.get_style_context().add_class("time")
            self._pack(mark)
            self._heard_run = []
        self._last_at = at
        label = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, can_focus=False)
        markup = _markup(text) if kind in ("jarvis", "claude") else None  # **bold**, `code`, [links](...)
        label.set_markup(markup) if markup else label.set_text(text)
        label.connect("activate-link", on_link)
        label.set_tooltip_text(time.strftime("%H:%M", time.localtime(at)))
        label.chat_who = kind
        label.connect("populate-popup", self._label_menu)
        label.connect("notify::selection-bound", self._selecting)
        if kind in ("heard", "sys"):
            label.set_max_width_chars(60)
            label.get_style_context().add_class(kind)
            if kind == "heard":  # what you said, so it sits on your side
                label.set_xalign(1)
                label.set_halign(Gtk.Align.END)
            label.set_margin_start(4)
            label.set_margin_end(4)
            if kind == "heard":
                return self._add_heard(label)
            row = label
        else:
            label.set_max_width_chars(32)
            bubble = Gtk.Box()
            bubble.get_style_context().add_class("bubble")
            bubble.get_style_context().add_class(kind)
            bubble.pack_start(label, False, False, 0)
            bubble.set_halign(Gtk.Align.END if kind == "you" else Gtk.Align.START)
            row = bubble
            if kind == "claude" and self._last_kind != "claude":  # name it once per run of Claude's lines
                row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                sender = Gtk.Label(label="\u273b CLAUDE", xalign=0)
                sender.get_style_context().add_class("sender")
                sender.set_margin_start(6)
                row.pack_start(sender, False, False, 0)
                row.pack_start(bubble, False, False, 0)
        if kind == "you":
            self._at_bottom = True
        self._last_kind, self._heard_run = kind, []
        self._pack(row)
        if not self._at_bottom:
            self.jump.show()
        return False

    def _pack(self, row):
        """Put a row at the bottom of the chat (above the typing dots), dropping the oldest past CHAT_KEEP."""
        self.msgs.pack_start(row, False, False, 0)
        row.show_all()
        if self._typing_row and row is not self._typing_row:
            self.msgs.reorder_child(self._typing_row, -1)
        old = self.msgs.get_children()
        for child in old[:max(0, len(old) - CHAT_KEEP)]:
            child.destroy()

    def _add_heard(self, label):
        """Heard lines in a row fold into one line ("3 heard · the latest"), opened with a click."""
        run = self._heard_run
        run.append(label)
        if len(run) == 1:
            self._pack(label)
            return False
        if len(run) == 2:
            first = run[0]
            kids = self.msgs.get_children()
            spot = kids.index(first) if first in kids else len(kids)
            if first in kids:
                self.msgs.remove(first)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.pack_start(first, False, False, 0)
            head = Gtk.Label(xalign=1)
            head.set_ellipsize(Pango.EllipsizeMode.END)
            head.set_max_width_chars(40)
            head.get_style_context().add_class("heard")
            fold = Gtk.Expander()
            fold.set_label_widget(head)
            fold.set_halign(Gtk.Align.END)
            fold.add(box)
            self._pack(fold)
            self.msgs.reorder_child(fold, spot)
            self._heard_fold = (fold, box, head)
        fold, box, head = self._heard_fold
        box.pack_start(label, False, False, 0)
        label.show()
        head.set_text("%d heard · %s" % (len(run), label.get_text()))
        return False

    def _set_typing(self, state):
        """"…" in the chat while JARVIS is thinking or Claude is working (in Claude's colours then)."""
        row = self._typing_row
        if state not in ("thinking", "claude"):
            if row:
                row.destroy()
                GLib.source_remove(self._typing_timer)
                self._typing_row = self._typing_timer = None
            return
        if not row:
            row = self._typing_row = Gtk.Box()
            row.dots = Gtk.Label(label="•")
            row.pack_start(row.dots, False, False, 0)
            row.set_halign(Gtk.Align.START)
            for cls in ("bubble", "typing"):
                row.get_style_context().add_class(cls)
            self._pack(row)
            self._typing_timer = GLib.timeout_add(350, self._typing_step)
        ctx = row.get_style_context()
        ctx.remove_class("claude" if state != "claude" else "jarvis")
        ctx.add_class("claude" if state == "claude" else "jarvis")

    def _typing_step(self):
        dots = self._typing_row.dots
        dots.set_text("•" * (len(dots.get_text()) % 3 + 1))
        return True

    def _scrolled(self, adj):
        self._at_bottom = adj.get_value() >= adj.get_upper() - adj.get_page_size() - 40
        if self._at_bottom:
            self.jump.hide()

    def _to_bottom(self):
        self._at_bottom = True
        self._adj.set_value(self._adj.get_upper() - self._adj.get_page_size())
        self.jump.hide()

    def _selecting(self, label, _prop):
        """One selection at a time: selecting in one message clears the last, so Ctrl+C copies only what you picked."""
        if _selection(label):
            old, self._selected_label = self._selected_label, label
            if old is not None and old is not label:
                old.select_region(0, 0)

    def _load_history(self):
        try:
            with open(HISTORY_FILE) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        for item in saved[-HISTORY_KEEP:] if isinstance(saved, list) else []:
            try:
                who, text, at = str(item[0]), str(item[1]), float(item[2])
            except (TypeError, ValueError, IndexError):
                continue
            self._history.append([who, text, at])
            self._add_chat(who, text, at, save=False)

    def _save_history_soon(self):
        if not self._saving:
            self._saving = GLib.timeout_add_seconds(2, self._save_history)

    def _save_history(self):
        """Write the last HISTORY_KEEP messages, readable by you only (they can hold mail and calendar details)."""
        self._saving = None
        tmp = HISTORY_FILE + ".tmp"
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(list(self._history), f)
            os.replace(tmp, HISTORY_FILE)
        except OSError:
            pass
        return False

    def _forget_request(self):
        while self._history:
            if self._history.pop()[0] == "you":
                break
        self._save_history_soon()
        return False

    # --- tray icon ---

    def _build_tray(self):
        icon_dir = os.path.join(RUN_DIR, "icons")
        os.makedirs(icon_dir, exist_ok=True)
        for name, v in ICONS.items():
            for silent in (False, True):
                for deaf in (False, True):
                    look = dict(v, **(DEAF if deaf else {}))
                    look["slash"] = SLASH.format(ring=look["ring"]) if silent else ""
                    with open(os.path.join(icon_dir, _icon_name(name, silent, deaf) + ".svg"), "w") as f:
                        f.write(ICON_SVG.format(**look))
        if AppIndicator3:
            ind = self.tray = AppIndicator3.Indicator.new("jarvis", "jarvis-idle",
                                                          AppIndicator3.IndicatorCategory.APPLICATION_STATUS)
            ind.set_icon_theme_path(icon_dir)
            ind.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            ind.set_title("JARVIS")
        else:  # no tray library (e.g. Hyprland without it): the menu is still built, for right-clicking the orb
            ind = self.tray = type("NoTray", (), {"__getattr__": lambda self, name: lambda *a, **k: None})()

        m = self.menu = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="JARVIS: Starting…")
        self.status_item.set_sensitive(False)
        m.append(self.status_item)
        m.append(Gtk.SeparatorMenuItem())
        self.chat_item = Gtk.CheckMenuItem(label="Show chat")
        self.chat_item.connect("toggled", self._menu_chat)
        m.append(self.chat_item)
        bar_menu, group = Gtk.Menu(), None
        for key, label in (("auto", "Auto: shows while you talk"), ("always", "Always on: back to the corner when idle"),
                           ("compact", "Compact: always in the corner")):
            item = Gtk.RadioMenuItem(label=label, group=group)
            group = group or item
            item.set_active(self.orb_mode == {"compact": True}.get(key, key))
            item.connect("toggled", self._menu_orb, key)
            bar_menu.append(item)
        bar_item = Gtk.MenuItem(label="JARVIS bar")
        bar_item.set_submenu(bar_menu)
        m.append(bar_item)
        self.understood_item = Gtk.CheckMenuItem(label="Show what JARVIS understood")
        self.understood_item.set_active(self.bar.show_understood)
        self.understood_item.connect("toggled", self._menu_understood)
        m.append(self.understood_item)
        m.append(Gtk.SeparatorMenuItem())
        # Three separate mutes. Unmuting the microphone can only happen here: once it's muted JARVIS is deaf,
        # so no spoken command could ever reach it. Each box sends /mute <what> on|off, which never asks.
        self.mute_items = {}
        for key, label in (("voice", "Mute JARVIS's voice"), ("speaker", "Mute speaker"),
                           ("mic", "Stop listening")):
            item = Gtk.CheckMenuItem(label=label)
            item.connect("toggled", self._menu_mute)
            self.mute_items[key] = item
            m.append(item)
        m.append(Gtk.SeparatorMenuItem())
        sys_item = Gtk.CheckMenuItem(label="Work without Claude")
        sys_item.connect("toggled", lambda i: self.on_command("/sys" if i.get_active() else "/agent"))
        m.append(sys_item)
        for label, command in (("Open Claude in Terminal", "open claude"),
                               ("Open Claude in VS Code", "open claude in vs code"),
                               ("Go to JARVIS workspace", "/desk")):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _i, c=command: self.on_command(c))
            m.append(item)
        m.append(Gtk.SeparatorMenuItem())
        restart_item = Gtk.MenuItem(label="Restart JARVIS")
        restart_item.connect("activate", lambda _i: self.on_command("restart yourself"))
        m.append(restart_item)
        quit_item = Gtk.MenuItem(label="Quit JARVIS")
        quit_item.connect("activate", lambda _i: self.on_command("/quit"))
        m.append(quit_item)
        m.show_all()
        ind.set_menu(m)

    def _menu_orb(self, item, key):
        if not item.get_active():
            return  # the choice being left; the new one sends its own toggled
        self.orb_mode = {"compact": True}.get(key, key)
        self._prefs.pop("compact", None)
        self._save_pref("bar", key)
        self._refresh()

    def _menu_chat(self, item):
        self._set_chat(item.get_active())

    def _menu_understood(self, item):
        self._set_understood(item.get_active())

    def _menu_mute(self, item):
        what = next(k for k, i in self.mute_items.items() if i is item)
        self.mutes[what] = item.get_active()
        self._refresh()
        self.on_command("/mute %s %s" % ({"speaker": "sound"}.get(what, what),
                                         "on" if item.get_active() else "off"))

    def _set_mutes(self, voice, mic, speaker):
        for key, value in (("voice", voice), ("mic", mic), ("speaker", speaker)):
            if value is not None:
                self.mutes[key] = bool(value)
        for key, item in self.mute_items.items():
            if item.get_active() != self.mutes[key]:
                item.handler_block_by_func(self._menu_mute)
                item.set_active(self.mutes[key])
                item.handler_unblock_by_func(self._menu_mute)
        self._refresh()
        return False

    # --- state ---

    def _set_state(self, state):
        self.state = state
        self._claude_since = (self._claude_since or time.time()) if state == "claude" else None
        self._set_typing(state)
        self._refresh()
        return False

    def _refresh(self):
        shown = "speaking" if self.state == "idle" and self.is_speaking() else self.state
        self._auto_hide(shown in ANIMATED and shown != "starting")
        silent, deaf = self.mutes["voice"] or self.mutes["speaker"], self.mutes["mic"]
        key = (shown, silent, deaf)
        if key != self._shown:
            self._shown = key
            muted = ", ".join(MUTED[k] for k in ("voice", "speaker", "mic") if self.mutes[k])
            label = LABELS.get(shown, shown) + (" (%s)" % muted if muted else "")
            self.tray.set_icon_full(_icon_name(shown, silent, deaf), label)
            self.status_item.set_label("JARVIS: %s" % label)
            self.title.set_text(LABELS.get(shown, shown))
            dot = self.dot.get_style_context()
            dot.add_class("live") if shown in ANIMATED else dot.remove_class("live")
            self.bar.poke()
        return True

    @staticmethod
    def _load_prefs():
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_pref(self, key, value):
        self._prefs[key] = value
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(self._prefs, f)
        except OSError:
            pass
