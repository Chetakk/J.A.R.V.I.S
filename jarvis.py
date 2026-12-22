#!/usr/bin/env python3
"""JARVIS: a light, fast voice/text assistant for OS and browser tasks.

Modes:
  /agent  command list first, then ask Claude
  /sys    command list only, no AI
"""
import faulthandler
import fcntl
import json
import os
import queue
import random
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import deque

# OpenBLAS's thread pool freezes the whole process if a thread forks (any subprocess) while another is mid-multiply,
# and every multiply here is tiny: one thread is also 8x faster for the wake model. Must come before numpy loads.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
# Hyprland: the UI places its own windows (bar, chat, cards), which only X11 allows, so GTK runs through XWayland.
if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
    os.environ["GDK_BACKEND"] = "x11"
# Typelibs unpacked here without root (`apt download gir1.2-ayatanaappindicator3-0.1`, dpkg-deb -x): the tray icon.
_TYPELIBS = os.path.expanduser("~/.local/share/jarvis/typelib")
if os.path.isdir(_TYPELIBS):
    os.environ["GI_TYPELIB_PATH"] = os.pathsep.join(filter(None, [_TYPELIBS, os.environ.get("GI_TYPELIB_PATH")]))

import yaml

try:
    import readline  # noqa: F401  (arrow keys + history in the prompt)
except ImportError:
    pass

from core import context, learned, misslog, numbers, outcomes, persona, teaching, undo, verify
from system import apps, audio, calls, chrome_link, desktop, remote, watchdog
from system.browser import Browser
from claude.bridge import WORKSPACE, Claude, ClaudeError, Stopped, open_in_vscode, start_remote_control
from core.executor import Executor
from skills import Skills, files, registry
from skills.media import something_playing
from voice.listen import PushToTalk, claude_sound
from system.projects import Projects
from system.apps import Apps
from core.context import Context, sounds_like_follow_up
from core.chat import ChatReplies
from core.intent import MODEL_DIR, Embedder, IntentMatcher
from core.registry import Registry, _names_regex, clean
from core.safety import MANUAL, Safety
from voice.speech import FILLER as WAIT_LINE, Speaker, pick
from voice.stt import Whisper
from system.terminal import RUN_DIR

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config")

HELP = """Commands:
  /agent    command list, then Claude when nothing matches
  /sys      command list only (no AI)
  /list     show all commands
  /reload   reload the YAML files
  /new      start a fresh conversation with Claude
  /mute [voice|mic|sound] [on|off]   mute my voice, the microphone or the speaker (/mute alone: my voice)
  /chat [on|off]   show/hide the chat panel   (or say "show chat" / "hide chat")
  /orb [on|off]    show/hide the floating orb (or say "show orb" / "hide orb")
  /hearing [on|off]  show everything speech recognition hears in the chat ("show what you hear")
  /understood [on|off]  show what I took your words to mean on the voice bar ("hide what you understood")
  /desk     go to JARVIS's workspace
  /check <command>   show what safety level a shell command gets
  /status   voice, speech recognition, Claude, disk and memory at a glance ("EV, status")
  /quit     exit
Anything else is treated as a request, e.g. "open youtube in firefox".
"open claude" opens the Claude Code panel in VS Code; "ask claude in vs code to ..." passes it a task.
"open claude in the terminal" opens Claude Code in a terminal, continuing JARVIS's conversation.
Built-in skills (skills/): "stop", "status", "what's on my screen", "close this tab", "next tab",
"switch to the youtube tab", "scroll down", "pause", "next song", "what's playing", "what did I copy",
"fix the grammar in what I copied", "remember that ...", "what did I ask you to remember", "find my resume",
"open the latest download", "maximise", "move this to workspace 2", "put chrome on the left", "switch to vs code",
"is the nano up", "run uptime on the nano", "git status of study buddy", "open the study buddy project",
"run the tests in jarvis", "ask claude to <task> in the <name> project".
Projects (~/Projects, system/projects.py; spoken names in config/projects.yaml): "run avtec hs" (biztel run, in a
terminal), "stop avtec hs", "what's running", "links for avtec hs", "open avtec hs in the browser", "biztel build",
"what's study buddy about", "list my projects", "what was I working on", "note for avtec hs: <text>",
"notes for avtec hs", "what's pending", "refresh projects". "run it" / "its links" = the project you last named."""

# Plain "open claude" is the VS Code panel; the terminal only when you say so.
OPEN_CLAUDE = {"open claude terminal", "open claude in the terminal", "open claude in terminal",
               "open claude in a terminal", "open claude code in the terminal", "open claude code in terminal",
               "open claude code terminal"}
OPEN_CLAUDE_VSCODE = {"open claude", "open claude code", "talk to claude", "open claude in vs code",
                      "open claude in vscode", "open claude code in vs code", "open claude code in vscode",
                      "open claude in this", "open claude here", "open claude in vs code in this",
                      "open claude in vscord", "open claude in vscord in this"}
# /mute <what>: the three things that can be muted, and the words for each.
MUTE_WHAT = {"voice": "voice", "speech": "voice", "me": "voice", "jarvis": "voice", "yourself": "voice",
             "mic": "mic", "microphone": "mic", "input": "mic",
             "sound": "sound", "speaker": "sound", "speakers": "sound", "audio": "sound", "output": "sound"}

# "open a new Claude chat here": Claude in the window you're looking at (VS Code, a terminal), not claude.ai.
CLAUDE_HERE = re.compile(r"^(?:open|start|launch|bring up|pull up|give me)\b.*\bclaude\b.*\b(?:here|in this"
                         r"(?: window| project| folder| terminal)?)$", re.IGNORECASE)
TERMINALS = ("terminal", "kitty", "konsole", "xterm", "tilix", "alacritty", "terminator", "wezterm")
# "open another chrome", "launch a new vs code window": a second window even though one is open
ANOTHER = re.compile(r"^(open|launch|start|fire up|bring up) (?:another|a new|new|a second|one more) (.+?)(?: window)?$",
                     re.IGNORECASE)
# Claude Code's Remote Control, in a new VS Code Claude chat: "start remote control", "turn on claude remote control"
REMOTE_CONTROL = re.compile(r"^(?:(?:please |can you |jarvis,? )?(?:start|turn on|switch on|enable|open|begin|set up)(?: the| a)? "
                            r"(?:claude(?: code)?(?:'s)? )?remote[ -]control(?: session)?(?: (?:in|on) (?:vs ?code|claude))?|"
                            r"(?:claude )?remote[ -]control on)$", re.IGNORECASE)
ASK_CLAUDE_VSCODE = re.compile(r"^(?:(?:ask|tell) )?claude(?: code)? in (?:vs ?code) (?:to )?(.+)$", re.IGNORECASE)
# JARVIS itself, not an app or a project called Jarvis (%s: its names): "close Jarvis", "restart yourself".
# Also "I said restart yourselves", "please close yourself now": a lead-in, Whisper's "yourselves", a tail.
_ME_LEAD = r"^(?:(?:i said|i told you|i want you to|i need you to|can you|could you|will you|please|just|now|ok(?:ay)?|"\
           r"so|go|and)[ ,]+)*"
_ME_TAIL = r"(?:[ ,]+(?:please|now|then|right now|already))*[ .!?]*$"
_YOURSELF = r"(?:(?:yo?u?r?|ur) ?sel(?:f|fs|ves)|%s)"
QUIT_ME = _ME_LEAD + r"(?:close|quit|exit|shut ?down|turn off|switch off|kill) " + _YOURSELF + _ME_TAIL
RESTART_ME = _ME_LEAD + r"(?:restart|reload|reboot|relaunch) " + _YOURSELF + _ME_TAIL
RESTART_CODE = 4  # tools/run_jarvis.sh starts JARVIS again straight away
# "Ask Claude to add a timer to Jarvis", "tell Claude in VS Code that the Jarvis icon doesn't show": a change to
# JARVIS itself when the request names it (or "yourself") anywhere.
ASK_CLAUDE_ME = re.compile(r"(?:^|\b(?:ask|asks|tell|get|have) )claude(?: code)?( in vs ?code)?(?: to| that|,)? (.+)",
                           re.IGNORECASE)
MENTIONS_ME = r"(?<![a-z])(?:yourself|your (?:code|project)|%s)"
# "Make these changes in Jarvis": the task points at what was just said, so Claude Code gets that too.
# "Ask Claude what I mean", "can you ask Claude, is that right?", or just "Claude, what's a monad?": straight to Claude with the conversation so far,
# never matched to a command ("open claude") or guessed at.
ASK_CLAUDE = re.compile(r"^(?:(?:can|could|would|will) you |please |just |go |so |ok(?:ay)?,? )*(?:(?:ask|tell) )?claude(?: code)?\b[ ,]*(?:to |that |about )?(.+)$", re.IGNORECASE)
POINTS_BACK = re.compile(r"\b(?:this|that|these|those|it|them|what (?:we|you|i) (?:said|discussed|talked about))\b",
                         re.IGNORECASE)
CHAT_PHRASES = {"show what you hear": "/hearing on", "hide what you hear": "/hearing off",
                "stop showing what you hear": "/hearing off",
                "show what you understood": "/understood on", "hide what you understood": "/understood off",
                "stop showing what you understood": "/understood off",
                "show chat": "/chat on", "open chat": "/chat on", "show the chat": "/chat on",
                "hide chat": "/chat off", "close chat": "/chat off", "hide the chat": "/chat off",
                "show orb": "/orb on", "hide orb": "/orb off",
                "show that again": "/card on", "show the card": "/card on", "show it again": "/card on",
                "close the card": "/card off", "hide the card": "/card off", "close card": "/card off",
                "hide that": "/card off",
                "go to your workspace": "/desk", "take me to your workspace": "/desk", "go to jarvis workspace": "/desk"}



# What JARVIS understands besides its skills, for Claude's "do" field. The skills describe themselves
# (skills/registry.py); sites, searches and saved commands are added from the YAML.
ABILITIES = (
    "small talk (a spoken reply): \"hi\", \"what's up\", \"how are you\", \"thanks\", \"good night\", \"bye\", "
    "\"tell me a joke\"",
    "itself: \"open claude\", \"show chat\", \"do that again\", \"undo that\" (reverses the last setting or file "
    "change)",
    "apps and folders: \"open <app>\", \"close <app>\", \"open the <name> folder\"",
)

# A meaning-match guess that starts one of these is asked about first (handle).
OPENS = re.compile(r"^(?:open|launch|pull up|go to)\b", re.IGNORECASE)
# "rustdesk is not working": a problem to look into, never guessed as "open rustdesk"
COMPLAINT = re.compile(r"\b(?:(?:not|isn'?t|aren'?t|wasn'?t|stopped|stops) (?:working|workin|running|loading|connecting|responding|opening)|(?:doesn'?t|does not|don'?t|won'?t|wont|will not|can'?t|cannot) (?:work|connect|load|open|start))\b",
                       re.IGNORECASE)

# Claude's one "do" phrase matched nothing: sent back once with this (_claude_done).
RETRY_NOTE = ("\n\n[JARVIS: your \"do\" phrase \"%s\" matched none of its abilities. Pick the closest example "
              "phrase from the abilities list word for word, blanks filled in, or answer without \"do\".]")

# What Claude Code gets when asked to change JARVIS itself ("fix ... in jarvis").
FIX_PROMPT = ("You're changing JARVIS itself: the voice assistant in this folder (start at jarvis.py; settings and "
              "commands are in config/). It is running right now and picks up code changes after a restart. Keep "
              "the change small and in the style of the code around it, keep it light and fast, check that the "
              "files still compile, and say if JARVIS needs a restart.\n\nTask: %s")

FIX_ASKED = re.compile(r"\b(?:fix|change|improve|update|make (?:it|you|yourself)|add|remove|stop|don't|do not|"
                       r"should(?:n't)?|teach|set (?:it|yourself))\b", re.IGNORECASE)

SHOW_ASKED = re.compile(r"^(?:\W*(?:please|can you|could you|jarvis)\W+)*(?:show|display|list)\b", re.IGNORECASE)

# Words that alone don't make a request: "is", "put that", "what the", "okay okay" are mishearings, not questions.
FILLER = set("""a an the and but or so is it it's its that this those these what what's whats up um uh hmm
huh oh ok okay yeah yes no yep nope well like just i i'm me you your we put get got go do did be been was
there here then now hey hi hello right sure fine good why how when where who which""".split())
CODE = re.compile(r"[{}=;<>`$\\]|\b(?:import|def|return|sys\.\w+)\b")


def worth_asking(text, names):
    """False for speech-recognition junk that shouldn't cost a Claude call."""
    if "\n" in text or CODE.search(text):
        return False  # pasted or leaked code, not something the user said
    name_words = {w for n in names for w in n.split()}
    words = [w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in name_words]
    real = [w for w in words if w not in FILLER]
    return bool(real) and (len(words) > 1 or len(real[0]) >= 4)


# Open questions are for Claude, even when they sound a bit like a command ("what time is it in London").
OPEN_QUESTION = re.compile(r"^(?:who|whom|whose|why|explain|describe|define|compare|write|summari[sz]e|translate|"
                           r"recommend|suggest|should i|tell me (?:about|a|how|why)|can you help|help me|"
                           r"what (?:is|are|was|were|does|do) (?:a|an|the)\b|how (?:do|does|did|can|could|should|"
                           r"would|to)\b)|\b(?:in|at) (?!a\b|the\b|my\b)[a-z]+$|\b(?:yesterday|last (?:week|month|year))\b",
                           re.IGNORECASE)
