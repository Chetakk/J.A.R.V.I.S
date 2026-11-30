"""Windows and workspaces: switch workspace, move, maximise, snap left/right, close, focus an app."""
import re
import subprocess

from skills.base import Skill
from skills.helpers import and_list, NTH, ORDINALS
from skills.screen import front_window
from system import desktop

IT = re.compile(r"(?:it|this|that|this one|(?:the |this )?(?:video|page|tab|app))", re.I)
NUMBERS = {w: n for w, n in ORDINALS.items() if 0 < n <= 6}  # "three", "third", "3rd"
NUMBERS["forth"] = 4  # how "fourth" often comes out of speech
# "move 2nd to next workspace", "move the 3rd window ...": a window on this workspace, oldest opened first
NTH_WINDOW = re.compile(r"(?:%s|forth)(?: window| one| app)?" % NTH[1:-1], re.I)


class Windows(Skill):
    group = "windows"
    does = "Windows and workspaces: switch, move, maximise, snap, close"
    phrases = ("switch to <app>", "go to workspace <n>", "move this to workspace <n>", "maximize <app>",
               "minimize <app>", "put <app> on the left", "close this window")
    gives = "the window changed"
    permission = "auto"
    asks = "before closing a window"
    checks = "not checked"

    def patterns(self):
        return [
            # "show me workspaces", "all workspaces", "what's on my workspaces": a card of all of them (+ the overview)
            (r"(?:(?:show|list|open)(?: me)? |what'?s (?:open )?on |what is (?:open )?on )?(?:all |the |my |all the |all my )?"
             r"(?:the )?workspaces(?: overview)?|workspace overview", self.overview),
            # "show overview", "open activities": the same card, and GNOME's overview at the desk
            (r"(?:show|open)(?: me)? (?:the )?(?:overview|activities)", self.overview),
            # "close overview", "exit activities": back to the workspace you're on
            (r"(?:close|exit|hide|leave|get out of) (?:the )?(?:overview|activities)", self.close_overview),
            # "go to workspace 3", "take it to the next workspace", "previous workspace", "the third one workspace"
            (r"(?:(?:switch|go|jump|take|bring|show)(?: me| it| us| you)?(?: over)? to )?(?:the )?"
             r"(?:workspace (?:number )?(\w+)|(\w+)(?: one)? workspace)", self.workspace),
            (r"(?:move|put|send|shift) (?:(?:this|it|that)(?: window| one)?|(?:the )?(.+?))?\s*(?:to|on|onto) "
             r"(?:the )?(?:workspace (\w+)|(\w+) workspace)", self.move_window),
            (r"(maximi[sz]e|minimi[sz]e|full ?screen|restore)(?: the| this)?(?: window)?(?: (.+))?", self.window_state),
            (r"close (?:this|the) window", lambda m: self.close_window() or self.say("I don't see a window to close.")),
            (r"(?:put|move|snap) (?:this|it|the window|(.+?)) (?:to |on )?(?:the )?(left|right)(?: side| half)?",
             self.snap),
            (r"(?:switch to|focus|bring up|show me|go to) (.+)", self.focus),
        ]

    def workspace(self, m):
        n = _number(m.group(1) or m.group(2))
        if not n:
            return False
        self._go(n)

    def overview(self, m):
        """A card of every workspace and what's open on it, a Go button each; at the desk GNOME's overview opens too."""
        count = desktop.workspace_count()
        count = count if count < 99 else max([w.workspace for w in desktop.windows()] + [1])
        on = {}
        for w in desktop.windows():
            if w.workspace and w.title and "jarvis" not in w.wm_class:
                on.setdefault(w.workspace, []).append(_app_name(w.title))
        here = desktop.current_workspace()
        rows = ["- **%d**%s · %s" % (n, " (you're here)" if n == here else "",
                                     ", ".join(dict.fromkeys(on[n])) if n in on else "empty") for n in range(1, count + 1)]
        self.j.show({"id": "workspaces", "title": "Workspaces", "text": "\n".join(rows),
                     "choices": [{"label": "Go to %d" % n, "do": "go to workspace %d" % n}
                                 for n in range(1, count + 1) if n != here]})
        used = [n for n in range(1, count + 1) if n in on]
        self.say("%d of %d workspaces have something open%s." % (
            len(used), count, ": %s" % and_list("%d %s" % (n, on[n][0].split(" (")[0]) for n in used[:4]) if used else ""))
        if self.j.source != "remote":  # at the desk, GNOME's own view of them all
            _overview(True)

    def close_overview(self, m):
        _overview(False)
        if self.j.source == "remote":  # at the desk you see it go
            self.say("Closed the overview. You're on workspace %d." % desktop.current_workspace())

    def _go(self, n):
        """Switch to workspace n; from the phone, say so and what's on it (at the desk you can see it)."""
        count = desktop.workspace_count()
        if n > count:
            return self.fail("There are only %d workspaces." % count)
        desktop.switch_to(n)
        _overview(False)  # land on it, not left in the overview "show me workspaces" opened
        if self.j.source == "remote":
            apps = list(dict.fromkeys(w.title.rsplit(" - ", 1)[-1] for w in desktop.windows()
                                      if w.workspace == n and w.title and "jarvis" not in w.wm_class))
            self.say("On workspace %d%s." % (n, ": %s" % and_list(apps[:4]) if apps else ", it's empty"))

    def move_window(self, m):
        target, word = m.group(1), (m.group(2) or m.group(3)).lower()
        if word not in ("next", "previous") and not _number(word):  # not a workspace: someone else's request
            return False
        if target and target.lower() in ("me", "us", "yourself"):  # "move me to workspace 3": go there
            return self._go(_number(word))
        if target and NTH_WINDOW.fullmatch(target):
            here = desktop.current_workspace()
            wins = [w for w in desktop.windows(stacking=False) if w.workspace == here and "jarvis" not in w.wm_class]
            nth = target.split()[0].lower()
            i = 4 if nth == "forth" else ORDINALS.get(nth) or int(nth)
            if not wins or i == 0 or i > len(wins):
                return self.fail("There %s only %d window%s on this workspace." % (
                    "is" if len(wins) == 1 else "are", len(wins), "" if len(wins) == 1 else "s"))
            win = wins[i - 1 if i > 0 else -1]
        elif target:
            win = desktop.find_window(target)
            if not win:
                return self.fail("I don't see %s open." % target)
        else:  # the window in front, never JARVIS's own (from the phone it's often JARVIS's card that has the focus)
            win = desktop.active_window()
            if not win or "jarvis" in win.wm_class:
                here = desktop.current_workspace()
                win = next((w for w in reversed(desktop.windows()) if w.workspace == here and w.title
                            and "jarvis" not in w.wm_class), None)
            if not win:
                return self.fail("I don't see a window here to move.")
        n = _number(word, win.workspace) if win else None
        if not n:
            return False
        count = desktop.workspace_count()
        if n > count:
            return self.fail("There are only %d workspaces." % count)
        desktop.move_to_workspace(win, n)
        name = win.title.rsplit(" - ", 1)[-1] if win.title else "It"
        if not target:  # "move this to workspace 3": you go with it, so it's still in front of you
            desktop.switch_to(n)
            desktop.focus(win)
        self.say(["Moved %s to workspace %d." % (name, n), "%s is on workspace %d now." % (name, n)])

    def window_state(self, m):
        action = m.group(1).lower().replace(" ", "")
        target = (m.group(2) or "").strip()
        # "maximise it", "minimise this": the window you're looking at, not one with "it" in its title
        win = front_window() if not target or IT.fullmatch(target) else desktop.find_window(target)
        if not win:
            return False
        if action.startswith("minimi"):
            desktop.minimize(win)
        elif action == "fullscreen":
            desktop.set_state(win, 2, "_NET_WM_STATE_FULLSCREEN")
        elif action == "restore":
            desktop.set_state(win, 0, "_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ")
            desktop.set_state(win, 0, "_NET_WM_STATE_FULLSCREEN")
        else:
            desktop.set_state(win, 1, "_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ")

    def close_window(self):
        """The window you're looking at, not JARVIS's own. False when there's none."""
        win = front_window()
        if not win:
            return False
        if self.j.ask("Close %s?" % (win.title.split(" - ")[-1].strip() or "this window")):
            desktop.close_window(win)
        else:
            self.say("Okay, leaving it.")
        return True

    def snap(self, m):
        win = desktop.find_window(m.group(1)) if m.group(1) else desktop.active_window()
        if not win:
            return False
        desktop.place(win, m.group(2).lower())

    def focus(self, m):
        target = m.group(1).strip()
        if re.search(r"\b(workspace|tab|website|site|page)\b", target, re.IGNORECASE):
            return False
        win = desktop.find_window(target)
        if not win:
            return False
        desktop.focus(win)


def _app_name(title):
    """"Claude Code - AI-Process-Engineer - Visual Studio Code" -> "Visual Studio Code (AI-Process-Engineer)"."""
    parts = [p.strip() for p in title.split(" - ") if p.strip()]
    if len(parts) < 2:
        return title[:40]
    detail = parts[-2] if len(parts) >= 3 else parts[0]
    return "%s (%s)" % (parts[-1], detail[:30] + ("…" if len(detail) > 30 else ""))


def _number(word, base=None):
    """A workspace by its number or word; "next" / "previous" counted from `base` (else the one you're on)."""
    word = (word or "").lower()
    if word in ("next", "previous"):
        n = (base or desktop.current_workspace()) + (1 if word == "next" else -1)
        return n if n > 0 else None
    return int(word) if word.isdigit() else NUMBERS.get(word)


def _overview(on):
    """Open or close GNOME's Activities overview (all workspaces side by side)."""
    subprocess.run(["gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/org/gnome/Shell",
                    "--method", "org.freedesktop.DBus.Properties.Set", "org.gnome.Shell", "OverviewActive",
                    "<%s>" % ("true" if on else "false")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
