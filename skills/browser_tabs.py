"""Browser tabs and pages: close, reopen, next, back, reload, scroll, zoom, go to a tab by name."""
import time

from skills.base import Skill
from system import chrome_link, desktop

BROWSERS = ("google-chrome", "chromium", "firefox")


class BrowserTabs(Skill):
    group = "browser tabs"
    does = "Your browser's tabs and pages, by key presses"
    phrases = ("switch to the <name> tab", "close this tab", "new tab", "close all tabs (or the other tabs)",
               "reopen the last tab", "next tab", "go back", "refresh the page", "scroll down", "zoom in")
    gives = "the key pressed in the browser"
    permission = "auto"
    checks = "a tab by name is checked against the window title; other keys aren't checked"

    def patterns(self):
        return [
            (r"(?:(?:can|could) you )?(?:please )?(?:close|shut|clear)(?: out)? (?:all|every|the other|other)(?: of)?"
             r"(?: the| my)?( other)? tabs?(?: please)?|clear (?:the |my )?tabs",
             lambda m: self.close_all(keep="other" in m.group(0).lower())),
            (r"close (?:this|the|that) tab", lambda m: self.tab("ctrl+w", "Closed.")),
            (r"(?:open )?(?:a )?new tab", lambda m: self.tab("ctrl+t", "")),
            (r"(?:re-?open|bring back|undo close) (?:the )?(?:last |closed )*tab", lambda m: self.tab("ctrl+shift+t", "")),
            (r"next tab", lambda m: self.tab("ctrl+Tab", "")),
            (r"previous tab|last tab", lambda m: self.tab("ctrl+shift+Tab", "")),
            (r"go back|back a page|previous page", lambda m: self.tab("alt+Left", "")),
            (r"go forward|forward a page|next page", lambda m: self.tab("alt+Right", "")),
            (r"(?:reload|refresh)(?: the| this)?(?: page| tab)?", lambda m: self.tab("F5", "")),
            (r"scroll (down|up)(?: a bit)?", lambda m: self.tab("Page_Down" if m.group(1) == "down" else "Page_Up", "")),
            (r"scroll to (?:the )?(top|bottom)", lambda m: self.tab("Home" if m.group(1) == "top" else "End", "")),
            # speech often hears "out" as "our" / "ought" / "outs"; the meaning match then took "zoom our" as zoom in
            (r"zoom (in|out|our|ought|outs|owt)\b.*",  # "zoom in on this", "zoom out please"
             lambda m: self.zoom("ctrl+plus" if m.group(1) == "in" else "ctrl+minus")),
            (r"(?:reset|normal) zoom|zoom (?:to )?normal", lambda m: self.zoom("ctrl+0")),
            (r"(?:go|switch|move) to the (next|previous|last) tab",
             lambda m: self.tab("ctrl+Tab" if m.group(1) == "next" else "ctrl+shift+Tab", "")),
            (r"(?:switch|go) to (?:the |my )?(.+?) tab", self.find_tab),
        ]

    def _browser(self):
        win = desktop.active_window()
        if win and any(b in win.wm_class for b in BROWSERS):
            return win
        for b in BROWSERS:
            win = desktop.find_window(b)
            if win:
                desktop.focus(win)
                time.sleep(0.4)
                return win
        return None

    def zoom(self, combo):
        """Zoom the app you're in (VS Code, terminal, viewer...), not a browser behind it; a browser only from JARVIS's own window."""
        win = desktop.active_window()
        if win and "jarvis" not in win.wm_class:
            desktop.keys(combo)
        else:
            self.tab(combo, "")

    def tab(self, combo, reply):
        if not self._browser():
            self.fail("I don't see a browser open.")
            return
        desktop.keys(combo)
        if reply:
            self.say(reply)

    def close_all(self, keep=False):
        """Every tab in the front Chrome window closed by JARVIS Link, leaving a blank new tab so Chrome stays open
        (keep: "close the other tabs" leaves the one you're on instead). No keys: it works from the phone too."""
        reply = chrome_link.call("close_tabs", raw=True, keep=keep)
        if reply and reply.get("error") == "unknown op":  # the extension still runs its old background.js
            chrome_link.call("reload")
            for _ in range(8):  # the reloaded extension starts its native host again
                time.sleep(1)
                reply = chrome_link.call("close_tabs", raw=True, keep=keep)
                if reply:
                    break
        if not reply:
            self.fail("JARVIS Link in Chrome isn't answering, so I can't close the tabs. Is Chrome open?")
        elif reply.get("error"):
            self.fail("Chrome wouldn't close them: %s." % reply["error"])
        elif not reply.get("closed"):
            self.say("There were no other tabs.")
        else:
            self.say("Closed %d tab%s%s." % (reply["closed"], "" if reply["closed"] == 1 else "s",
                                            "" if keep else ", left you a fresh one"))

    def find_tab(self, m):
        target = m.group(1).lower()
        tabs = (chrome_link.call("tabs") or {}).get("tabs")  # JARVIS Link: every Chrome tab at once
        if tabs:
            from skills.videos import best  # (videos imports this module)
            hit = next((t for t in tabs if target in t["title"].lower()), None) or best(target, tabs)
            if hit:
                chrome_link.call("focus_tab", tab=hit["id"])
                self.say(["Here it is.", "Switched.",
                          "Here you are.",
                          "Switched over.", "There you go."])
                return
        win = self._browser()
        if not win:
            self.fail("I don't see a browser open.")
            return
        first = None
        for _ in range(40):  # cycle through the tabs, reading the window title
            title = (desktop.find_window(win.wm_class.split()[0]) or win).title
            if target in title.lower():
                self.say(["Here it is.", "Switched.",
                          "Here you are.",
                          "Switched over.", "There you go."])
                return
            if title == first:
                break
            first = first or title
            desktop.keys("ctrl+Tab")
            time.sleep(0.2)
        self.say("I couldn't find a %s tab." % target)