_SENTENCE = r"(?<!\bMr\.)(?<!\bDr\.)(?<!\bMs\.)(?<!\bSt\.)(?<!\bMrs\.)(?<=[.!?]) +"  # "Open Chrome. Play music." ("Mr. Bean" isn't two)
SPLIT = re.compile(r",? (?:and then|and also|and after that|after that|then|and) |, |" + _SENTENCE, re.IGNORECASE)
STRONG = re.compile(_SENTENCE)
# "First open Chrome", "One, play music", "Also mute it": the counting isn't part of the request
LEAD = re.compile(r"^(?:(?:first(?:ly)?|second(?:ly)?|third(?:ly)?|finally|lastly|also|then|and)\b[\s,:]*)+", re.IGNORECASE)
COUNTING = re.compile(r"(?:^|(?<=[.!?] ))(?:number )?(?:one|two|three|four)[,:.]\s*", re.IGNORECASE)
UNSURE = 0.10  # this far below the matcher's threshold (0.62 at 0.72), a guess is asked about (real questions lower)
YES = re.compile(r"^\W*(y|yes|yeah|yep|yup|sure|ok|okay|do it|go ahead|please do|confirm|correct)\b", re.IGNORECASE)
NO = re.compile(r"^\W*(?:no|nope|nah|not that|neither|wrong)\b", re.IGNORECASE)
# "That's not what I said", "no, I meant pause the music": right after a match by meaning, it was the wrong one.
CORRECTION = re.compile(
    r"^(?:(?:no|nope|nah)[\s,.!]*)?(?:(?:that'?s|that is|it'?s|that was) (?:not what i (?:said|meant|asked for|asked|"
    r"wanted)|wrong|the wrong (?:one|thing)|not it|not right)|not that(?: one)?|wrong(?: one| thing)?|"
    r"i (?:didn'?t|did not) (?:say|mean|ask for|want) that|you got (?:it|that|me) wrong|you misheard(?: me)?|"
    r"(?=i (?:said|meant)\b))(?:[\s,.!]*i (?:said|meant|wanted|asked for) (?P<meant>.+?))?[\s.!]*$", re.IGNORECASE)
# "I said open my work github": said again because JARVIS got it wrong or missed it; sorry, then just the request
SAID_AGAIN = re.compile(r"^(?:no,? )?(?:i (?:said|told you|asked(?: you)?(?: to)?)|like i said|as i said)[\s,.:!]+(?P<rest>.+)$",
                        re.IGNORECASE)
FIX_SECONDS = 30  # how long after a match by meaning "that's not what I said" is about it
# Beyond a plain yes: "it's okay, close it", "that's fine", or the question's own verb ("close it", "I said close it").
FINE = re.compile(r"^\W*(?:(?:it|that)(?:'s| is)\s+)?(?:okay|ok|fine|alright|all right)\b", re.IGNORECASE)
NOT_YES = re.compile(r"\b(?:no|nope|nah|not|don't|do not|never ?mind|cancel|stop|wait|hold on|leave it|keep it)\b",
                     re.IGNORECASE)
NOT_VERBS = {"did", "do", "does", "should", "shall", "want", "is", "are", "can", "could", "would", "will", "may"}


def is_yes(answer, question=""):
    """A yes to `question`: "yes", "it's okay. Close it.", or its verb said back ("close it" to "Close Discord?")."""
    answer = re.sub(r"\bno (?:problem|worries)\b", "", answer or "", flags=re.IGNORECASE)
    if YES.match(answer):
        return True
    if NOT_YES.search(answer):
        return False
    verb = (re.findall(r"[a-z]+", question.lower()) or [""])[0]
    return bool(FINE.match(answer) or verb and verb not in NOT_VERBS and re.search(r"\b%s\b" % verb, answer, re.I))


def command_phrases(registry):
    """{first phrase: other phrases} for each command without {slots}; the first one runs it exactly."""
    out = {}
    for cmd in registry.commands:
        says = [p for p in cmd.get("say") or [] if "{" not in p]
        if says:
            out[says[0]] = says[1:]
    return out


