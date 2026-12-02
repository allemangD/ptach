# ptach

A small, zero-dependency, pip-installable session manager for
[dtach](https://github.com/crigler/dtach), inspired by [atach](https://github.com/sorin-ionescu/atach).

ptach names dtach sessions, keeps their sockets in one place, and reports their
status directly from the filesystem — no state files, no daemon.

## Requirements

- Python ≥ 3.11
- `dtach` on `PATH`

ptach targets Linux. Everything except `ptach kill` uses only POSIX
facilities and may work elsewhere (e.g. macOS), but this is not tested or
promised. `kill` reads `/proc` and is Linux-only.

## Usage

```
ptach [list] [-a]                         list sessions
ptach [attach] NAME                       attach to a session
ptach run [-d] [-s NAME] [CMD [ARGS...]]  start a session
ptach rename OLD NEW                      rename a session
ptach kill NAME                           terminate a session and remove it
ptach prune                               remove exited and dead sessions
```

With no arguments, `ptach` runs `list`. If the first argument is not a verb,
it is a session name to attach to. Verbs take precedence: a session named
`list` is reached with `ptach attach list`.

- **list** — live sessions (`attached` or `detached`) with `NAME STATUS CREATED
  ACTIVE`, oldest first. `-a` shows every session and its status, plus its
  socket ID.
- **attach** — attach to a live session. Fails for missing, exited, or dead
  sessions.
- **run** — start `CMD` (default: your login shell) in a new session and
  attach, or start it detached with `-d` (the session name is printed).
  Everything after `run`'s own options belongs to the command. The name is
  `-s NAME` if given (an error if taken), otherwise the command's basename,
  auto-numbered if taken: `zsh`, `zsh-1`, …
- **rename** — rename a session in any state. Never overwrites an existing
  name.
- **kill** — send SIGTERM to the session's dtach master, wait for it to exit,
  and remove the session.
- **prune** — remove exited and dead sessions, printing each.

Errors print `ptach: …` to stderr and exit 1. `attach` and `run` exec dtach,
so their exit status is dtach's.

## Session status

| Status     | Meaning                                                         |
|------------|-----------------------------------------------------------------|
| `attached` | running, with at least one client attached                      |
| `detached` | running, no clients attached                                    |
| `exited`   | the program exited normally; only the name remains              |
| `dead`     | dtach died uncleanly (crash, `kill -9`); its socket remains     |

`CREATED` is when the session started; `ACTIVE` is the last attach or detach.
Neither is known for `exited` sessions.

## Configuration

Optional `~/.ptach/config.toml`, merged over these defaults. Unknown keys and
wrong types are errors. Values are passed to dtach for both `attach` and `run`.

```toml
detach_character = "^\\"  # dtach -e; "" disables detaching (dtach -E)
redraw_method = "ctrl_l"   # dtach -r: none, ctrl_l, or winch
handle_suspend = false     # false passes dtach -z (suspend key goes to the program)
```

## How it works

```
$PTACH_DIR (default ~/.ptach)
├── config.toml
└── sessions/
    ├── .1a2b3c4d          dtach socket, named by a random ID
    └── work -> .1a2b3c4d  session name
```

dtach only ever sees the hidden socket path, so names can change freely.
Everything else comes from what dtach already does:

- the socket's mtime is when the session started;
- dtach sets the socket's user-execute bit while a client is attached, which
  also updates its ctime;
- on a clean exit, dtach deletes the socket, leaving a dangling symlink
  (`exited`);
- a socket that refuses connections has no dtach master behind it (`dead`).

`run` claims a name by creating the symlink before starting dtach. Creating a
symlink is atomic, so two concurrent `run`s can't take the same name.

A socket with no symlink (e.g. the name was deleted by hand) appears in
`list -a` by ID, and `prune` removes it if dead. To recover one, link it
yourself: `ln -s .1a2b3c4d ~/.ptach/sessions/NAME`.
