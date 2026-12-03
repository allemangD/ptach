"""ptach: name and manage dtach sessions. See README.md for the design."""

import argparse
import contextlib
import fcntl
import itertools
import os
import pwd
import secrets
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from importlib.resources import files
from pathlib import Path

LIVE = ("attached", "detached")


class Error(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("PTACH_DIR") or "~/.ptach").expanduser().absolute()


def sessions_dir() -> Path:
    home().mkdir(mode=0o700, exist_ok=True)
    d = home() / "sessions"
    d.mkdir(mode=0o700, exist_ok=True)
    if len(os.fsencode(d / ".01234567")) >= 104:  # sun_path limit (104 on BSD/macOS, 108 on Linux)
        raise Error(f"socket paths under {d} are too long; set PTACH_DIR to a shorter path")
    return d


@contextlib.contextmanager
def lock():
    """Serialize changes to the sessions directory. Released automatically if ptach dies."""
    sessions_dir()
    with open(home() / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_config() -> dict:
    cfg = tomllib.loads(files(__name__).joinpath("default.toml").read_text())
    path = home() / "config.toml"
    if path.exists():
        user = tomllib.loads(path.read_text())
        for key, value in user.items():
            if key not in cfg or type(value) is not type(cfg[key]):
                raise Error(f"{path}: invalid setting {key} = {value!r}")
        cfg |= user
    return cfg


def settings(args: argparse.Namespace) -> dict:
    """Config with any command-line overrides applied."""
    cfg = load_config()
    return cfg | {key: getattr(args, key) for key in cfg if hasattr(args, key)}


def dtach_opts(cfg: dict) -> list[str]:
    char = cfg["detach_character"]
    opts = ["-e", char] if char else ["-E"]
    if cfg["redraw_method"]:
        opts += ["-r", cfg["redraw_method"]]
    if not cfg["handle_suspend"]:
        opts.append("-z")
    return opts


def exec_dtach(*args: str) -> None:
    try:
        os.execvp("dtach", ["dtach", *args])
    except FileNotFoundError:
        raise Error("dtach not found on PATH") from None


def check_name(name: str) -> str:
    if not name or "/" in name or name[0] in ".-":
        raise Error(f"invalid session name {name!r}")
    return name


def resolve(name: str) -> Path:
    """Return the symlink for a named session."""
    link = sessions_dir() / check_name(name)
    if not link.is_symlink():
        raise Error(f"no session named {name!r}")
    return link


def real(link: Path) -> Path:
    return link.parent / os.readlink(link)


def status(path: Path) -> tuple[str, os.stat_result | None]:
    """Status of the session at path (a name symlink or a socket) and its socket's stat."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return "exited", None
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(str(path))
        except ConnectionRefusedError:
            return "dead", st
    return ("attached" if st.st_mode & stat.S_IXUSR else "detached"), st


def sessions() -> list[tuple[str | None, str, Path]]:
    """(name, socket id, path) for each named session, then each unnamed socket."""
    d = sessions_dir()
    named = [(p.name, os.readlink(p), p) for p in d.iterdir() if p.is_symlink()]
    targets = {sid for _, sid, _ in named}
    unnamed = [
        (None, p.name, p)
        for p in d.iterdir()
        if p.name.startswith(".") and not p.is_symlink() and p.name not in targets
    ]
    return named + unnamed


def timestamp(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")


def cmd_list(args, cfg) -> None:
    rows = []
    for name, sid, path in sessions():
        state, st = status(path)
        if args.all or state in LIVE:
            times = [timestamp(st.st_mtime), timestamp(st.st_ctime)] if st else ["", ""]
            row = [name or "-", state, *times] + ([sid] if args.all else [])
            rows.append((st.st_mtime if st else float("inf"), row))
    if not rows:
        print(
            "no sessions; start one with `ptach run [CMD]`, or see `ptach --help`", file=sys.stderr
        )
        return
    table = [["NAME", "STATUS", "CREATED", "ACTIVE"] + (["ID"] if args.all else [])]
    table += [row for _, row in sorted(rows, key=lambda r: (r[0], r[1][0]))]
    widths = [max(len(row[i]) for row in table) for i in range(len(table[0]))]
    for row in table:
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())


def cmd_attach(args, cfg) -> None:
    link = resolve(args.name)
    state, _ = status(link)
    if state not in LIVE:
        raise Error(f"session {args.name!r} is {state}; remove it with `ptach prune`")
    resume(real(link))
    exec_dtach("-a", str(real(link)), *dtach_opts(cfg))


def cmd_run(args, cfg) -> None:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        command = [os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell]
    d = sessions_dir()
    sock = d / ("." + secrets.token_hex(4))
    # Claim the name and start the session under the lock: `dtach -n` returns only once the
    # socket exists, so a concurrent prune never sees the new name dangling.
    with lock():
        if args.name:
            name = check_name(args.name)
            try:
                os.symlink(sock.name, d / name)
            except FileExistsError:
                raise Error(f"session {name!r} already exists") from None
        else:
            base = check_name(os.path.basename(command[0]))
            for i in itertools.count():
                name = f"{base}-{i}" if i else base
                try:
                    os.symlink(sock.name, d / name)
                    break
                except FileExistsError:
                    pass
        try:
            dtach = ["dtach", "-n", str(sock), *dtach_opts(cfg), *command]
            started = subprocess.run(dtach, check=False).returncode == 0
        except FileNotFoundError:
            started = False
        if not started:
            (d / name).unlink()
            raise Error("failed to start dtach")
    if args.detach:
        print(name)
    elif not sock.exists():
        raise Error(f"session {name!r} exited immediately")
    else:
        exec_dtach("-a", str(sock), *dtach_opts(cfg))


def cmd_rename(args, cfg) -> None:
    with lock():
        link = resolve(args.old)
        try:
            os.symlink(os.readlink(link), link.parent / check_name(args.new))
        except FileExistsError:
            raise Error(f"session {args.new!r} already exists") from None
        link.unlink()


def master_pid(sock: Path) -> int:
    """PID of the dtach master listening on sock. Linux-only: reads /proc."""
    with open("/proc/net/unix") as f:
        inodes = {
            f"socket:[{fields[6]}]"
            for fields in (line.split(maxsplit=7) for line in f)
            if len(fields) == 8 and fields[7].rstrip("\n") == str(sock)
        }
    for fd in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            if os.readlink(fd) in inodes:
                return int(fd.parts[2])
        except OSError:
            pass
    raise Error(f"no process found listening on {sock}")


def resume(sock: Path) -> None:
    """SIGCONT the session's program, which may have stopped itself (e.g. nvim on ^Z) with no
    job-control shell in the session to resume it. Linux-only; skipped where /proc is missing."""
    try:
        master = master_pid(sock)
        with open(f"/proc/{master}/task/{master}/children") as f:
            children = [int(pid) for pid in f.read().split()]
    except FileNotFoundError:
        return
    for child in children:
        with contextlib.suppress(ProcessLookupError):  # exited meanwhile
            os.killpg(os.getpgid(child), signal.SIGCONT)


def cmd_kill(args, cfg) -> None:
    with lock():
        link = resolve(args.name)
        sock = real(link)
        if status(link)[0] in LIVE:
            pid = master_pid(sock)
            os.kill(pid, signal.SIGTERM)
            for _ in range(100):
                if not os.path.lexists(sock):
                    break
                time.sleep(0.01)
            else:
                raise Error(f"session {args.name!r} (pid {pid}) did not exit after SIGTERM")
        sock.unlink(missing_ok=True)
        link.unlink()


def cmd_prune(args, cfg) -> None:
    with lock():
        for name, sid, path in sessions():
            state, _ = status(path)
            if state not in LIVE:
                (path.parent / sid).unlink(missing_ok=True)
                if name:
                    path.unlink()
                print(name or sid)


def cmd_completion(args, cfg) -> None:
    print(files(__name__).joinpath("_ptach").read_text(), end="")


def parse(argv: list[str]) -> argparse.Namespace:
    verbs = {"list", "attach", "run", "rename", "kill", "prune", "completion"}
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help")):
        argv = ["list", *argv]
    elif argv[0] not in verbs and not argv[0].startswith("-"):
        argv = ["attach", *argv]

    parser = argparse.ArgumentParser(prog="ptach", description="Name and manage dtach sessions.")
    sub = parser.add_subparsers(required=True)

    # Per-invocation overrides of config.toml; dests match its keys. Absent flags leave no attribute.
    dtach = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    group = dtach.add_argument_group("dtach options (override config.toml)")
    group.add_argument("-e", dest="detach_character", metavar="CHAR", help="detach character")
    group.add_argument(
        "-E", dest="detach_character", action="store_const", const="", help="disable detaching"
    )
    group.add_argument(
        "-r", dest="redraw_method", metavar="METHOD", help="redraw method: none, ctrl_l, or winch"
    )
    group.add_argument(
        "-z",
        dest="handle_suspend",
        action="store_false",
        help="pass dtach -z: the suspend key goes to the program",
    )
    group.add_argument(
        "-Z",
        dest="handle_suspend",
        action="store_true",
        help="don't pass dtach -z: the suspend key suspends dtach",
    )

    p = sub.add_parser("list", help="list sessions")
    p.add_argument("-a", "--all", action="store_true", help="show every session and its status")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("attach", help="attach to a session", parents=[dtach])
    p.add_argument("name")
    p.set_defaults(func=cmd_attach)

    p = sub.add_parser("run", help="start a session", parents=[dtach])
    p.add_argument("-d", "--detach", action="store_true", help="start detached and print the name")
    p.add_argument("-s", "--session", dest="name", help="session name")
    p.add_argument("command", nargs=argparse.REMAINDER, help="command (default: your shell)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("rename", help="rename a session")
    p.add_argument("old")
    p.add_argument("new")
    p.set_defaults(func=cmd_rename)

    p = sub.add_parser("kill", help="terminate a session and remove it")
    p.add_argument("name")
    p.set_defaults(func=cmd_kill)

    p = sub.add_parser("prune", help="remove exited and dead sessions")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("completion", help="print a shell completion script")
    p.add_argument("shell", choices=["zsh"])
    p.set_defaults(func=cmd_completion)

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        args.func(args, settings(args))
    except Error as e:
        print(f"ptach: {e}", file=sys.stderr)
        return 1
    return 0
