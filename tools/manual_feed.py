"""Runs the JARVIS manual terminal's shell (tools/manual_terminal.rc) in a pty of its own and relays the window's
keys and output. Each "reason<TAB>base64 command" line from the fifo is typed at the shell's prompt (written to the
pty, as keys are), never run. Typing waits while a program has the terminal, so it can't land in one. It also reads
the output and appends each command you ran, its exit code and output to RESULTS, from the marks the rc's ble.sh
hooks print, so JARVIS and Claude know what came of it. (It used to type with TIOCSTI, which kernels with
dev.tty.legacy_tiocsti=0 refuse: the command never appeared.)

    python3 manual_feed.py FIFO PIDFILE RESULTS SHELL [ARGS...]
"""
import base64
import fcntl
import json
import os
import pty
import re
import select
import signal
import sys
import termios
import time
import tty

MARK = re.compile(rb"\x1b\]7777;(?:start;([A-Za-z0-9+/=]*);([A-Za-z0-9+/=]*)|end;(\d+))\x07")
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>78DEHMc]")
OUTPUT_KEEP = 3000  # characters of a command's output kept (its end, where errors are)
LOG_MAX = 1 << 20  # output kept of a command still running


def keys(command, reason):
    """The bytes to type: end of line + clear it (Ctrl+E, Ctrl+U), then the command with the reason as a comment,
    as a bracketed paste: ble.sh inserts it as text, so a newline is a real line break (not Enter, not a literal ^J)
    and a tab never completion. ESC is dropped so the command can't end the paste early and press keys itself."""
    text = "# ⚠ %s\n%s" % (reason, command) if "\n" in command else "%s  # ⚠ %s" % (command, reason)
    return ("\x05\x15\x1b[200~" + text.replace("\x1b", "") + "\x1b[201~").encode()


def at_prompt(shell):
    """True while the shell itself has the terminal (no program running in it)."""
    with open("/proc/%d/stat" % shell) as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return fields[5] == fields[2]  # foreground process group (tpgid) == the shell's own


def clean(raw):
    """Terminal output as plain text: no colours or cursor moves, a progress bar's last state, its end only."""
    text = ESCAPES.sub("", raw.decode("utf-8", "replace")).replace("\r\n", "\n")
    text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n")).strip()
    return text[-OUTPUT_KEEP:]


def results(buf):
    """(finished commands, the rest to keep) from the log: {"command", "cwd", "exit", "output"} for each start..end."""
    done, start = [], None
    for m in MARK.finditer(buf):
        if m.group(1) is not None:
            start = m
        elif start:
            done.append({"command": base64.b64decode(start.group(1)).decode("utf-8", "replace"),
                         "cwd": base64.b64decode(start.group(2)).decode("utf-8", "replace"),
                         "exit": int(m.group(3)), "output": clean(buf[start.end():m.start()])})
            start = None
    if not start:
        return done, b""
    rest = buf[start.start():]
    if len(rest) > LOG_MAX:  # a command printing without end: its mark and the latest output
        rest = buf[start.start():start.end()] + rest[-OUTPUT_KEEP * 4:]
    return done, rest


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def main(fifo, pidfile, results_file, *shell):
    pid, master = pty.fork()
    if pid == 0:
        os.execvp(shell[0], shell)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # the window closing: end the shell, remove the pidfile

    def resize(*_):
        try:
            fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
        except OSError:
            pass

    resize()
    signal.signal(signal.SIGWINCH, resize)
    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))
    saved = termios.tcgetattr(0)
    tty.setraw(0)
    fd = os.open(fifo, os.O_RDWR)  # read+write: never blocks, never sees EOF
    buf, pending, logged = b"", [], b""
    try:
        while True:
            ready = select.select([0, master, fd], [], [], 0.5)[0]
            if 0 in ready:
                data = os.read(0, 65536)
                if not data:
                    break
                # shortcut: blocking writes, as pty.spawn did; a huge paste into a program that isn't reading
                # holds the output until it reads. Upgrade to buffered non-blocking writes if that ever bites.
                write_all(master, data)
            if master in ready:
                data = os.read(master, 65536)  # OSError (EIO) once the shell has exited
                if not data:
                    break
                write_all(1, data)
                done, logged = results(logged + data)
                if done:
                    with open(results_file, "a") as f:
                        for r in done:
                            f.write(json.dumps(dict(r, at=time.time())) + "\n")
            if fd in ready:
                buf += os.read(fd, 65536)
                *lines, buf = buf.split(b"\n")
                pending += [line for line in lines if b"\t" in line]
            # at the prompt and readline reading (line mode off): typed while bashrc loads, keys echo as junk
            while pending and at_prompt(pid) and not termios.tcgetattr(master)[3] & termios.ICANON:
                reason, b64 = pending.pop(0).decode("utf-8", "replace").split("\t", 1)
                write_all(master, keys(base64.b64decode(b64).decode("utf-8", "replace"), reason))
    except (OSError, ValueError):
        pass
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, saved)
        os.close(master)  # the window went first: this hangs up the shell
        try:
            os.remove(pidfile)
        except OSError:
            pass
    os.waitpid(pid, 0)


if __name__ == "__main__":
    main(*sys.argv[1:])
