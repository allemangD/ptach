"""Integration tests against the real dtach binary."""

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import ptach

pytestmark = pytest.mark.skipif(not shutil.which("dtach"), reason="dtach not installed")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PTACH_DIR", str(tmp_path))
    yield dict(os.environ)
    for name, *_ in ptach.sessions():  # don't leak sessions
        if name:
            run("kill", name, check=False)


def run(*args, check=True):
    r = subprocess.run(
        [sys.executable, "-m", "ptach", *args], check=False, capture_output=True, text=True
    )
    if check:
        assert r.returncode == 0, r.stderr
    return r


def statuses():
    lines = run("list", "-a").stdout.splitlines()[1:]
    return {line.split()[0]: line.split()[1] for line in lines}


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_run_names_sessions(env):
    assert run("run", "-d", "sleep", "60").stdout == "sleep\n"
    assert run("run", "-d", "sleep", "60").stdout == "sleep-1\n"
    assert run("run", "-d", "-s", "work", "sleep", "60").stdout == "work\n"
    r = run("run", "-d", "-s", "work", "sleep", "60", check=False)
    assert r.returncode == 1 and "already exists" in r.stderr
    assert statuses() == {"sleep": "detached", "sleep-1": "detached", "work": "detached"}


def test_attach_status_and_verb_precedence(env):
    run("run", "-d", "-s", "list", "sleep", "60")
    assert "NAME" in run().stdout  # bare `ptach` lists
    assert "NAME" in run("list").stdout  # verb wins over the session name
    client = subprocess.Popen(
        ["script", "-qfc", f"{sys.executable} -m ptach attach list", "/dev/null"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wait_for(lambda: statuses() == {"list": "attached"})
    client.terminate()
    client.wait()
    wait_for(lambda: statuses() == {"list": "detached"})


def test_implicit_attach_errors(env):
    r = run("nosuch", check=False)
    assert r.returncode == 1 and "no session named 'nosuch'" in r.stderr


def test_rename_keeps_session_reachable(env, tmp_path):
    run("run", "-d", "-s", "a", "sh")
    run("run", "-d", "-s", "other", "sleep", "60")
    run("rename", "a", "b")
    marker = tmp_path / "marker"
    sock = ptach.sessions_dir() / "b"
    subprocess.run(["dtach", "-p", str(sock)], input=f"touch {marker}\n", text=True, check=True)
    wait_for(marker.exists)
    r = run("rename", "b", "other", check=False)
    assert r.returncode == 1 and "already exists" in r.stderr
    assert set(statuses()) == {"b", "other"}


def test_kill(env):
    run("run", "-d", "-s", "k", "sleep", "60")
    run("kill", "k")
    assert statuses() == {}
    assert list(ptach.sessions_dir().iterdir()) == []


def test_prune_exited_and_dead(env):
    run("run", "-d", "-s", "done", "true")
    run("run", "-d", "-s", "crashed", "sleep", "60")
    sock = ptach.real(ptach.sessions_dir() / "crashed")
    os.kill(ptach.master_pid(sock), signal.SIGKILL)
    wait_for(lambda: statuses() == {"done": "exited", "crashed": "dead"})
    r = run("list")  # only live sessions by default
    assert r.stdout == "" and "no sessions" in r.stderr
    assert sorted(run("prune").stdout.split()) == ["crashed", "done"]
    assert list(ptach.sessions_dir().iterdir()) == []


def test_config(env, tmp_path):
    assert ptach.dtach_opts(ptach.load_config()) == ["-e", "^\\"]
    (tmp_path / "config.toml").write_text('detach_character = ""\nhandle_suspend = false\n')
    assert ptach.dtach_opts(ptach.load_config()) == ["-E", "-z"]
    (tmp_path / "config.toml").write_text("handle_suspend = 1\n")
    with pytest.raises(ptach.Error):
        ptach.load_config()


def test_run_attached(env):
    client = subprocess.Popen(
        ["script", "-qfc", f"{sys.executable} -m ptach run -s live sleep 60", "/dev/null"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wait_for(lambda: statuses() == {"live": "attached"})
    client.terminate()
    client.wait()


def test_flags_override_config(env, tmp_path):
    (tmp_path / "config.toml").write_text('redraw_method = "winch"\nhandle_suspend = false\n')
    opts = lambda *argv: ptach.dtach_opts(ptach.settings(ptach.parse(list(argv))))
    assert opts("run", "vim") == ["-e", "^\\", "-r", "winch", "-z"]
    assert opts("run", "-Z", "-E", "-r", "none", "vim", "-z") == [
        "-E",
        "-r",
        "none",
    ]  # vim's -z is vim's
    assert opts("work", "-e", "^A") == ["-e", "^A", "-r", "winch", "-z"]  # implicit attach


@pytest.mark.skipif(not shutil.which("zsh"), reason="zsh not installed")
def test_zsh_completion_parses(env):
    script = run("completion", "zsh").stdout
    assert script.startswith("#compdef ptach")
    subprocess.run(["zsh", "-n"], input=script, text=True, check=True)


def test_attach_resumes_stopped_program(env):
    def state(pid):
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]

    def children(pid):
        return [int(c) for c in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]

    # The program has a child in its own process group, standing in for a job the user
    # stopped in an inner shell: attach resumes the program but must leave that job alone.
    program = "import subprocess, time; subprocess.Popen(['sleep', '60'], process_group=0); time.sleep(60)"
    run("run", "-d", "-s", "s", sys.executable, "-c", program)
    master = ptach.master_pid(ptach.real(ptach.sessions_dir() / "s"))
    (prog,) = children(master)
    wait_for(lambda: children(prog))
    (job,) = children(prog)
    os.kill(prog, signal.SIGSTOP)
    os.kill(job, signal.SIGSTOP)
    wait_for(lambda: state(prog) == "T" and state(job) == "T")

    client = subprocess.Popen(
        ["script", "-qfc", f"{sys.executable} -m ptach attach s", "/dev/null"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wait_for(lambda: state(prog) != "T")
    assert state(job) == "T"
    client.terminate()
    client.wait()
    os.kill(job, signal.SIGKILL)
