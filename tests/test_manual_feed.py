"""The manual terminal types commands at the prompt; it must never press Enter or Tab for the user."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from manual_feed import at_prompt, keys  # noqa: E402


def test_one_line_command_gets_reason_as_comment():
    assert keys("ls -la", "risky") == "\x05\x15\x1b[200~ls -la  # ⚠ risky\x1b[201~".encode()


def test_newlines_and_tabs_are_pasted_not_pressed():
    k = keys("cat <<EOF\nhi\tx\nEOF", "writes")
    assert k == "\x05\x15\x1b[200~# ⚠ writes\ncat <<EOF\nhi\tx\nEOF\x1b[201~".encode()


def test_command_cannot_end_the_paste_itself():
    assert keys("echo \x1b[201~\rrm -rf x", "r").count(b"\x1b") == 2  # only the paste's own start and end


def test_at_prompt_reads_proc():
    assert at_prompt(os.getpid()) in (True, False)


def _mark(s):
    return b"\x1b]7777;" + s.encode() + b"\x07"


def test_results_parse_command_exit_and_clean_output():
    import base64
    b64 = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    log = (b"\x1b[1mprompt junk" + _mark("start;%s;%s" % (b64("ls /x"), b64("/home"))) + b"\r\n\x1b[31mls: no\x1b[0m\r\n"
           + _mark("end;2") + b"more prompt" + _mark("start;%s;%s" % (b64("sleep 9"), b64("/"))) + b"partial")
    from manual_feed import results
    done, rest = results(log)
    assert done == [{"command": "ls /x", "cwd": "/home", "exit": 2, "output": "ls: no"}]
    assert rest.startswith(b"\x1b]7777;start;") and rest.endswith(b"partial")  # still running: kept for later
    assert results(b"no marks")[1] == b""


def _ran(monkeypatch, tmp_path, rows):
    import json
    from system import terminal
    path = tmp_path / "results.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "{broken\n")
    monkeypatch.setattr(terminal, "RESULTS", str(path))
    return path


def test_did_that_work_reads_the_manual_terminal(monkeypatch, tmp_path):
    from core import verify
    _ran(monkeypatch, tmp_path, [{"command": "rm -r old", "cwd": "/", "exit": 0, "output": "", "at": 50},
                                 {"command": "sudo rm -r old", "cwd": "/", "exit": 1, "output": "x\nPermission denied",
                                  "at": 150}])
    assert verify._terminal_state("sudo rm -r old", 100) == (
        False, "you ran it and it failed with exit code 1: Permission denied")
    assert verify._terminal_state("sudo rm -rf old", 100)[0] is False  # edited before running: same program
    assert verify._terminal_state("rm -r old", 100)[0] is None  # ran before it was handed over: not this one


def test_claude_hears_what_was_run(monkeypatch, tmp_path):
    from claude import hook
    monkeypatch.setattr(hook, "WAITING", str(tmp_path / "wait_%s"))
    monkeypatch.setattr(hook, "results_since", lambda since: rows)
    rows = []
    assert hook.terminal_news("s1") == ""  # nothing left there by this session
    hook.left_in_terminal("s1")
    assert "hasn't been run" in hook.terminal_news("s1")
    rows = [{"command": "make install", "cwd": "/src", "exit": 2, "output": "error: no rule", "at": 1}]
    news = hook.terminal_news("s1")
    assert "$ make install\n(in /src, exit code 2)\nerror: no rule" in news
    assert hook.terminal_news("s1") == ""  # told once


def test_a_command_is_typed_at_a_real_prompt_and_waits_for_enter(tmp_path):
    """The feeder runs the shell in its own pty and types there (kernels with legacy_tiocsti=0 refuse TIOCSTI, and
    the command never appeared): it shows at the prompt, and only Enter runs it."""
    import base64
    import pty
    import select
    import time
    fifo, pidfile, ran = str(tmp_path / "fifo"), str(tmp_path / "pid"), tmp_path / "ran"
    os.mkfifo(fifo)
    argv = [sys.executable, os.path.join(os.path.dirname(__file__), "..", "tools", "manual_feed.py"), fifo, pidfile,
            str(tmp_path / "results"), "bash", "--norc", "--noprofile", "-i"]
    env = dict(os.environ, PS1="$ ")
    pid, master = pty.fork()
    if pid == 0:
        try:  # os.execve: conftest stubs execv/execvp so tests never run real programs; this one is a bare bash
            os.execve(sys.executable, argv, env)
        finally:
            os._exit(127)
    out = [b""]

    def until(cond, seconds=10):
        end = time.time() + seconds
        while not cond() and time.time() < end:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    out[0] += os.read(master, 65536)
                except OSError:
                    break
        return cond()

    assert until(lambda: os.path.exists(pidfile))
    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, b"risky\t" + base64.b64encode(b"touch " + str(ran).encode()) + b"\n")
    os.close(fd)
    assert until(lambda: b"# \xe2\x9a\xa0 risky" in out[0])  # typed at the prompt
    assert not until(ran.exists, 1)  # ...not run
    os.write(master, b"\r")
    assert until(ran.exists)  # Enter runs it
    os.write(master, b"exit\r")
    assert until(lambda: not os.path.exists(pidfile))
    os.waitpid(pid, 0)