class Jarvis:
    _depth = 0  # handle() inside handle() (a reworded phrase, a card's button): still the same request
    asked_at = 0.0  # when the request being handled began
    shown = (None, 0.0)  # (card, when): the last card shown in a later request than the file JARVIS last touched

    def __init__(self, inbox):
        self.inbox = inbox  # queue of ("text" | "voice" | "follow" | "eof" | "quit", str) from keyboard, mic and UI
        self.ui = None
        self.rest = "starting"  # state to return to when not busy: starting / idle / off
        self.load()
        self.show_hearing = bool((self.settings.get("ui") or {}).get("show_hearing", True))
        self.mutes = {"voice": False, "mic": False, "speaker": False}  # what's muted now: the tray icon shows it
        self.deaf = False  # "mute the mic": I stop listening; the system microphone stays live for other apps
        self.muted_on_purpose = set()  # of those, the ones you asked for; system/health.py doesn't warn about those
        self.speaker = Speaker(self.settings.get("speech") or {})
        self.speaker.on_say = self._said
        self.speaker.on_message = self._message
        self.speaker.quiet = lambda: persona.quiet_hours(self.settings)
        self.speaker.quiet_volume = (self.settings.get("quiet_hours") or {}).get("volume", 40)
        self.executor = Executor(self.safety, self.speaker, self.settings, self.ask)
        self.executor.notify = lambda line: self.inbox.put(("say", line))  # from its checking thread
        self.whisper_port = int((self.settings.get("stt") or {}).get("port", 8178))
        self.projects = Projects()  # ~/Projects: names, READMEs; running them is biztel run
        self.skills = Skills(self)  # everything JARVIS does itself: one module per skill in skills/
        self.cards = self.skills.cards  # "the second one", "read it to me", "pin it", timers, live cards
        self.mode = self.settings.get("mode", "agent")
        self.memory = persona.Memory()
        self.skills.voice_prefs.apply()  # "talk faster", "be brief", private / quiet mode, from last time
        self.skills.proactive.apply()  # quiet hours set by voice
        self.warned = {}  # heads-up key -> when it was last mentioned
        self.last_request = None  # for "do that again"
        self.last_app = None  # process of the last app opened, for "close it"
        self.last_undo = None  # saved command (or a skill's function) that reverses the last one, for "undo that"
        self._guess = None  # (when, what you said, the phrase a match by meaning made of it): "that's not what I said"
        self._correcting = None  # what you said that JARVIS got wrong, while "no, I meant X" is handled
        self.context = Context()  # what JARVIS just did, for "a bit more", "make it 70", "and firefox too"
        self._text = ""
        self._splitting = False  # handling the parts of "X and Y" one by one (they aren't split again)
        self.handling_since = None  # when the request being handled started (the watchdog restarts a stuck one)
        self._rewording = False  # handling a phrase the meaning matcher rewrote; it isn't rewritten again
        self.do_missed = False  # Claude's "do" phrase matched nothing (then it isn't learned)
        self.claude_did = None  # (time, what you asked, Claude's one "do" phrase): for "remember that"
        self._claude_asked_back = None  # (time, request) Claude answered with a question: your answer completes it
        self.whisper = self.wake = None
        self.ignored = False  # last follow-up was chatter, not a request
        self.failed = False  # set by a skill's fail()
        self.follow_up = lambda: None  # wake word: listen once more without the name (set by start_voice)
        self.keep_following = lambda: None  # wake word: noise doesn't end the follow-up window (set by start_voice)
        self.recent = deque(maxlen=8)  # what happened without Claude since its last answer, passed on next time
        self.talk = deque(maxlen=12)  # the last few lines both ways, Claude's answers too, for "make these changes"
        self.transcript = deque(maxlen=400)  # this conversation, for "copy our conversation" (private mode isn't kept)
        self.exit_code = 0  # RESTART_CODE after "restart yourself"
        self.source = "text"  # how the current request came in: text / voice / follow
        self.from_claude = False  # handling one of Claude's "do" phrases: never send it back to Claude
        self._claude_saying = False  # what's being said is Claude's answer: the chat panel shows it as Claude's
        self._claude_parts = None  # sentences of Claude's answer said so far, while more of it streams in
        self.last_suggest = 0.0  # when Claude's last own suggestion was passed on, so it doesn't nag
        self.asking = None  # the question waiting for your answer, for the dashboard
        self.interrupted = False  # the last yes/no question was answered with a new request instead
        self.late_yes = None  # (until, fn): an offer that got no answer in time; a "yes" before `until` runs fn
        self._private = False  # this request is private: what's said in it isn't passed on to Claude
        self.background = False  # Claude answers on its own thread (set when JARVIS runs for real, not in tests)
        self.requests = 0  # requests taken from the inbox so far: did you ask something else while Claude thought?
        self._claude_busy = 0  # questions with Claude or waiting for it
        self._claude_gen = 0  # "stop" moves it on: questions asked before then are dropped
        self._claude_jobs = queue.Queue()
        self._claude_worker = None

    def state(self, name):
        if name == "idle" and self._claude_busy:
            name = "claude"  # back to rest, but Claude is still on a question: the orb keeps saying so
        # Music down while you talk to JARVIS (so it hears you), back up once it's done with what you said
        if name == "listening":
            audio.duck(True)
        elif name != "thinking":
            audio.duck(False)
        if self.ui:
            self.ui.set_state(name)

    def heard(self, text, outcome):
        """Show what speech recognition heard (and what JARVIS did with it) in the chat panel and the log."""
        print("%s   [heard] %s -> %s" % (time.strftime("%H:%M:%S"), text and repr(text), outcome))
        if self.show_hearing:
            self.chat("heard", ("heard \u201c%s\u201d  \u2192 %s" % (text, outcome)) if text else "\u2026 %s" % outcome)
            if self.ui and outcome.startswith(("ignored", "skipped", "couldn't")):
                self.ui.count_ignored()
        if self.ui and outcome.startswith("done"):  # "Jarvis, thanks" ends listening and never reaches the chat
            self.ui.feel(text)

    def understood(self, what):
        """What your words were taken to mean, for the voice bar."""
        # shortcut: a phrase with a blank ("volume {n}") shows nothing; fill it from match.slots if that's missed.
        if self.ui and what and "{" not in what:
            self.ui.show_understood(what)

    def claude_says(self, text, last=True):
        """Say Claude's own answer; the chat panel shows it as Claude's rather than JARVIS's. last=False: more
        sentences of the same answer follow, and the chat and history get the whole answer as one line."""
        if not last and self._claude_parts is None:
            self._claude_parts = []
        self._claude_saying = True
        try:
            if text:
                self.speaker.say(text)
            if last and self._claude_parts is not None:
                parts, self._claude_parts = self._claude_parts, None
                if parts:
                    self._said(" ".join(parts))
        finally:
            self._claude_saying = False

    def _said(self, text):
        if self._claude_saying and self._claude_parts is not None:
            self._claude_parts.append(text)  # one sentence of Claude's answer: noted with the rest at its end
            return
        self.chat("claude" if self._claude_saying else "jarvis", text)
        if self._private:
            return
        self.recent.append("JARVIS said: %s" % text)
        self.talk.append("JARVIS said: %s" % text)
        self.transcript.append("JARVIS: %s" % text)

    def keep_private(self):
        """The request being handled is private (a secret, a private note): it and what JARVIS says about it
        are left out of the lines Claude sees next time, and out of "where was I"."""
        self._private = True
        if self.ui:
            self.ui.forget_request()  # nor saved with the chat for after a restart
        for log in (self.recent, self.talk, self.transcript):
            lines = list(log)
            last = max((i for i, line in enumerate(lines) if line.startswith("User: ")), default=None)
            for _ in range(len(lines) - last if last is not None else 0):
                log.pop()
        self.skills.where_was_i.unlog()

    def chat(self, who, text):
        if self.ui:
            self.ui.add_chat(who, text, private=self._private)

    def load(self):
        """(Re)load the YAML files. Speech settings need a restart."""
        with open(os.path.join(CONFIG, "settings.yaml")) as f:
            self.settings = yaml.safe_load(f) or {}
        for key, value in load_local().items():  # this machine's own settings win, a section at a time
            base = self.settings.get(key)
            self.settings[key] = {**base, **value} if isinstance(base, dict) and isinstance(value, dict) else value
        self.name =self.settings.get("assistant_name", "Jarvis")
        self.names = [n.lower() for n in self.settings.get("names") or [self.name]]
        self.safety = Safety(os.path.join(CONFIG, "safety.yaml"))
        self.registry = Registry(os.path.join(CONFIG, "commands.yaml"))
        self.apps = Apps()  # everything in the app menu
        self.intents = None  # meaning matcher: other wordings of known phrases, before Claude
        try:
            cfg = self.settings.get("intents") or {}
            self.intents = IntentMatcher(os.path.join(CONFIG, "intents.yaml"), cfg.get("threshold", 0.72),
                                         extra=dict(self.apps.intents(), **command_phrases(self.registry)),
                                         learned=learned.load()["wordings"], wrong=learned.load()["wrong"],
                                         model=cfg.get("model"))
        except Exception as e:
            print("[intent] meaning matcher off: %r" % e)
        self.chat_replies = None  # its own replies to chat ("do you have any pets?"), before Claude
        self._chat_asked = None  # the topic of its question you're now answering ("Do you have any pets?")
        cfg = self.settings.get("chat_replies") or {}  # enabled: false turns them off; threshold: how close
        if self.intents and cfg.get("enabled", True):
            try:
                # (a tuned matcher model isn't the one chat's wordings and threshold were made with)
                embed = self.intents.embed if self.intents.model_dir == MODEL_DIR else Embedder(MODEL_DIR).embed
                self.chat_replies = ChatReplies(os.path.join(CONFIG, "chat.yaml"), embed,
                                                cfg.get("threshold", 0.8))
            except Exception as e:
                print("[chat] chat replies off: %r" % e)
        self.browser = Browser(self.registry)
        self.claude = Claude(self.settings.get("claude") or {}, self.name, self.settings.get("user_name") or "the user",
                             self._abilities())
        if hasattr(self, "executor"):
            self.executor.safety = self.safety

    def ask(self, question):
        """Ask a yes/no question; the answer can be typed or spoken."""
        return is_yes(self._yes_or_no(question), question if isinstance(question, str) else question[0])

    def _yes_or_no(self, question):
        """The answer to a yes/no question. A clear new request isn't one ("Open hot star" to "Did you mean X?"): it goes
        back in the queue to be done next, and the question counts as unanswered."""
        self.interrupted = False
        self.yes_no = True
        answer = self._answer(question)
        said = clean(answer, self.names, self.settings.get("heard_as") or ()) if answer else ""  # (no full stop, no name)
        if said and not is_yes(said, question if isinstance(question, str) else question[0]) \
                and not NO.match(said) and not NOT_YES.search(said) and self._new_request(said, answer):
            return None
        return answer

    def _new_request(self, said, answer):
        """True (and `answer` queued to be done next) if `said` is a clear request, not an answer ("Zoom out")."""
        if not (self.registry.match_exact(said) or self.browser.parse(said)
                or any(p.match(said) for s in self.skills.all for p, _fn in s.rules)
                or (self.intents and self.intents.match(said)[0])):
            return False
        self.inbox.put(("again", answer))
        self.interrupted = True
        return True

    def choose(self, question, options):
        """Ask "X, or Y?": the option picked ("the first", "Y", "pause"), or None for "neither"/no answer."""
        answer = (self._answer(question) or "").lower().strip(" .!?")
        # "nevermind, leave it": dropped altogether, not "neither" (unless it's an option itself: "skip it")
        self.dropped = bool(re.search(persona.NEVER_MIND, answer)) and answer not in options
        if not answer or self.dropped or re.match(r"^(?:no|nope|neither|none|nothing|never ?mind|cancel)\b", answer):
            return None
        ordinals = (("first", "second", "third", "fourth", "fifth", "sixth"), ("1st", "2nd", "3rd", "4th", "5th", "6th"),
                    ("one", "two", "three", "four", "five", "six"), ("1", "2", "3", "4", "5", "6"))
        # "the biztel one" names an option: that one, not the first
        filler = {"the", "a", "an", "that", "this", "please", "folder", "file", "download", "open", "pick", "want"}
        said = set(re.findall(r"[a-z']+", answer)) - set(sum(ordinals, ())) - filler
        overlap = [len(said & set(re.findall(r"[a-z']+", o.lower()))) for o in options]
        best = max(overlap)
        if best and overlap.count(best) == 1:
            return options[overlap.index(best)]
        for words in ordinals:  # "the second one": second, not one
            hit = [i for i, w in enumerate(words) if re.search(r"\b%s\b" % w, answer) and i < len(options)]
            if len(hit) == 1:
                return options[hit[0]]
        self._new_request(answer, answer)  # "Zoom out" to "Power mode, or private mode off?" is done next, not lost
        return None

    def _answer(self, question):
        """Say `question` and wait for the typed or spoken answer (None if none came)."""
        self.asking = question if isinstance(question, str) else question[0]
        self.speaker.say(question)
        self.follow_up()  # "yes" without saying the name first
        timeout = self.settings.get("confirm_timeout", 8) if self.source != "remote" else 90  # typed on a phone, or Chat every 5 s
        sys.stdout.write("  [yes/no, typed or spoken] (%ds) > " % timeout)
        sys.stdout.flush()
        deferred = []  # reminders and heads-ups that arrive mid-question wait until it's answered
        deadline = self.speaker.done_at() + timeout
        try:
            while True:
                # Counted from when the question has been said: its real audio can outlast the first guess.
                deadline = max(deadline, self.speaker.done_at() + timeout)
                left = deadline - time.time()
                if left <= 0:
                    raise queue.Empty
                try:
                    kind, answer = self.inbox.get(timeout=min(left, 0.5))
                except queue.Empty:
                    continue
                if kind not in ("say", "note", "ask", "offer", "task", "ctl", "claude"):  # (a task's next step waits for the answer too)
                    break
                deferred.append((kind, answer))
        except queue.Empty:
            print()
            return None
        finally:
            self.asking = None
            self.yes_no = False  # set just before a yes/no question: the phone page offers Yes / No only then
            for item in deferred:
                self.inbox.put(item)
        if kind in ("voice", "follow"):
            print(answer)
        if kind in ("text", "voice", "follow", "remote"):
            self.chat("you", answer)
            return answer
        return None

    def handle(self, raw, follow_up=False):
        """follow_up: said without the name after an answer; then only a clear request goes to Claude.
        Sets self.ignored when it was treated as chatter."""
        self._depth += 1
        if self._depth == 1:
            self.asked_at = time.time()
        try:
            return self._handle(raw, follow_up)
        finally:
            self._depth -= 1

    def _handle(self, raw, follow_up):
        self.ignored = False
        raw = raw.strip()
        if not raw:
            return True
        if raw.startswith("/"):
            return self._slash(raw)
        if self.skills.dictation.typing(raw):  # dictating: typed as heard, never reworded or taken as a command
            return True

        self.memory.seen()
        self._private = False
        text = clean(raw, self.names, self.settings.get("heard_as") or ())
        if not text:
            self.speaker.say(persona.lines("attention", persona.address(self.settings)))
            return True

        late, self.late_yes = self.late_yes, None
        if late and time.time() < late[0] and YES.match(text) and len(text.split()) <= 3:
            self.heard(text, "a late yes to the question before")
            late[1]()
            return True

        self.recent.append("User: %s" % text)
        self.talk.append("User: %s" % text)
        self.transcript.append("User: %s" % text)
        low = text.lower()
        if not self._rewording and not self.from_claude:  # whatever you say next, its question is answered
            self._chat_asked = self.chat_replies.take() if self.chat_replies else None
        # "cancel that" with nothing to undo is just a never mind (small talk below)
        if undo.UNDO.match(text) and (self.last_undo or not re.fullmatch(persona.NEVER_MIND, low.strip(" .!?,"))):
            if self._guess and time.time() - self._guess[0] < FIX_SECONDS:  # maybe the wrong one: Claude checks
                outcomes.log("undone", self._guess[1], self._guess[2])
            return self._undo()
        fix = None if self._rewording or self.from_claude else CORRECTION.match(text)
        if fix and self._guess and time.time() - self._guess[0] < FIX_SECONDS:
            return self._wrong(fix.group("meant"))
        again = None if self._rewording or self.from_claude else SAID_AGAIN.match(text)
        if again:
            self.speaker.say(persona.lines("said_again", persona.address(self.settings)))
            text = again.group("rest").strip()
            low = text.lower()
        if not self._rewording and not self.from_claude:
            self._guess = None  # anything else said: "that's wrong" next is about whatever this does
        phrase = None if self._rewording else self.context.follow_up(text)
        if phrase:  # "a bit more", "make it 70", "and firefox too": about what JARVIS just did
            self.heard(text, "means \"%s\"" % phrase)
            return self._reword(phrase)
        # "it's too loud" with nothing just done: a listed wording (volume down), not a lost follow-up
        if not self._rewording and not self.from_claude and sounds_like_follow_up(text) and not (
                self.intents and self.intents.early(text)):
            self.heard(text, "a follow-up, but there's nothing recent to apply it to")
            lost = persona.lines("lost_track", persona.address(self.settings))
            self.speaker.say(lost if context.MORE.match(text) or context.LESS.match(text) else lost[0])
            return True
        self._text = text  # what's being handled (the rewritten phrase, when one was), for self.context
        if low in CHAT_PHRASES:
            return self._slash(CHAT_PHRASES[low])
        phrase = self.intents.early(text) if self.intents and not self._rewording else None
        if phrase:  # a listed other wording, word for word: before any pattern can misread it
            self.heard(text, "means \"%s\"" % phrase)
            self.handled(text, "wording", phrase)
            return self._reword(phrase)
        # Before the skills: "close Jarvis" isn't an app, nor a project. Claude's "do" can't close JARVIS.
        about_me = None if self.from_claude else self._about_me(text)
        if about_me is not None:
            return about_me
        if low in OPEN_CLAUDE:  # before the skills: "open claude in vs code" isn't a project
            if self.claude.open_terminal():
                self.speaker.say(["Claude's already open, here it is.", "Here's Claude."])
            else:
                self.speaker.say(["Sure, opening Claude.", "Okay, bringing up Claude."])
            return True
        if low in OPEN_CLAUDE_VSCODE:
            open_in_vscode()
            self.speaker.say(["Sure, opening Claude in VS Code.", "Okay, Claude's coming up in VS Code."])
            return True
        if REMOTE_CONTROL.match(text.strip(" .!?")):
            self.speaker.say("Starting Remote Control in a new Claude chat in VS Code.")
            if not start_remote_control():
                self.speaker.say("I typed /remote-control in the new chat, but couldn't send it. Press Enter there.")
            return True
        m = ASK_CLAUDE_VSCODE.match(text)
        if m:
            open_in_vscode(m.group(1))
            self.speaker.say(["Done, I've passed that to Claude in VS Code.", "Okay, Claude in VS Code has it."])
            return True
        if CLAUDE_HERE.match(text.strip(" .!?")) and self._claude_here():
            return True
        if self.skills.first(text) or self._personal(text):
            return True
        self.failed = False  # a skill's fail(): "I don't see a browser open"
        if self.skills.handle(text):
            if self.failed:
                self.context.forget()  # "a bit more" after it couldn't zoom isn't another try
            else:
                self.context.done(text)
            self.last_request = text  # "do that again" after a skill too, not the command before it
            return True
        self.last_request = text
        if not self.from_claude and ASK_CLAUDE.match(text.strip(" .!?")):
            self.heard(text, "for Claude")
            self._ask_claude(text)
            return True

        fresh = ANOTHER.match(text)
        if fresh and self.app_for(apps.OPEN, "%s %s" % fresh.groups())[0]:
            text = "%s %s" % fresh.groups()  # "open another chrome" runs "open chrome", which starts a new window
        elif self._go_to_open_app(text):
            return True
        # 1. Other wording with a value ("put milk on my to-do list"), 2. exact command, 3. an installed app,
        # 4. browser phrase, 5. same meaning in other words, 6. close-enough spelling, 7. Claude.
        phrase = self.intents.fill(text) if self.intents and not self._rewording else None
        if phrase and not self.browser.parse(text):
            # (unless what was said opens a site itself: "navigate to youtube" isn't directions to "youtube")
            self.heard(text, "means \"%s\"" % phrase)
            return self._reword(phrase)
        if self._close_app(text):  # before the command list, whose "close {app}" can't find real process names
            return True
        match = self.registry.match_exact(text)
        if match and not self._not_running(match):
            self.handled(text, "command", (match.command.get("say") or [""])[0], value=bool(match.slots))
            return self._run_match(match)
        if self._open_app(text):
            return True
        action = self.browser.parse(text)
        if action and action.choices:  # "open my github": personal or work?
            picked = self.choose(action.question, list(action.choices))
            if not picked:
                self.speaker.say(["Okay, leaving it.", "Alright, never mind."])
                return True
            action = action.choices[picked]
        if action:
            self.understood(action.description)
            if action.browser:
                run = self.registry.browsers[action.browser]
                self.last_app = run.get("process") or os.path.basename(run["run"].split()[0])
            self.executor.run(action.shell(self.registry.browsers), reply=[p % action.description for p in ("Opening %s", "Sure, opening %s", "Okay, pulling up %s")],
                              window=True)
            return True
        # "workspace three" and "workspace 3" are the same: matched nothing as said, so the other spelling is tried
        # (before the meaning match, which takes nearly anything as its nearest phrase)
        for other in dict.fromkeys((numbers.as_digits(text), numbers.as_words(text))):
            if other == text:
                continue
            self.failed = False
            if self.skills.handle(other):
                self.heard(text, "means \"%s\"" % other)
                if self.failed:
                    self.context.forget()
                else:
                    self.context.done(other)
                self.last_request = other
                return True
            match = self.registry.match_exact(other)
            if match and not self._not_running(match):
                self.heard(text, "means \"%s\"" % other)
                self.handled(other, "command", (match.command.get("say") or [""])[0], value=bool(match.slots))
                return self._run_match(match)
        # "Open YouTube and turn the volume down": two requests, if each part is understood on its own.
        # (Before the meaning match, which could take the whole sentence as just one of them.)
        parts = self._split(text)
        if parts:
            self.heard(text, "%d requests: %s" % (len(parts), " / ".join(parts)))
            self._splitting = True
            try:
                for part in parts:
                    self.handle(part)
            finally:
                self._splitting = False
            return True
        # Same meaning, other words: rewritten to a phrase JARVIS knows, then handled again.
        phrase, score = self.intents.match(text) if self.intents and not self._rewording else (None, 0)
        if phrase and OPENS.match(phrase) and COMPLAINT.search(text):
            phrase = None
        if phrase and OPENS.match(phrase) and not OPENS.match(text) and score < 0.99 and not self.from_claude:
            # A guess that opens a file, site or app, when you didn't say "open" yourself: asked first ("show me recent
            # shared files" opened one).
            question = "%s?" % (phrase[0].upper() + phrase[1:])
            answer = self._yes_or_no(question)
            if self.interrupted:
                return True
            if is_yes(answer, question):
                if self.settings.get("learn", "ask") != "off" and learned.worth_learning(text, phrase, learned.load()):
                    learned.remember(text, phrase, why="you said yes")
                    self.intents.learn(text, phrase)
            else:
                if answer and NO.match(answer) and teaching.fit_to_send(text) and not self._private:
                    self.intents.block(text, phrase)  # never guessed again: Claude gets it below
                    learned.wrong(text, phrase, why="you said no to \u201c%s\u201d" % question)
                self.heard(text, "not \"%s\": you said no" % phrase)
                if getattr(self, "dropped", False):
                    return True
                phrase = None
        if phrase:
            self.heard(text, "means \"%s\" (%.2f)" % (phrase, score))
            self.handled(text, "meaning", phrase, score=score)
            return self._reword(phrase)
        match = self.registry.match_fuzzy(text)
        if match:
            self.handled(text, "fuzzy", (match.command.get("say") or [""])[0], value=bool(match.slots))
            return self._run_match(match)
        # Chat that isn't a request ("do you have any pets?"): its own reply, no Claude needed. First, your answer
        # to what it just asked you ("yes, a dog"); a question of your own goes on and is matched as usual.
        if self._chat_asked and not self.from_claude:
            reply = self.chat_replies.answer(self._chat_asked, text, persona.address(self.settings), self.name)
            if reply:
                self.heard(text, "your answer to its question (%s)" % self._chat_asked)
                self.context.forget()
                self.speaker.say(reply)
                return True
        reply = None if self.from_claude or not self.chat_replies else self.chat_replies.reply(
            text, persona.address(self.settings), self.name, self.settings.get("real_name"))
        if reply:
            self.heard(text, "chat (%s %.2f)" % self.chat_replies.last)
            self.context.forget()  # "a bit more" after a chat isn't the volume from before
            self.speaker.say(reply)
            return True

        # In a conversation (a follow-up, no name needed) everything you say is meant for JARVIS, so it
        # goes through like any request. Only empty noise ("uh", a cough) is dropped, quietly.
        if follow_up and not worth_asking(text, self.names):
            if re.search(r"\b(?:no|nope|nah)\b", low):  # "No no no", "Yeah, no.": about what it just did, not noise
                self.heard(text, "a no to what I just did")
                self.speaker.say("Okay. Say undo that to reverse it." if self.last_undo else
                                 ["Okay, I'll leave it.", "Alright, leaving it."])
                return True
            self.heard(text, "ignored (just noise)")
            self.recent.append("JARVIS ignored that (just noise)")
            self.ignored = True
            return True
        if self.from_claude:
            self.do_missed = True  # (so it isn't learned as a wording)
            self.heard(text, "Claude's \"do\" phrase matched nothing; skipped")
            self._miss(text, "claude-do")
            return True
        if not worth_asking(text, self.names):
            self.heard(text, "ignored (too short or unclear to ask Claude)")
            self._miss(text, "unclear")
            self.recent.append("JARVIS ignored that (too short or unclear)")
            self.speaker.say(persona.lines("didnt_catch", persona.address(self.settings)))
            return True
        if self._unsure(text):
            return True
        if self.skills.notes.answer(text):  # "where did I park": a note answers it, no Claude needed
            return True
        if self.skills.lookup.answer(text):  # "who is Alan Turing": Wikipedia answers it, no Claude needed
            return True
        if self.whisper and self.whisper.unsure(raw):  # likely misheard: not worth a Claude call
            self.heard(text, "ignored (not sure it heard that right)")
            self._miss(text, "unclear")
            self.recent.append("JARVIS ignored that (too unclear)")
            if follow_up:  # room noise in a follow-up shouldn't make it apologise over and over
                self.ignored = True
            else:
                self.speaker.say(persona.lines("didnt_catch", persona.address(self.settings)))
            return True
        self._miss(text, "claude" if self.mode != "sys" else "unknown")
        if self.mode == "sys":
            self.speaker.say(persona.lines("not_on_list", persona.address(self.settings)))
        else:
            self._ask_claude(text)
        return True

    def handled(self, text, how, phrase="", skill="", score=0.0, value=False):
        """Record a request JARVIS handled (core/outcomes.py), so teaching knows what you lean on and which of its
        matches only just got there. What was said is only kept when it could be taught from: no value in it, no
        number or secret, not a private request. `teaching.log: false` turns it off."""
        if self._rewording or self.from_claude or self._private:
            return
        self.understood(phrase or re.sub(r"(?<!^)([A-Z])", r" \1", skill))  # "BrowserTabs" -> "Browser Tabs"
        if value or not teaching.fit_to_send(text):
            text = ""
        elif how == "pattern":
            phrase = text.lower().strip()  # no value in it: what you said is itself a phrase JARVIS knows
        if text and how in ("meaning", "wording") and phrase and "{" not in phrase:
            self._guess = (time.time(), text, phrase)  # for "that's not what I said"
        if self._correcting and text and phrase and "{" not in phrase and how != "fuzzy":
            said, self._correcting = self._correcting, None  # "no, I meant X": what you said means X's phrase
            kept, refused = teaching.teach(self, [(said, phrase)], "you corrected me")
            print("[teaching] %s" % ("learned %r means %r" % kept[0] if kept else "not keeping %r for %r: %s" % refused[0]))
        if not (self.settings.get("teaching") or {}).get("log", True):
            return
        outcomes.log(how, text, "" if "{" in phrase else phrase, skill, score)

    def _miss(self, text, outcome):
        guess, score = self.intents.nearest if self.intents else (None, 0.0)
        misslog.log(text, outcome, guess, score)

    def _personal(self, text):
        """Small talk, reminders, "do that again" and friends: answered instantly, without Claude."""
        user = persona.address(self.settings)
        if persona.AGAIN.match(text):
            if self.last_request:
                return self.handle(self.last_request)
            self.speaker.say(persona.lines("nothing_to_repeat", user))
        elif persona.WHAT_DID_YOU_SAY.match(text):
            self.speaker.say(self.speaker.last or persona.lines("nothing_said", user))
        elif persona.CLOSE_IT.match(text):
            if self.ui and self.ui.card_visible():
                self.ui.close_card()  # the card on screen is the likeliest "it"
            elif self.skills.windows.close_window():  # then the window you're looking at
                pass
            elif self.last_app:
                return self.handle("close %s" % self.last_app)
            else:
                name = (self._answer(pick(persona.lines("close_what", user))) or "").strip(" .!?")
                if name and not re.match(r"^(?:no|nope|nothing|never ?mind|cancel|leave it)\b", name, re.I):
                    return self.handle("close %s" % name)  # "VSCode": close it, not open it
                self.speaker.say(persona.lines("never_mind", persona.address(self.settings)))
        else:
            # Reminders live in the day tracker now (skills/todos.py).
            # A short "nope" or "pretty good" to its own question gets an answer that fits, not the usual small talk.
            reply = self.chat_replies.answer(self._chat_asked, text, user, self.name, quick=True) \
                if self._chat_asked and not self.from_claude else None
            feel = getattr(getattr(self.ui, "bar", None), "feeling_now", None)  # the face's mood, for "how are you"
            reply = reply or persona.small_talk(text, user, self.name, self.names, self.settings.get("real_name"),
                                                feel and feel())
            if not reply:
                return False
            self.context.forget()  # "thanks", "tell me a joke": talk, so "more" next means nothing
            self.speaker.say(reply)
        return True

    def offer(self, name):
        """Offer a command you usually run around this time of day."""
        cmd = next((c for c in self.registry.commands if c["name"] == name), None)
        if not (cmd and cmd.get("say")):
            return
        if self.ask(pick(persona.lines("habit_offer", persona.address(self.settings), cmd["say"][0]))):
            self.handle(cmd["say"][0])
        else:
            self.speaker.say(persona.lines("never_mind", persona.address(self.settings)))

    def _ask_claude(self, text, image=None):
        """Ask Claude about `text`. When JARVIS runs for real (self.background) Claude answers on a thread of its
        own and the answer comes back through the main loop ("claude"), so what you say meanwhile is done at once
        instead of waiting behind it. A second question waits for the first: one conversation, one at a time."""
        recent = list(self.recent)[:-1]  # the last line is this request itself
        self.recent.clear()  # Claude sees these now; what happens from here on is for its next question
        self.context.forget()  # "keep going" after Claude's answer isn't "volume up" from before
        print("  [claude] not in the command list, asking Claude (%s, decided in %.2f s)..." % (
            self.claude.model, time.time() - self.asked_at))
        self.chat("sys", "Asking Claude (%s)..." % self.claude.model)
        known = " ".join(k for k in (self._focus_line(), self._state_line(), self.projects.context(text),
                                     self.skills.notes.for_claude(text)) if k)
        job = {"text": text, "prompt": text + ("\n\n[%s]" % known if known else ""), "recent": recent,
               "image": image, "about": self._about(), "source": self.source, "seq": self.requests,
               "gen": self._claude_gen}
        if not image:
            claude_sound()  # in place of the end knock, not "Thinking.": "still working" follows only if Claude is slow
            if self._claude_busy:
                self.speaker.say(persona.lines("queued", persona.address(self.settings)))
            elif re.search(r"\bclaude\b", text, re.I):
                self.speaker.say(persona.lines("asking_claude"))  # you named Claude, so say so
        if not self.background:
            self.state("claude")
            self._claude_send(job)
            self.state("thinking")
            self._claude_done(job)
            return
        self._claude_busy += 1
        self.state("claude")
        self._claude_jobs.put(job)
        if not self._claude_worker:
            self._claude_worker = threading.Thread(target=self._claude_work, name="claude", daemon=True)
            self._claude_worker.start()

    def _claude_work(self):
        """The background thread: asks Claude each question in turn and hands the answer to the main loop."""
        while True:
            job = self._claude_jobs.get()
            try:
                if job["gen"] == self._claude_gen:  # (not dropped by "stop" while it waited)
                    self._claude_send(job)
            except Exception as e:  # a broken answer must never stop the thread: later questions would hang
                traceback.print_exc()  # the log keeps where it broke; the chat only gets the reason
                job["error"] = str(e)
            finally:
                self.inbox.put(("claude", job))

    def _later(self, job, line):
        """Claude's answer after you've asked something else meanwhile: say which one it answers."""
        return pick(persona.LINES["earlier"]) + line if line and self.requests != job["seq"] else line

    def _claude_send(self, job):
        """Ask Claude: sets job["answer"] (None if "stop" ended it) or job["error"]."""
        def filler(lines):
            if self.requests == job["seq"]:  # you've moved on to something else: no "still on it" over that
                self.speaker.say(lines)
        # If Claude is slow, say something now and then so the silence doesn't feel broken.
        fillers = [threading.Timer(delay, filler, [lines]) for delay, lines in (
            (3, persona.lines("still_working", persona.address(self.settings))),
            (16, persona.lines("slow", persona.address(self.settings))))]
        for timer in fillers:
            timer.daemon = True
            timer.start()

        started = []

        def speak_early(line, last=True):
            # The spoken part streams in first, a sentence at a time: say each now, while Claude writes the rest.
            for timer in fillers:
                timer.cancel()
            if line and not started:
                started.append(True)
                print("  [claude] answered:")
                line = self._later(job, line)
            self.claude_says(line, last)

        job["answer"] = None
        try:
            job["answer"] = self.claude.ask(job["prompt"], job["recent"], on_say=speak_early, image=job["image"],
                                            about=job["about"])
        except Stopped:
            pass  # you said "stop"
        except ClaudeError as e:
            job["error"] = str(e)
        finally:
            for timer in fillers:
                timer.cancel()
            if started and self._claude_parts is not None:
                self.claude_says("")  # stopped mid-answer: what was said still goes to the chat and history

    def _claude_done(self, job):
        """On the main loop: say and do what Claude answered."""
        if job.get("error"):
            self.speaker.say(persona.lines("problem", persona.address(self.settings), job["error"].rstrip(".")))
            return
        answer, text = job.get("answer"), job["text"]
        if not answer:
            return
        if not answer["steps"] and answer["run_now"] and " && " in answer["command"]:
            # Claude chained commands anyway: run them as separate steps, so each can be checked and stopped.
            answer["steps"] = [{"command": part.strip()} for part in answer["command"].split(" && ")]
            answer["command"] = ""
        dos = (answer["do"] if isinstance(answer["do"], list) else [])[:5]
        # "did <name> email me": Claude copied a pattern with its blank instead of filling it in. Never run (it
        # searched for "<name>"), never learned (core/learned.py); owned up to below when it was all Claude sent.
        blank = [d for d in dos if learned.BLANK.search(str(d))]
        dos = [d for d in dos if d not in blank]
        # Several actions: one task, each step checked and the whole thing on a card (skills/tasks.py).
        plan = answer["task"] if isinstance(answer["task"], dict) else {"steps": answer["task"]} if isinstance(
            answer["task"], list) else {}
        steps = [{"do": str(d)} for d in dos] + list(plan.get("steps") or []) + list(answer["steps"] or [])
        if len(steps) > 1 or plan.get("steps"):
            dos = []
        if answer["say"]:
            # One "do" phrase says its own result ("You have 15 to-dos"): Claude's guess at it ("your four
            # to-dos") would be said twice and may be wrong. A mishearing note is still said.
            if not answer["spoken"] and not (dos and not answer["misheard"]):
                print("  [claude] answered:")
                self.claude_says(self._later(job, answer["say"]))
        # Claude knows its own answer and the "thinking" lines say nothing; what else happened meanwhile is new to it
        for line in [l for l in self.recent if l.startswith("JARVIS said: ") and (
                WAIT_LINE.match(l[13:]) or answer["say"] and " ".join(l.split()).endswith(
                    " ".join(str(answer["say"]).split())))]:  # (said a sentence at a time: rejoined with spaces)
            self.recent.remove(line)
        if blank and not steps:
            self.recent.append("JARVIS couldn't do \"%s\": <...> is a blank to fill in, not something it can do" %
                               blank[0])
            self.speaker.say(["Sorry, I couldn't actually do that one.", "Sorry, that didn't work after all."])
        for phrase in dos:
            self.chat("sys", "do: %s" % phrase)
            self.from_claude = True
            self.do_missed = False
            try:
                self.handle(str(phrase))
            finally:
                self.from_claude = False
            if self.do_missed and len(dos) == 1 and not job.get("retry"):
                # Claude echoed your words ("what's new on my drive") instead of picking a listed phrase: one more
                # go, told it missed. Its new phrase then runs and is offered for learning as usual.
                print("  [claude] its \"do\" phrase matched nothing; asking once more")
                retry = dict(job, retry=True, recent=[], prompt=job["prompt"] + RETRY_NOTE % phrase)
                if self.background:
                    self._claude_busy += 1
                    self._claude_jobs.put(retry)
                else:
                    self._claude_send(retry)
                    self._claude_done(retry)
                return
            if self.do_missed:  # Claude may already have said it's doing it: don't leave that standing
                self.recent.append("JARVIS couldn't do \"%s\": none of its abilities matched it" % phrase)
                self.speaker.say(["Sorry, I couldn't actually do that one.", "Sorry, that didn't work after all."])
        if len(dos) == 1 and not self.do_missed:
            said = teaching.fixed(text, answer["misheard"])
            back = self._claude_asked_back
            # "pull up big boss" -> "which one?" -> "a series on Hotstar": what you asked first is what to keep
            self.claude_did = (time.time(), back[1] if back and time.time() - back[0] < 120 else said, str(dos[0]))
            self._learn(said, str(dos[0]))  # learned as you meant to say it
        self._claude_asked_back = (time.time(), teaching.fixed(text, answer["misheard"])) \
            if not dos and str(answer["say"] or "").rstrip().endswith("?") else None
        if answer["details"]:
            print("  " + str(answer["details"]).replace("\n", "\n  "))
            self.chat("claude", str(answer["details"]))
        command = answer["command"]
        if command:
            print("  command: %s" % command)
            self.chat("sys", "command: %s" % command)
            if answer["run_now"]:
                out = self.executor.run(command, reply=persona.lines("done"),
                                        output=bool(answer["output"]),
                                        question=["Want me to run it?", "Should I go ahead and run it?"],
                                        on_output=lambda o: o if 0 < len(o) <= 120 else "")
                if out and (len(out) > 120 or SHOW_ASKED.search(text)):  # "show ..." wants a card, even if short
                    print("  " + out.replace("\n", "\n  "))
                    self._read_out(text, command, out)
                elif out:
                    self.recent.append("Command output: %s" % out)
        if answer["save"]:
            self._save(answer["save"], answer["command"])
        if answer["remember"]:
            self.skills.notes.offer(answer["remember"])
        if answer["suggest"]:
            self._suggest(answer["suggest"])
        if isinstance(answer["show"], (dict, list)):
            self.show(answer["show"])
        misheard = answer["misheard"]
        if isinstance(misheard, dict) and misheard.get("meant"):
            self.chat("sys", "misheard: \u201c%s\u201d, probably \u201c%s\u201d" % (misheard.get("heard") or text,
                                                                               misheard["meant"]))
        if answer["fix"]:
            # Fix straight away only if you asked for a change; a complaint gets asked about first.
            if FIX_ASKED.search(text) or self.ask(["Want me to get that fixed?", "Shall I have Claude fix that?"]):
                self._fix_jarvis(answer["fix"])
            else:
                self.speaker.say(["Okay, I'll leave it as it is.", "Sure, no fix for now."])
        if not dos and steps:  # last: its card goes over anything shown above, and its steps take a while
            self.skills.tasks.start(text, dict(plan, steps=steps))

    def _about_me(self, text):
        """Close or restart JARVIS, or have Claude Code change it: what handle() returns (False ends JARVIS),
        or None when the request isn't about JARVIS itself."""
        me = _names_regex(self.names)
        if re.match(QUIT_ME % me, text, re.IGNORECASE):
            if self.ask(["Close me? You'll have to start me again from the app menu.", "Shut me down completely?"]):
                return False
            self.speaker.say(["Okay, I'll stay.", "Sure, I'm staying."])
            return True
        if re.match(RESTART_ME % me, text, re.IGNORECASE):
            self.exit_code = RESTART_CODE
            return False
        m = ASK_CLAUDE_ME.search(text)
        if not m or not re.search(MENTIONS_ME % me, text, re.IGNORECASE):
            return None
        task = m.group(2).strip(" ,.")
        said = list(self.talk)[:-1]  # the last line is this request itself
        if POINTS_BACK.search(task) and said:
            task += "\n\nWhat was said with JARVIS just before this:\n" + "\n".join(said)
        self._fix_jarvis({"task": task, "size": "big" if m.group(1) else "small"})
        return True

    def _fix_jarvis(self, fix):
        """You asked for a change to JARVIS itself: Claude Code does it in this project, in a terminal for
        a small fix or in VS Code for a big one. Edits still go through the safety hook."""
        if not isinstance(fix, dict) or not str(fix.get("task") or "").strip():
            return
        task = FIX_PROMPT % str(fix["task"]).strip()
        self.chat("sys", "fix for %s (%s): %s" % (self.name, fix.get("size") or "small", fix["task"]))
        if fix.get("size") == "big":
            self.executor.run("code %s" % shlex.quote(HERE), reply="", window=True)
            threading.Timer(3, open_in_vscode, [task]).start()  # give VS Code time to open the project first
            self.speaker.say("That's a bigger job, so I've opened my project in VS Code with Claude on it.")
        else:
            self.claude.open_terminal(cwd=HERE, prompt=task,
                                      model=(self.settings.get("claude") or {}).get("fix_model"))
            self.speaker.say("Claude's fixing that in a terminal. Restart me when it's done.")

    def _abilities(self):
        """What JARVIS itself understands, for Claude's "do" (built into its system prompt)."""
        reg = self.registry
        searchable = [site for site, info in reg.sites.items() if info.get("search")]
        saved = [c["say"][0] for c in reg.commands if c.get("say")]
        return "\n  ".join(line for line in (
            *registry.abilities(),
            *ABILITIES,
            "sites: \"open <site>\" (several: \"open gmail and youtube\"), add \"in chrome\"/\"in firefox\": %s"
            % ", ".join(reg.sites),
            "search: \"search <site> for <thing>\" on %s; \"google <thing>\"" % ", ".join(searchable),
            "tab groups: \"open my <group> tabs\": %s" % ", ".join(reg.tab_groups) if reg.tab_groups else "",
            "saved commands (exact phrases): %s" % "; ".join(saved),
        ) if line)

    def _claude_here(self):
        """"Open a new Claude chat here": Claude Code in the focused VS Code window, or a Claude terminal in the
        focused terminal's folder. False when it's some other window (the browser's claude.ai, as before)."""
        win = desktop.active_window()
        if win and "jarvis" in win.wm_class:  # JARVIS's own card/chat: the window under it
            win = next((w for w in reversed(desktop.windows()) if "jarvis" not in w.wm_class and w.title), None)
        if not win:
            return False
        if "code" in win.wm_class:
            open_in_vscode(here=True)
            self.heard(self._text, "Claude here: VS Code")
            self.speaker.say(["Sure, opening Claude here in VS Code.", "Okay, Claude's coming up in VS Code."])
            return True
        if any(t in win.wm_class for t in TERMINALS) and not re.search(r"\b(?:folder|directory)\b", self._text):
            p = self.projects.in_title(win)
            m = re.search(r":\s*(~?/[^\s]*)\s*$", win.title or "")  # "user@host: ~/Downloads"
            folder = p.path if p else os.path.expanduser(m.group(1)) if m else None
            self.heard(self._text, "Claude here: terminal in %s" % (folder or "an unknown folder"))
            if folder and os.path.isdir(folder):
                self.claude.open_terminal(cwd=folder)
                self.speaker.say("Opening Claude in %s." % os.path.basename(folder.rstrip("/")))
            else:
                self.claude.open_terminal()
                self.speaker.say("I can't tell that terminal's folder, so here's the usual Claude terminal.")
            return True
        return False

    def _focus_line(self):
        """Which window the user is looking at, and its project, so "push" or "run the tests" means that one."""
        win = desktop.active_window()
        if win and "jarvis" in win.wm_class:
            win = next((w for w in reversed(desktop.windows()) if "jarvis" not in w.wm_class and w.title), None)
        p = self.projects.focused()
        if not (win or p):
            return ""
        line = "Focused window: %s (%s)." % (win.title or "untitled", win.wm_class.split()[-1]) if win else ""
        if p:
            line += " Its project: %s, folder %s. Run git and other commands there (git -C <folder>), not in %s." % (
                p.name, p.path, WORKSPACE)
        return line

    def _state_line(self):
        """What JARVIS knows right now that Claude can't see: where you are, the next meeting, the cards up, Chrome."""
        parts = []
        if self.source == "remote":
            parts.append("Asked from the phone, away from the desk: they see the chat and cards there, not the screen.")
        try:
            parts.append(self.skills.calendar.for_claude())
        except Exception as e:  # context is a nice-to-have: never a reason the question fails
            print("[claude] no meeting line: %r" % e)
        cards = []
        for card in (self.ui.open_cards() if self.ui else [])[:3]:
            links = re.findall(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", str(card.get("text") or ""))[:3]
            buttons = [c.get("label") for c in card.get("choices") or [] if isinstance(c, dict)][:4]
            cards.append('"%s"%s%s' % (card.get("title") or "untitled",
                                       " links: " + ", ".join("%s %s" % l for l in links) if links else "",
                                       " buttons: " + ", ".join(map(str, buttons)) if buttons else ""))
        if cards:
            parts.append("Cards on screen: %s." % "; ".join(cards))
        tabs = (chrome_link.call("tabs", timeout=0.5) or {}).get("tabs")
        if tabs is None:
            parts.append("JARVIS Link (Chrome) isn't answering: Chrome is closed or the extension is off, so tab "
                         "commands can't work now.")
        else:
            front = next((t for t in tabs if t.get("active")), None)
            parts.append("Chrome: %d tabs open%s." % (len(tabs), ", in front: %s (%s)" % (
                front["title"][:80], front["url"][:120]) if front else ""))
        return " ".join(p for p in parts if p)

    def _about(self):
        """The line that tells Claude who is asking, how, and how much it's been used today."""
        user = self.settings.get("user_name") or "the user"
        how = "typed" if self.source in ("text", "remote") else "by voice"
        uses = sorted((self.memory.data.get("uses") or {}).items(), key=lambda kv: -kv[1])[:5]
        usage = self.claude.usage_today()
        parts = ["%s asking for %s, %s" % (self.name, user, how), time.strftime("%a %-d %b, %-I:%M %p")]
        if uses:
            parts.append("%s's most used commands: %s" % (user, ", ".join("%s (%d)" % kv for kv in uses)))
        parts.append("your use by %s today: %d questions, ~%dk tokens" % (
            self.name, usage["questions"], round(usage["tokens"] / 1000)))
        answers = self.memory.pref("answers")
        if answers == "brief":
            parts.append("%s wants brief answers: \"say\" is one short sentence" % user)
        elif answers == "detailed":
            parts.append("%s wants detailed answers: \"say\" can be 3-4 sentences, the rest in \"details\"" % user)
        if self.speaker.muted:
            parts.append("%s reads your answers in the chat instead of hearing them" % user)
        return " | ".join(parts)

    def _mute(self, arg):
        """/mute [voice|mic|sound] [on|off]: one thing at a time, one direction ("on" means muted). With no
        argument it toggles my own voice. The tray icon uses this, so clicking a box never asks a question
        you would have to answer out loud (and a muted mic couldn't hear the answer)."""
        words = arg.lower().split()
        what = next((MUTE_WHAT[w] for w in words if w in MUTE_WHAT), "voice")
        on = {"on": True, "off": False, "yes": True, "no": False}.get(
            next((w for w in words if w in ("on", "off", "yes", "no")), ""))
        if what == "voice":
            self.skills.voice_prefs.quiet(not self.speaker.muted if on is None else on)
        elif what == "mic":
            self.skills.audio.mic_mute(not self.mutes["mic"] if on is None else on)
        else:
            self.skills.audio.sound_mute(not self.mutes["speaker"] if on is None else on)

    def show_mutes(self, _asked=True, **changed):
        """Remember what's muted (voice / mic / speaker) and put it on the tray icon. _asked=False when this is
        only what the system reports, not something you asked me for: health.py may still warn about those."""
        for key, value in changed.items():
            self.mutes[key] = bool(value)
            if not value:
                self.muted_on_purpose.discard(key)
            elif _asked:
                self.muted_on_purpose.add(key)
        if self.ui:
            self.ui.set_mutes(**self.mutes)

    def stop_claude(self):
        """"Stop": the question with Claude, and any waiting behind it, are dropped."""
        self._claude_gen += 1
        return self.claude.cancel()

    def _message(self, msg):
        """A message from tools/jarvis, on the pipe's thread. A line to say (Claude Code finished a reply) is said
        now, after whatever is being said: on the main loop it waited behind the request being handled and came
        late. A card or a phrase to do goes to the main loop."""
        if msg.get("say") and not msg.get("show") and not msg.get("do"):
            self.control(msg)  # (safe here: a locked note, then queued speech)
        else:
            self.inbox.put(("ctl", msg))

    def control(self, msg):
        """A message from tools/jarvis (the Claude terminal, a fix task, VS Code): show a card or do a phrase."""
        if isinstance(msg.get("show"), (dict, list)):
            self.show(msg["show"])
        elif msg.get("say"):  # e.g. a Claude task terminal finishing, with why for "why did you say that"
            self.skills.proactive.note("claude", str(msg["say"]), str(msg.get("why") or "Claude Code sent it."))
            self.speaker.say(str(msg["say"]))
        elif msg.get("do"):
            phrase = str(msg["do"])
            self.chat("sys", "Claude asked: %s" % phrase)
            reply = str(msg.get("reply") or "")
            if reply:  # `jarvis do --wait`: done and checked like a task step, the result written back
                result = self.skills.tasks.run_one(phrase)
                if os.path.dirname(os.path.abspath(reply)) == os.path.join(RUN_DIR, "replies"):
                    try:
                        with open(reply, "w") as f:
                            json.dump(result, f)
                    except OSError:
                        pass
                return
            if not self.skills.tasks.gate(phrase):  # nothing about JARVIS itself; risky ones asked about
                return
            self.from_claude = True  # never bounce it back to Claude
            try:
                self.handle(phrase)
            finally:
                self.from_claude = False

    def show(self, card):
        """Put a card on screen: {"title", "text" (markdown), "image", "choices", "id", "refresh"} (see ui/card.py),
        or a list of them, side by side. Each opens beside any already up."""
        if isinstance(card, list):
            for one in card[:10]:
                if isinstance(one, dict):
                    self.show(one)
            return
        if not (card.get("text") or card.get("image") or card.get("choices") or card.get("rail") or card.get("columns")):
            return
        # A card about the file touched in this same request isn't a new "it"; one that pops up on its own is
        if not self._depth or files.last["at"] < self.asked_at:
            self.shown = (card, time.time())
        remote.shown(card)  # for the phone page and the Chat space
        if self.ui:
            if card.get("refresh"):
                self.cards.live(card)  # shows it, then keeps it up to date
            else:
                self.ui.show_card(card)
        else:
            print("  [card] %s\n  %s" % (card.get("title") or "", str(card.get("text") or "").replace("\n", "\n  ")))

    def _read_out(self, request, command, out):
        """Long output: Claude picks out what you asked for and says it, instead of "it's on your screen"."""
        self.chat("sys", out[-1500:])
        self.state("claude")
        user = self.settings.get("user_name") or "the user"
        try:
            answer = self.claude.ask(
                "Your command ran: %s\nIts output:\n%s\n\nIn \"say\", tell %s what they asked for (\"%s\") from "
                "this output, with the actual numbers or names. If a small table or list would help them see it, "
                "put it in \"show\". Leave every other field empty or null."
                % (command, out[-3000:], user, request), about=self._about())
        except ClaudeError:
            self.speaker.say(["That's a long one, so I've put it on screen.", "Here you go, it's on your screen."])
            return
        finally:
            self.recent.clear()
            self.state("thinking")
        if answer["say"]:
            self.claude_says(answer["say"])
        else:
            self.speaker.say("It's on your screen.")
        self.show(answer["show"] if isinstance(answer["show"], (dict, list)) and answer["show"] else
                  {"title": command, "text": "```\n%s\n```" % out[-3000:]})
        if answer["details"]:
            self.chat("claude", str(answer["details"]))

    def _suggest(self, suggest):
        """Pass on Claude's own recommendation: a tip, or a yes/no offer that runs a command or fixes JARVIS."""
        if not isinstance(suggest, dict) or not str(suggest.get("say") or "").strip():
            return
        gap = (self.settings.get("claude") or {}).get("suggest_every_minutes", 10) * 60
        if time.time() - self.last_suggest < gap or self.skills.proactive.holding():
            return
        self.last_suggest = time.time()
        say, command = str(suggest["say"]).strip(), str(suggest.get("command") or "").strip()
        self.skills.proactive.note("suggestion", say, "Claude suggested it while answering “%s”. I pass on "
                                                      "at most one suggestion every %d minutes." % (self._text, gap // 60))
        fix = suggest.get("fix") if isinstance(suggest.get("fix"), dict) else None
        self.chat("sys", "suggestion: %s%s" % (say, "  (command: %s)" % command if command else
                                                "  (fix: %s)" % fix.get("task") if fix else ""))
        if fix:
            if self.ask(say):
                self._fix_jarvis(fix)
            else:
                self.speaker.say(["Okay, I'll leave it as it is.", "Sure, no fix for now."])
        elif not command:
            self.claude_says(say)
        elif self.ask(say):
            self.executor.run(command, reply=persona.lines("done"), output=True)
        else:
            self.speaker.say(persona.lines("never_mind", persona.address(self.settings)))

    def _save(self, save, ran=""):
        """Offer to add Claude's suggested shortcut to commands.yaml; it's only saved if you say yes."""
        try:
            name = re.sub(r"\W+", "_", str(save["name"]).lower()).strip("_")
            phrases = [str(p).lower().strip() for p in save["phrases"] if str(p).strip()]
            run = str(save["run"]).strip()
        except (KeyError, TypeError):
            return
        slots_in_run = set(re.findall(r"\{(\w+)\}", run))
        if not (name and phrases and run) or any(not slots_in_run <= set(re.findall(r"\{(\w+)\}", p))
                                                 for p in phrases):
            return
        if self.registry.has_name(name) or any(self.registry.match_exact(p) for p in phrases if "{" not in p):
            return
        if self.safety.classify(re.sub(r"\{(\w+)\}", r"\1", run))[0] == MANUAL:
            return  # JARVIS could never run it itself, so it isn't worth a shortcut.
        print("  save as: %s  (say: %s)  run: %s" % (name, " | ".join(phrases), run))
        # Asked with the values from the command that just ran: "check port 8178", not "check port something".
        parts = re.split(r"\{(\w+)\}", run)
        m = re.match("^%s$" % "".join(re.escape(x) if i % 2 == 0 else "(?P<%s>.+?)" % x
                                      for i, x in enumerate(parts)), ran.strip()) if ran and len(parts) > 1 else None
        values = m.groupdict() if m else {}
        phrase = re.sub(r"\{(\w+)\}", lambda v: values.get(v.group(1)) or "something", phrases[0])
        self.chat("sys", "suggested command %s: %s\nrun: %s" % (name, " | ".join(phrases), run))
        self.yes_no = True
        answer = self._answer('Want me to remember "%s" for next time?' % phrase)
        if answer is None:  # no answer in time (still typing, say): a "yes" in the next minute still saves it
            self.late_yes = (time.time() + 60, lambda: self._keep(save, name, phrases, run, phrase))
            self.speaker.say(["I didn't get an answer, so it's not saved yet. Say yes if you want it.",
                              "No answer, so I haven't saved it. Just say yes if you'd like it."])
            return
        if not YES.match(answer):
            self.speaker.say(["Okay, I won't save it.", "No problem, not saved.",
                              "Fair enough, it's not saved.",
                              "Letting that one go.", "Alright, I'll leave it unsaved."])
            return
        self._keep(save, name, phrases, run, phrase)

    def _keep(self, save, name, phrases, run, phrase):
        """Save the shortcut _save offered, once you've said yes."""
        self.registry.add(name, phrases, run, str(save.get("reply") or "Done"), bool(save.get("output")))
        if self.intents:  # other wordings of it work at once, not only after a restart
            for p in phrases:
                if "{" not in p:
                    self.intents.learn(p, phrases[0] if "{" not in phrases[0] else p)
        self.chat("sys", "saved command %s: %s" % (name, " | ".join(phrases)))
        self.speaker.say(['I\'ve saved that. Next time just say "%s".' % phrase,
                          'Saved. Just say "%s" next time.' % phrase,
                          'Learned. From now on, just say "%s".' % phrase])

    def _run_match(self, match):
        cmd = match.command
        uses = self.memory.used(match.name, habit=bool(cmd.get("window")) and not match.slots)
        reply = match.reply()
        if uses > 5 and not cmd.get("output") and random.random() < 0.6:
            reply = persona.lines("done")  # You know this one by now; no need to spell it out.
        if cmd.get("window"):
            self.last_app = cmd.get("process", os.path.basename(cmd["run"].split()[0])) or None
        self.executor.run(match.shell(), reply=reply, output=cmd.get("output", False),
                          question=match.fill(cmd.get("ask")),
                          declared=cmd.get("risk"), window=cmd.get("window", False),
                          on_output=lambda out: match.reply(out))
        if self.executor.ok:
            self.last_undo = undo.opposite(match.name)
            values = [v for v in match.slots.values() if v]
            self.context.done(self._text, values[0] if len(values) == 1 else None)
            if self.ui and re.match(r"(?:set_)?volume|brightness", match.name):
                self.cards.level(match.name, match.shell())  # the new level as a ring, for a few seconds
        return True

    def vocabulary(self):
        """Words to help speech recognition with commands: JARVIS's own, your projects, unusual app names."""
        try:
            with open("/usr/share/dict/words") as f:
                common = {w.strip().lower() for w in f}
        except OSError:
            common = set()
        # Short app names with a word Whisper wouldn't know. Not web apps (WhatsApp, Spotify): they're said
        # like sites, and "WhatsApp" in the hint turned "what's on my to-do list" into "Huatson my to-do list".
        apps = [a["name"] for a in self.apps.apps
                if a["process"] and len(a["name"].split()) <= 2 and not re.search(r"\d|[^\w\s-]", a["name"])
                and any(w not in common for w in re.findall(r"[a-z]+", a["name"].lower()))]
        return (["To-do list", "Reminder", "Timer", "Workspace", "Jetson Nano", "biztel", "Claude"]
                + [p.spoken for p in self.projects.items] + apps)

    def _unsure(self, text):
        """Nearly understood: ask instead of guessing, or of waiting ~4 s for Claude.
        Two meanings tied: "Pause the music, or mute?". A likely one: "Did you mean pause the music?".
        A yes also teaches the wording (unless learn: off)."""
        if not self.intents or self._rewording or self.from_claude:
            return False
        (best, score), (other, second) = (self.intents.candidates(text) + [(None, 0.0)] * 2)[:2]
        if not best or best.startswith("/") or OPEN_QUESTION.search(text) or len(text.split()) < 2 \
                or self.intents.left(text):  # (taught as near one of its phrases but meaning none of them)
            return False
        threshold = (self.settings.get("intents") or {}).get("threshold", 0.72)
        unsure = threshold - (self.settings.get("intents") or {}).get("unsure", UNSURE)
        if second >= unsure and score - second < 0.06 and not other.startswith("/"):  # two close meanings
            # Just asked for one of them ("close discord", then "gross discord"): that one, not "X, or Y?".
            said = [r[6:].lower().strip(" .!?") for r in reversed(self.recent) if r.startswith("User: ")][1:]
            phrase = next((w for w in said if w in (best.lower(), other.lower())), None)
            phrase = phrase and (best if phrase == best.lower() else other)
            if not phrase:
                phrase = self.choose("%s, or %s?" % (best[0].upper() + best[1:], other), [best, other])
            if phrase:
                self.context.chose([best, other], phrase)  # for "the other one"
        elif unsure <= score < threshold:  # one likely meaning (no close second: that was the case above)
            question = "Did you mean %s?" % best
            answer = self._yes_or_no(question)
            if self.interrupted:  # you went on to something else: that's next, and this one is dropped
                return True
            phrase = best if is_yes(answer, question) else None
            if answer and NO.match(answer) and teaching.fit_to_send(text) and not self._private:
                self.intents.block(text, best)  # you said no: never asked about, nor taken as, that one again
                learned.wrong(text, best, why="you said no to “%s”" % question)
        else:
            return False
        if not phrase and getattr(self, "dropped", False):
            self.speaker.say(persona.lines("never_mind", persona.address(self.settings)))
            return True  # "never mind": dropped, not passed on to Claude
        if not phrase:
            return False  # neither: Claude, as before
        if self.settings.get("learn", "ask") != "off" and learned.worth_learning(text, phrase, learned.load()):
            learned.remember(text, phrase, why="you said yes")  # you just confirmed it: no need to ask again
            self.intents.learn(text, phrase)
        self.heard(text, "you meant \"%s\"" % phrase)
        self.handled(text, "confirmed", phrase)
        return self._reword(phrase)

    def _wrong(self, meant):
        """"That's not what I said" right after a match by meaning: what you said never means that phrase again, and
        the learned wording that took it there is taken back. "No, I meant X" then does X, and learns it."""
        _, said, phrase = self._guess
        self._guess = None
        teaching.unlearn(self, said, phrase, "you said it was wrong")
        self.heard(said, "doesn't mean \"%s\"" % phrase)
        user = persona.address(self.settings)
        back = " Say undo that to reverse it." if self.last_undo else ""
        if not meant:
            self.speaker.say(["Sorry %s, my mistake. I won't take \u201c%s\u201d that way again.%s" % (user, said, back),
                              "My mistake. I won't do that for \u201c%s\u201d again.%s" % (said, back)])
            return True
        self.speaker.say(["Sorry, my mistake.", "My mistake."])
        self._correcting = said
        try:
            return self.handle(meant)
        finally:
            self._correcting = None

    def _learn(self, said, phrase):
        """Claude turned `said` into a JARVIS phrase that worked: learn the wording, so next time needs no Claude.
        settings learn: ask (default; you said to ask before saving), quiet, or off."""
        mode = self.settings.get("learn", "ask")
        if mode == "off" or not self.intents or not learned.worth_learning(said, phrase, learned.load()) \
                or learned.points(said, phrase):  # Claude read "this" off the screen: right only that once
            return
        if mode == "ask" and not self.ask(["Should I remember that \u201c%s\u201d means %s?" % (said, phrase),
                   "Want me to learn that \u201c%s\u201d means %s?" % (said, phrase),
                   "Shall I make a note: \u201c%s\u201d means %s?" % (said, phrase),
                                            "Shall I remember that \u201c%s\u201d means %s?" % (said, phrase)]):
            learned.decline(said)  # never asked about again
            return
        learned.remember(said, phrase, why="Claude did it for you")
        self.intents.learn(said, phrase)
        self.heard(said, "learned: means \"%s\"" % phrase)
        if mode == "ask":
            self.speaker.say(["Got it, I'll remember that.", "Okay, noted for next time.",
                              "Learned. You won't have to tell me twice.",
                              "Got it. One more thing I know about you.",
                               "Noted. I'll know next time.",
                               "Learned. I won't forget."])

    def _split(self, text):
        """["open youtube", "turn the volume down"] for "open youtube and turn the volume down", or None.
        Only when every part is understood without Claude: "add bread and milk to my list" is one request."""
        if self._splitting or self._rewording or self.from_claude:
            return None
        text = COUNTING.sub("", text)
        parts = [LEAD.sub("", p.strip(" ,.")) for p in SPLIT.split(text) if p.strip(" ,.")]
        if 2 <= len(parts) <= 4 and all(self.understands(p) for p in parts):
            return parts
        # "Open Chrome. Then what's a good name for a cat?": the parts JARVIS knows are done at once, only the rest
        # goes to Claude. Only between sentences: "find X, then mail it" is one plan for Claude, and a bare "and"
        # may be a list ("bread and milk").
        parts = [LEAD.sub("", p.strip(" ,.")) for p in STRONG.split(text) if p.strip(" ,.")]
        known = [self.understands(p, loose=False) for p in parts]  # (a close-enough meaning isn't sure enough here)
        # "Change the timing of the to-do. Change it to a reminder": a later part pointing back is the same request
        back = any(re.search(r"\b(?:it|this|that|these|those|them)\b", p, re.I) for p in parts[1:])
        if 2 <= len(parts) <= 4 and not back and any(known) and \
                all(k or worth_asking(p, self.names) for p, k in zip(parts, known)):
            return parts
        return None

    def understands(self, text, loose=True):
        """Would JARVIS handle `text` itself (no Claude)? Checks the same steps as handle(), running nothing.
        loose=False: not by a match of meaning ("work out a sum" is close to something, but isn't it)."""
        t = text.strip().rstrip("?.!")
        low = t.lower()
        if low in CHAT_PHRASES or low in OPEN_CLAUDE or low in OPEN_CLAUDE_VSCODE or undo.UNDO.match(t):
            return True
        if self.intents and (self.intents.early(t) or self.intents.fill(t)):
            return True
        # (the card-button rule matches any text: it only counts when a card on screen has that button)
        cards = self.skills.cards
        if any(pattern.match(t) for skill in self.skills.all for pattern, fn in skill.rules if fn != cards.button) \
                or cards._button_for(t):
            return True
        match = self.registry.match_exact(t)
        if match and not self._not_running(match):
            return True
        if self.app_for(apps.OPEN, t)[0] or self.app_for(apps.CLOSE, t)[0]:
            return True
        if self.browser.parse(t):
            return True
        return bool(loose and self.intents and self.intents.match(t)[0])

    def _reword(self, phrase):
        self.understood(phrase)
        self._rewording = True  # one rewrite only: the new phrase isn't rewritten again
        try:
            return self.handle(phrase)
        finally:
            self._rewording = False

    @staticmethod
    def _not_running(match):
        """"kill the tunes" isn't "close {app}" unless a program by that name is running (else pkill "tunes")."""
        app = match.slots.get("app") if match.name == "close_app" else None
        return bool(app) and subprocess.call(["pgrep", "-x", app[:15]], stdout=subprocess.DEVNULL) != 0

    def app_for(self, pattern, text):
        """(installed app, the name as said) for "open X" / "close X", or (None, None)."""
        text = self.browser.named(text)  # "open my work browser": Firefox
        m = pattern.match(text)
        site = self.browser.site(m.group(1)) if m else None
        installed = site and (self.registry.sites[site].get("app") or m.group(1).lower() in self.apps.by_name)
        if not m or (site and (not installed or m.group(1).lower() != site)):
            return None, None  # "open gmail" is the website (not Thunderbird), and so is "open discord web";
            # "open spotify" is the installed Spotify app (a web app here) when there is one
        if self.browser._pop_browser(text)[0] != text and self.browser.parse(text):
            return None, None  # "open discord in chrome": the website, though Discord's installed
        if re.search(r"\b(?:repo|repository|github|website|web ?site)$", m.group(1), re.IGNORECASE) and \
                self.browser.parse(text):
            return None, None  # "open study buddy repo": on GitHub, not the Study Buddy app
        return self.apps.find(m.group(1)), m.group(1)

    def _open_app(self, text):
        app, said = self.app_for(apps.OPEN, text)
        if not app:
            return False
        self.understood("open %s" % app["name"])
        desktop.go_to_jarvis_workspace()
        before = verify.windows_now()
        if not self.apps.launch(app):
            verify.record("open %s" % app["name"], False, "it didn't start")
            self.speaker.say("Hmm, %s didn't start." % app["name"])
            return True
        verify.launched("open %s" % app["name"], None, before, True, self.executor.notify)
        self.last_app = app["process"] or None
        self.context.done(text, said)
        self.speaker.say(["Opening %s." % app["name"], "Sure, here's %s." % app["name"]])
        return True

    def _go_to_open_app(self, text):
        """"open chrome" with Chrome already open: its window, not a second one ("open another chrome" for that)."""
        app, said = self.app_for(apps.OPEN, text)
        if not app:
            return False
        names = {n for n in (app["window"], app["process"], os.path.basename(app["path"])[:-8].lower()) if n}
        # a site's app window (Spotify: "open.spotify.com google-chrome") is that app's, not Chrome's
        others = {a["window"].lower() for a in self.apps.apps if a["window"] and a is not app}
        win = next((w for w in reversed(desktop.windows())
                    if names & set(w.wm_class.split()) and w.wm_class.split()[0] not in others
                    and "jarvis" not in w.wm_class), None)
        if not win:
            return False
        self.understood("open %s" % app["name"])
        desktop.focus(win)
        self.last_app = app["process"] or None
        self.context.done(text, said)
        self.speaker.say(["%s is already open, here it is." % app["name"], "Here's %s, it's already open." % app["name"]])
        return True

    def _close_app(self, text):
        app, said = self.app_for(apps.CLOSE, text)
        if not app:
            return False
        self.understood("close %s" % app["name"])
        if not app["process"]:
            self.speaker.say("%s runs inside the browser, so I'd close the whole browser. Switch to it and say "
                             "close this window instead." % app["name"])
            return True
        # Firefox's (and Thunderbird's) launcher execs "<name>-bin", so `pkill -x firefox` alone matches nothing.
        self.executor.run("pkill -x %s" % shlex.quote(app["process"] + "(-bin)?"),
                          reply=["Okay, closed %s." % app["name"], "Done, %s is closed." % app["name"]],
                          question="Close %s? Anything unsaved will be lost." % app["name"], declared="confirm")
        if self.executor.ok:
            self.context.done(text, said)
        return True

    def _undo(self):
        if callable(self.last_undo):  # a skill's own way back (files moved, renamed, put in the Trash)
            reverse, self.last_undo = self.last_undo, None
            self.context.forget()
            self.heard("undo", "reverses the last change")
            reverse()
            return True
        cmd = next((c for c in self.registry.commands if c["name"] == self.last_undo), None)
        if not cmd:
            self.speaker.say(persona.lines("cant_undo", persona.address(self.settings)))
            return True
        self.last_undo = None
        self.heard("undo", "runs %s" % cmd["name"])
        self._text = cmd["say"][0]  # "more" after undoing "volume up" is more of the way back
        return self._run_match(self.registry.match_exact(cmd["say"][0]))

    def _slash(self, raw):
        cmd, _, arg = raw.partition(" ")
        if cmd in ("/quit", "/exit"):
            return False
        if cmd in ("/agent", "/sys"):
            self.mode = cmd[1:]
            self.speaker.say("Agent mode. I'll ask Claude when I don't know something." if self.mode == "agent"
                             else "System mode. I'll stick to my command list.")
        elif cmd == "/list":
            for c in self.registry.commands:
                level, _ = self.safety.classify(c["run"].replace("{", "").replace("}", ""), c.get("risk"))
                print("  %-20s %-8s %s" % (c["name"], level, " | ".join(c.get("say") or [])))
            print("  sites: %s" % ", ".join(self.registry.sites))
            print("  tab groups: %s" % ", ".join(self.registry.tab_groups))
        elif cmd == "/reload":
            self.load()
            self.projects.refresh()
            self.speaker.say(["Okay, I've reloaded everything.", "All refreshed."])
        elif cmd == "/new":
            self.claude.new_session()
            self.speaker.say(["Sure, fresh start with Claude.", "Okay, starting a new conversation with Claude."])
        elif cmd == "/mute":
            self._mute(arg)
        elif cmd == "/hearing":
            on = {"on": True, "off": False}.get(arg.strip().lower())
            self.show_hearing = (not self.show_hearing) if on is None else on
            self.speaker.say("I'll show what I hear in the chat." if self.show_hearing
                             else "Okay, I'll stop showing what I hear.")
            if self.show_hearing and self.ui:
                self.ui.show_chat(True)
        elif cmd == "/understood":
            if self.ui:
                self.ui.set_understood({"on": True, "off": False}.get(arg.strip().lower()))
            self.speaker.say(["Okay.", "Done."])
        elif cmd in ("/chat", "/orb"):
            on = {"on": True, "off": False}.get(arg.strip().lower())
            if not self.ui:
                print("  The UI isn't running.")
            elif cmd == "/chat":
                self.ui.show_chat(on)
            else:
                self.ui.show_orb(on)
        elif cmd == "/card":
            if not self.ui:
                print("  The UI isn't running.")
            elif arg.strip().lower() == "off":
                self.ui.close_card()  # the newest; "close all the cards" (skills/cards.py) closes every one
            else:
                self.ui.show_card()  # the last card again
        elif cmd == "/desk":
            desktop.go_to_jarvis_workspace()
        elif cmd == "/status":
            self.skills.status.status()
        elif cmd == "/stop":
            self.speaker.stop()
        elif cmd == "/check":
            level, reason = self.safety.classify(arg)
            print("  %s: %s" % (level, reason))
        else:
            print(HELP)
        return True


def read_keyboard(inbox):
    while True:
        try:
            inbox.put(("text", input()))
        except EOFError:
            inbox.put(("eof", ""))
            return


def start_voice(jarvis, whisper):
    """Load Whisper (on the GPU) and enable push-to-talk; runs in the background at startup."""
    from voice.wake import WakeWord, WhisperWake  # (here: their speech models aren't loaded with voice: false)
    whisper.set_names(jarvis.names)
    whisper.set_vocabulary(jarvis.vocabulary())
    if not whisper.start():
        print("[voice] Whisper isn't available yet; push-to-talk is off. Typing still works.")
        jarvis.rest = "off"
        jarvis.state("off")
        return

    def put_voice(kind, text):
        if jarvis.ui and text:
            jarvis.ui.show_heard(text)  # in the typing box the moment it's heard, until JARVIS has dealt with it
        jarvis.inbox.put((kind, text))

    def on_audio(pcm):
        jarvis.state("thinking")
        try:
            text = whisper.transcribe(pcm, command=True)
            jarvis.heard(text, "push-to-talk") if text else jarvis.heard("", "push-to-talk: couldn't make out words")
            put_voice("voice", text)
        except Exception as e:
            print("[voice] transcription failed: %s" % e)
            jarvis.state(jarvis.rest)

    def on_listen(active):
        if active:
            jarvis.speaker.stop()
        jarvis.state("listening" if active else jarvis.rest)

    ptt_cfg = jarvis.settings.get("push_to_talk") or {}
    ptt = PushToTalk(ptt_cfg, on_audio, on_listen=on_listen,  # Right Ctrl + M: mute / unmute the mic, as the tray does
                     on_mute=lambda: jarvis.inbox.put(("text", "/mute mic %s" % ("off" if jarvis.deaf else "on"))))
    ptt.start()
    print("[voice] Push-to-talk ready: hold %s and speak (with M: mute / unmute the mic)." % ptt_cfg.get("key", "right_ctrl"))

    def on_transcribe(pcm):
        jarvis.state("thinking")
        try:
            text = whisper.transcribe(pcm, plain=True)
            jarvis.heard(text, "typed at the cursor" if text else "transcribe key: couldn't make out words")
            if text:
                jarvis.skills.dictation.at_cursor(text)
        except Exception as e:  # on its own thread: nothing else would report it
            print("[voice] transcribing failed: %r" % e)
        finally:
            jarvis.state(jarvis.rest)

    transcribe_cfg = jarvis.settings.get("transcribe") or {"key": "right_alt"}
    transcribe_key = PushToTalk(transcribe_cfg, on_transcribe, on_listen=on_listen)
    transcribe_key.start()
    print("[voice] Transcribe ready: hold %s, speak, and it's typed at the cursor." % transcribe_cfg["key"])

    wake_cfg = jarvis.settings.get("wake_word") or {}
    busy = lambda: jarvis.speaker.busy() or ptt.held or transcribe_key.held  # noqa: E731
    if wake_cfg.get("enabled", True) and wake_cfg.get("engine", "whisper") in ("whisper", "ears"):
        def on_text(text, follow_up):
            jarvis.state("thinking")
            put_voice("follow" if follow_up else "voice", text)
        wake = WhisperWake(jarvis.names, whisper, on_text, on_wake=on_listen, is_busy=busy, is_echo=jarvis.speaker.is_echo, on_heard=jarvis.heard,
                           follow_seconds=wake_cfg.get("follow_up_seconds", 8),
                           on_stop=lambda: (jarvis.speaker.stop(), jarvis.stop_claude(), jarvis.skills.todos.stop_alarm(),
                                            jarvis.state(jarvis.rest)),
                           on_cut=lambda: (jarvis.speaker.stop(), jarvis.skills.todos.stop_alarm(),
                                           jarvis.state(jarvis.rest)),
                           is_talking=jarvis.speaker.busy, barge_in=wake_cfg.get("barge_in", "any"),
                           is_deaf=lambda: jarvis.deaf or bool(calls.on_call()), is_dictating=lambda: jarvis.skills.dictation.dictating,
                           on_wait=lambda seconds: jarvis.ui and jarvis.ui.follow_timer(seconds),
                           is_asking=lambda: bool(jarvis.asking), said_lately=jarvis.speaker.said_lately,
                           is_echo_sound=jarvis.speaker.is_echo_sound,
                           hold_seconds=wake_cfg.get("hold_unfinished", 1.6))
        wake.start()
        jarvis.wake = wake
        jarvis.follow_up = wake.follow_up
        jarvis.keep_following = wake.keep_following
        print('[voice] Wake word ready: say any of: %s (optionally with "hey").' % ", ".join(jarvis.names))
    elif wake_cfg.get("enabled", True):
        phrases = [g + n for n in jarvis.names for g in ("", "hey ", "hello ", "ok ")]
        WakeWord(phrases, on_audio, on_wake=on_listen, is_busy=busy, is_deaf=lambda: jarvis.deaf or bool(calls.on_call()),
                 threshold=wake_cfg.get("threshold", 0.10), boost=wake_cfg.get("boost", 2.0)).start()
        print('[voice] Wake word ready (keyword model): say any of: %s.' % ", ".join(jarvis.names))
    jarvis.rest = "idle"
    jarvis.state("idle")


def run_loop(jarvis, has_ui):
    """Handle typed, spoken and UI requests one at a time."""
    jarvis.background = True  # Claude thinks on its own thread; what you say meanwhile is handled at once
    while True:
        sys.stdout.write("[%s] you> " % jarvis.mode)
        sys.stdout.flush()
        kind, line = jarvis.inbox.get()
        if kind == "quit" or (kind == "eof" and not has_ui):
            break
        if kind == "eof":
            continue  # No terminal attached; the UI keeps JARVIS running.
        if kind in ("say", "note", "ask"):  # note: only printed and shown in the chat
            print()
            jarvis.speaker.say(line, aloud=kind != "note")
            if kind == "ask" and not something_playing():
                jarvis.follow_up()  # a heads-up with a question ("read it?"): answer without the name
            continue
        if kind == "offer":
            print()
            jarvis.offer(line)
            continue
        if kind == "ctl":  # another Claude, via tools/jarvis
            print()
            jarvis.control(line)
            continue
        if kind == "claude":  # Claude's answer to a question asked earlier (Jarvis._ask_claude)
            print()
            jarvis._claude_busy -= 1
            jarvis.handling_since = time.time()
            try:
                jarvis._claude_done(line)
            except Exception as e:  # a broken answer must never take JARVIS down
                print("[claude] handling the answer failed: %r" % e)
            finally:
                jarvis.handling_since = None
                jarvis.state(jarvis.rest)
            if line.get("answer") and line["source"] in ("voice", "follow", "again"):
                if not something_playing():
                    jarvis.follow_up()  # your reply to it, without the name
                elif jarvis.ui:
                    jarvis.ui.hint("Music's on: say \u201cJarvis, Jarvis\u201d first" if getattr(jarvis.whisper, "twice", False)
                                   else "Music's on: say \u201cJarvis\u201d first")
            continue
        if kind == "task":  # the next step of a task (skills/tasks.py): one per turn, so a pause gets in between
            jarvis.state("thinking")
            jarvis.handling_since = time.time()
            try:
                jarvis.skills.tasks.step(line)
            except Exception as e:  # a broken step must never take JARVIS down
                print("[task] step failed: %r" % e)
            finally:
                jarvis.handling_since = None
                jarvis.state(jarvis.rest)
            continue
        if kind == "follow":
            print(line)
        if kind == "voice":
            print(line or "(didn't catch that: the recording was silent or unclear)")
            if not line:
                jarvis.speaker.say(persona.lines("didnt_catch", persona.address(jarvis.settings)))
                jarvis.state(jarvis.rest)
                if not something_playing():
                    jarvis.follow_up()
                continue
        if not line.startswith("/") and kind != "again":  # ("again" was shown when it answered a question)
            jarvis.chat("you", line)
        jarvis.state("thinking")
        jarvis.handling_since = time.time()  # for the watchdog
        try:
            jarvis.source = kind
            jarvis.requests += 1
            if not jarvis.handle(line, follow_up=kind == "follow"):
                break
        finally:
            jarvis.handling_since = None
            if jarvis.ui and kind in ("voice", "follow"):
                jarvis.ui.show_heard("")
            jarvis.state(jarvis.rest)
        if something_playing():  # a show's or a song's words would pass for the next request: the name is needed
            if kind in ("voice", "follow", "again"):
                print("[wake] something is playing: say my name for the next request")
                if jarvis.ui:  # (no follow-up window: what you say next without the name goes unheard)
                    jarvis.ui.hint("Music's on: say \u201cJarvis, Jarvis\u201d first" if getattr(jarvis.whisper, "twice", False)
                                   else "Music's on: say \u201cJarvis\u201d first")
        elif kind in ("voice", "again") or (kind == "follow" and not jarvis.ignored):
            jarvis.follow_up()  # "what's the weather?" next, without the name
        elif kind == "follow":
            jarvis.keep_following()  # it was noise: the rest of the window is still yours


def teach(jarvis):
    """Background: teaches itself other ways of saying things (core/teaching.py), without asking.

    Held in focus mode and while JARVIS is talking (not in quiet hours: it's silent); skipped in system mode (no Claude) and with
    learn: off. The time of the last pass is kept, so restarting JARVIS doesn't mean asking Claude again."""
    cfg = jarvis.settings.get("teaching") or {}
    if not cfg.get("enabled", True):
        return
    time.sleep(max(30, cfg.get("after", 300)))
    while True:
        wait = teaching.due_in(cfg)
        if wait or jarvis.settings.get("learn", "ask") == "off" or jarvis.mode == "sys" \
                or jarvis.speaker.busy() or jarvis.skills.focusing():
            time.sleep(min(wait or 600, 600))
            continue
        try:
            line = teaching.run(jarvis, cfg)
            if line:
                print("[teaching] %s" % line)
        except ClaudeError as e:
            print("[teaching] %s" % e)
        except Exception as e:  # a wording must never take JARVIS down
            print("[teaching] failed: %r" % e)


def watch(jarvis):
    """Background: the notification reader; reminders when they're due; crashed projects; the morning briefing;
    every 2 minutes, heads-ups and habit offers (skills/proactive.py keeps why each was said, and holds them in focus
    mode and quiet hours)."""
    tell = jarvis.skills.proactive
    tick = 0
    jarvis.skills.notifications.watch()
    while True:
        time.sleep(10)
        tick += 1
        try:
            jarvis.skills.notifications.watch()  # restarts the notification reader if it stopped
            for reminder in jarvis.memory.due_reminders():
                line = persona.reminder_line(reminder, persona.address(jarvis.settings))
                tell.note("reminder", line, "You asked me to remind you, for %s." % time.strftime(
                    "%H:%M", time.localtime(reminder["due"])))
                jarvis.inbox.put(("say", line))
            tell.watch()
            jarvis.skills.briefing.watch()
            for google in (jarvis.skills.calendar, jarvis.skills.gmail, jarvis.skills.google_chat, jarvis.skills.drive):
                google.watch()  # (each polls Google on a thread of its own, once a minute or two)
            if tick % 12 or tell.holding():  # focus mode, quiet hours: no heads-ups or habit offers
                continue
            for key, line, why in persona.heads_ups(jarvis.settings) + tell.resources():
                if time.time() - jarvis.warned.get(key, 0) > 2 * 3600 and tell.tell(key, line, why):
                    jarvis.warned[key] = time.time()
            if (jarvis.settings.get("habits") or {}).get("enabled", True) and not persona.quiet_hours(jarvis.settings):
                name = jarvis.memory.habit_due()
                if name and not tell.muted("habit:" + name):
                    days = jarvis.memory.habit_days(name)
                    tell.note("habit:" + name, "You usually %s around now." % tell._habit_say(name),
                              "You did it around this hour on %d of the last 14 days (%s), and not yet today. I offer "
                              "each one once a day; say stop offering that to stop." % (
                                  len(days), ", ".join(time.strftime("%a %d", time.strptime(d, "%Y-%m-%d"))
                                                       for d in days[-4:])))
                    jarvis.inbox.put(("offer", name))
        except Exception as e:
            print("[watch] %s" % e)


LOCAL_SETTINGS = os.path.expanduser("~/.config/jarvis/settings.yaml")


def load_local():
    """This machine's settings on top of config/settings.yaml (e.g. a laptop with voice: false), or {}."""
    try:
        with open(LOCAL_SETTINGS) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def single_instance():
    """Hold a lock for JARVIS's lifetime; False if another JARVIS already has it."""
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    single_instance.lock = open(os.path.join(RUN_DIR, "jarvis.lock"), "w")
    try:
        fcntl.flock(single_instance.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def main():
    if not single_instance():
        print("JARVIS is already running (look for the icon in the top bar).")
        return 3  # tools/run_jarvis.sh treats 3 as "don't restart"
    if sys.stdin.isatty() and os.environ.get("DISPLAY") and not os.environ.get("JARVIS_FOREGROUND"):
        # Started from a terminal: run detached so closing the terminal doesn't take JARVIS with it.
        single_instance.lock.close()
        launcher = os.path.join(os.path.dirname(os.path.realpath(__file__)), "tools", "run_jarvis.sh")
        subprocess.Popen([launcher], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("JARVIS is starting in the background (log: ~/.local/share/jarvis/jarvis.log).\n"
              "Closing this terminal won't stop it. JARVIS_FOREGROUND=1 keeps it in the terminal.")
        return 0
    # A frozen JARVIS can't be attached to without sudo: `kill -USR1 <pid>` writes every thread's stack to the log.
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    inbox = queue.Queue()
    jarvis = Jarvis(inbox)
    jarvis.speaker.listen_inbox()

    ui_cfg = jarvis.settings.get("ui") or {}
    if ui_cfg.get("enabled", True) and os.environ.get("DISPLAY"):
        from ui.window import UI
        jarvis.ui = UI(ui_cfg, on_text=lambda t: inbox.put(("text", t)),
                       # Quit ends the UI at once: queued, it would wait behind a request that's stuck
                       on_command=lambda c: jarvis.ui.quit() if c == "/quit" else inbox.put(("text", c)),
                       is_speaking=jarvis.speaker.busy)
        from gi.repository import GLib
        GLib.idle_add(jarvis.skills.clipboard_history.watch_clipboard)  # clipboard history ("paste the thing I copied before")
        from ui.extras import feed
        threading.Thread(target=feed, args=(jarvis,), name="bar-extras", daemon=True).start()

    ups = [u for u in persona.heads_ups(jarvis.settings) if not jarvis.skills.proactive.muted(u[0])][:2]
    for key, line, why in ups:
        jarvis.warned[key] = time.time()
        jarvis.skills.proactive.note(key, line, why)
    jarvis.speaker.say(persona.greeting(jarvis.settings, jarvis.memory, [line for _, line, _ in ups]))
    jarvis.memory.seen()
    if jarvis.ui and not os.path.exists(remote.AWAY_FILE):  # the dashboard comes up with JARVIS (quietly: the greeting is
        # the spoken part); not while you're away, where it would only cover the screen RustDesk and screenshots show
        threading.Thread(target=jarvis.skills.dashboard.show, kwargs={"speak": False}, name="dashboard",
                         daemon=True).start()
    threading.Thread(target=watch, args=(jarvis,), daemon=True).start()
    threading.Thread(target=teach, args=(jarvis,), daemon=True).start()
    remote.start(jarvis)  # the Tailscale web page and the Google Chat space (system/remote.py)
    if desktop.hypr.ON:  # no GNOME Shell: JARVIS runs GSConnect (the phone link) and its notifications itself
        from system import gsconnect_host
        gsconnect_host.start()
    print("Type /help for commands.")
    voice = jarvis.settings.get("voice", True)  # false: no mic, wake word or speech-to-text (typed and web only)
    if not voice:
        whisper, jarvis.rest = None, "idle"  # awake (the face's idle eyes), just not listening: "off" draws it asleep
        if jarvis.ui:
            jarvis.ui.voice = False
        jarvis.state("idle")
    elif (jarvis.settings.get("wake_word") or {}).get("engine") == "ears":
        from voice.ears import Ears  # (only loaded when it's the one in use)
        if (jarvis.settings.get("ears") or {}).get("words") != "whisper":
            subprocess.call(["pkill", "-x", "whisper-server"])  # one left by an earlier run would hold on to 1.5 GB
        whisper = jarvis.whisper = Ears(jarvis.settings.get("ears") or {}, jarvis.settings.get("stt") or {})
        whisper.is_deaf = lambda: jarvis.deaf or bool(calls.on_call())
    else:
        whisper = jarvis.whisper = Whisper(jarvis.settings.get("stt") or {})
    threading.Thread(target=watchdog.run, args=(jarvis, jarvis.settings.get("watchdog") or {}), daemon=True).start()
    if voice:
        threading.Thread(target=start_voice, args=(jarvis, whisper), daemon=True).start()
    if jarvis.ui or sys.stdin.isatty():  # no window and no terminal (in the background): stdin's EOF would quit
        threading.Thread(target=read_keyboard, args=(inbox,), daemon=True).start()

    def loop():
        try:
            run_loop(jarvis, jarvis.ui is not None)
        finally:
            if jarvis.ui:
                jarvis.ui.quit()

    try:
        if jarvis.ui:
            from gi.repository import GLib
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: jarvis.ui.quit() or True)
            threading.Thread(target=loop, daemon=True).start()
            jarvis.ui.run()
        else:
            loop()
    except KeyboardInterrupt:
        print()
    # Speech or Parakeet can hang while closing (a transcription holding its lock, a GPU process slow to exit):
    # never let that keep JARVIS from quitting or restarting.
    threading.Timer(20, os._exit, [jarvis.exit_code]).start()
    jarvis.memory.seen()
    jarvis.speaker.say("Restarting, back in a moment." if jarvis.exit_code == RESTART_CODE
                       else ["Goodbye!", "See you later.", "Bye for now."])
    jarvis.speaker.close()
    if whisper:
        whisper.stop()
    sys.stdout.flush()
    os._exit(jarvis.exit_code)  # Background threads are blocked reading the mic/keyboard; don't wait for them.


if __name__ == "__main__":
    sys.exit(main())
