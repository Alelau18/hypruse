"""Thin layer over Hyprland's hyprctl IPC.

Everything hypruse knows about the desktop comes through here, and every
workspace/window action goes back out through dispatch(). Requests are the
ones the hyprctl binary would send, written to Hyprland's request socket
directly (_run): the binary re-reads the request it assembles from argv,
so an argument that merely CONTAINED "/--batch" (a window class in a
notice, a workspace name, a key) turned the request into a batch that
Hyprland splits on ';', each piece a request of its own, and every
argument sat in a child process's argv, which any local user can read
from /proc, typed characters included.

Hyprland 0.56 shipped a second config manager, and which one a session runs
changes the IPC, not just how the config is written: under the Lua manager
`hyprctl dispatch` evaluates its argument as a Lua expression and `hyprctl
keyword` is refused outright. It is chosen by the config file's EXTENSION,
so it is not something a version check can answer. provider() probes it and
the rest of this module speaks whichever language came back.

Coordinates everywhere in hypruse are Hyprland's global *logical* layout
coordinates, the same space `hyprctl cursorpos`, client `at`, and cursor
positioning use.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
from collections.abc import Callable
from typing import Any

from hypruse import journal


class HyprctlError(RuntimeError):
    """hyprctl failed, returned an error, or is unreachable."""


class RequestRefused(HyprctlError):
    """hypruse refused to send a request, so nothing reached Hyprland. Still a
    HyprctlError, so every handler of a failed call catches it as before; it
    is told apart where that matters: dispatch() does not re-probe the
    config manager over it, the CLI exits 3 (refused) instead of 1, and the
    journal records it as refused."""


def refuse_argument(text: str) -> None:
    """Refuse, before a dry run returns its plan, an argument that _run or
    lua_str would refuse when the request is built: a NUL byte, which no
    request can carry."""
    if "\0" in text:
        raise RequestRefused("a NUL byte cannot be sent to Hyprland")


# Hyprland batches only a request that STARTS with [[BATCH]]: 0.57 checks
# the raw request (S1.cpp dispatch), 0.56 and older the command after the
# flags. hypruse's requests start with their flags, a "/" and one of its own
# command words, so no argument can make a batch.
_COMMAND = re.compile(r"[a-z]+")
_TIMEOUT_S = 5.0  # hyprctl's own read timeout


def socket_path() -> str:
    """Hyprland's request socket, the one the hyprctl binary writes to."""
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        raise HyprctlError(
            "HYPRLAND_INSTANCE_SIGNATURE is not set, hypruse needs a running Hyprland session")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "hypr", sig, ".socket.sock")


def _request(request: str, what: str, batch: bool = False) -> str:
    """Send one request and read the reply until Hyprland closes the
    connection, as hyprctl does. The write side is shut after the request:
    Hyprland 0.56 and older read in 1023-byte steps until a short one, and
    without the end of input a request of exactly that many bytes would hold
    the compositor until the timeout. A reply starting "error:" is a failure
    (hyprctl's exit status 7), except for a batch, whose caller reads each
    command's answer itself."""
    if "\0" in request:
        raise RequestRefused("a NUL byte cannot be sent to Hyprland")
    path = socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(_TIMEOUT_S)
    chunks: list[bytes] = []
    try:
        sock.connect(path)
        sock.sendall(request.encode("utf-8", "surrogateescape"))
        sock.shutdown(socket.SHUT_WR)
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    except TimeoutError as exc:
        raise HyprctlError(f"hyprctl {what} timed out") from exc
    except OSError as exc:
        raise HyprctlError(
            f"cannot reach Hyprland at {path} ({exc.strerror or exc}), hypruse needs a "
            "running Hyprland session") from exc
    finally:
        sock.close()
    # a title or class is the client's own bytes: an invalid one must not
    # make the whole desktop unreadable
    out = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not batch and out.startswith("error:"):
        raise HyprctlError(f"hyprctl {what}: {out}")
    return out


def _run(*args: str) -> str:
    """`hyprctl ARGS`: the request the binary would build from these argv
    words (flags, a "/", the command and its arguments joined by spaces),
    written to the socket. The command is always one of hypruse's own fixed
    words, so free text in an argument stays an argument: Hyprland batches
    only a request that STARTS with [[BATCH]], which only a "--batch" first
    word builds, from commands hypruse assembled itself."""
    if any("\0" in a for a in args):
        raise RequestRefused("a NUL byte cannot be sent to Hyprland")
    rest = list(args)
    flags = ""
    while rest and rest[0] == "-j":
        flags += "j"
        rest.pop(0)
    what = " ".join(args)
    if rest and rest[0] == "--batch":
        if any(ch in rest[1] for ch in "[]") or len(rest) != 2:
            raise HyprctlError("a batch is only commands hypruse builds")
        return _request("[[BATCH]]" + rest[1], what, batch=True)
    # only the first word is the command: a query passes its arguments in
    # the same argv word (`getoption misc:focus_on_activate`)
    if not rest or not _COMMAND.fullmatch(rest[0].split(" ", 1)[0]):
        # Hyprland strips the flags and matches the command by prefix, so a
        # first word of "[[BATCH]]..." would still make a batch
        raise HyprctlError(f"hyprctl {what}: not a hyprctl command")
    return _request(f"{flags}/{' '.join(rest)}", what)


def query(command: str) -> Any:
    """Run a JSON query: monitors, workspaces, clients, activewindow, cursorpos, ..."""
    out = _run("-j", command)
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise HyprctlError(f"unparseable hyprctl -j {command} output: {out[:200]!r}") from exc


def _batch_spec(commands: list[str]) -> str:
    """Commands joined for one [[BATCH]] request. Hyprland 0.57 splits a
    batch on ';' and reads a backslash as an escape, and 0.56 and older do
    not split inside [brackets], so a command holding any of these would
    split one way on one version and another way on the next: refused, not
    escaped. The message never repeats a command: one may name typed keys."""
    if any(ch in c for c in commands for ch in ";[]\\\0"):
        raise HyprctlError("a batched hyprctl command may not contain ; [ ] \\ or a NUL byte")
    return " ; ".join(commands)


def batch_query(commands: list[str]) -> list[Any]:
    """Run several JSON queries in ONE request instead of one per command.
    Hyprland joins the JSON documents with blank lines, so split them by
    decoding successive values."""
    if any(not _COMMAND.fullmatch(c.split(" ", 1)[0]) for c in commands):
        raise HyprctlError("batch_query takes hyprctl query names")
    spec = _batch_spec([f"j/{c}" for c in commands])
    out = _run("--batch", spec)
    decoder = json.JSONDecoder()
    vals: list[Any] = []
    i, n = 0, len(out)
    while i < n:
        while i < n and out[i].isspace():
            i += 1
        if i >= n:
            break
        try:
            value, i = decoder.raw_decode(out, i)
        except json.JSONDecodeError as exc:
            raise HyprctlError(
                f"unparseable hyprctl --batch output near {out[i : i + 80]!r}"
            ) from exc
        vals.append(value)
    if len(vals) != len(commands):
        raise HyprctlError(
            f"hyprctl --batch returned {len(vals)} results for {len(commands)} commands"
        )
    return vals


# --- config manager ---------------------------------------------------------

# Hyprland 0.56 added a Lua config manager beside the original hyprlang one,
# and picks between them by the config file's extension: `hyprland.lua` is
# looked for BEFORE `hyprland.conf`, a fresh install is given a .lua, and
# safe mode always boots one. That choice reaches the IPC. Under the Lua
# manager `hyprctl dispatch X` is a shorthand for evaluating the Lua
# expression `hl.dispatch(X)`, so a legacy dispatcher string like
# `movecursor 100 100` is a syntax error, and `hyprctl keyword` answers
# "keyword can't work with non-legacy parsers. Use eval." The hyprlang
# manager is untouched, including on 0.56, which is why this is a provider
# check and NOT a version check.
LUA = "lua"
HYPRLANG = "hyprlang"


def parse_provider(out: str) -> str:
    """Read the config manager out of a `hyprctl -j status` reply.

    Anything unreadable means hyprlang. `status` arrived with the Lua
    manager in 0.56, and an older compositor answers the plain string
    "unknown request" with exit code 0, which is exactly the session that
    wants the legacy strings; so does a reply with a provider name this
    version of hypruse has never heard of, since legacy is the only other
    language it can speak."""
    try:
        return LUA if json.loads(out).get("configProvider") == LUA else HYPRLANG
    except (json.JSONDecodeError, AttributeError):
        return HYPRLANG


_provider: str | None = None


def provider() -> str:
    """Which config manager this session runs, probed once and cached.

    `-j status` and not `systeminfo`: both carry the line, but systeminfo
    shells out to `lspci` on the compositor's own event loop and takes two
    seconds, which is a desktop freeze to pay for a string. A probe that
    cannot reach the compositor answers hyprlang without caching, so the
    caller gets the legacy path (right for every pre-0.56 session) and the
    next call tries again rather than inheriting a guess."""
    global _provider
    if _provider is None:
        try:
            _provider = parse_provider(_run("-j", "status"))
        except HyprctlError:
            return HYPRLANG
    return _provider


def forget_provider() -> None:
    """Drop the cached probe, so the next call re-reads it. A session can
    change manager while hypruse is running: `hyprctl reload full-reset`
    re-picks it from the config file's extension, and entering safe mode
    forces the Lua one."""
    global _provider
    _provider = None


# --- Lua ---------------------------------------------------------------------

# Everything hypruse sends on the Lua path is built by the helpers below and
# never by an f-string over raw input. `hyprctl dispatch` hands its argument
# to the compositor's own interpreter as an EXPRESSION, with the standard
# library open, so an unescaped argument is not a syntax error to shrug at:
# it is code running inside the compositor.

_LUA_LITERAL = frozenset(range(0x20, 0x7F)) - {0x22, 0x5C}


def lua_str(text: str) -> str:
    """`text` as a Lua string literal, byte for byte.

    Escapes are three digits (`\\009`, not `\\9`) because Lua reads up to
    three, so a short escape followed by a digit character silently becomes
    a different byte. Long-bracket literals would be the obvious
    alternative and are worse on every count: they swallow a leading
    newline, rewrite CRLF, and end early on a closing bracket in the
    content, which turns the rest of the payload into code."""
    if "\0" in text:
        raise RequestRefused("a NUL byte cannot be sent to hyprctl")
    body = "".join(
        chr(b) if b in _LUA_LITERAL else f"\\{b:03d}" for b in text.encode("utf-8")
    )
    return f'"{body}"'


def _lua_exec(command: str) -> str:
    # exec_cmd, not exec_raw: only exec_cmd reaches the spawner that parses
    # a leading `[workspace 3 silent]` rule prefix, which is how launch()
    # places a window. It is the same C++ spawn call legacy `exec` made.
    return f"hl.dsp.exec_cmd({lua_str(command)})"


def _lua_movecursor(x: str, y: str) -> str:
    return f"hl.dsp.cursor.move({{ x = {int(x)}, y = {int(y)} }})"


def _lua_focuswindow(window: str) -> str:
    return f"hl.dsp.focus({{ window = {lua_str(window)} }})"


def _lua_workspace(workspace: str) -> str:
    # `hl.dsp.workspace` holds rename/move/swap, not the switch: changing
    # which workspace you are LOOKING at is hl.dsp.focus, the same
    # dispatcher that focuses a window.
    return f"hl.dsp.focus({{ workspace = {lua_str(workspace)} }})"


def _lua_closewindow(window: str) -> str:
    return f"hl.dsp.window.close({{ window = {lua_str(window)} }})"


def _lua_movetoworkspacesilent(arg: str) -> str:
    # `follow = false` is the entire difference between this and the loud
    # move, and it has to be the Lua literal. Hyprland reads the field as
    # `silent = follow.has_value() && !*follow`, so leaving it out, or
    # sending anything that is not boolean false, drags the human's view to
    # the target workspace and still answers "ok".
    workspace, _, window = arg.partition(",")
    target = f", window = {lua_str(window)}" if window else ""
    return f"hl.dsp.window.move({{ workspace = {lua_str(workspace)}{target}, follow = false }})"


_LUA_FULLSCREEN_MODES = {"0": "fullscreen", "1": "maximized"}


def _lua_fullscreen(mode: str = "0", window: str = "") -> str:
    # window= toggles that window without focusing it: hlWindowFullscreen
    # hands it to the dispatcher as the window to act on (0.56 and 0.57).
    # The legacy dispatcher has no such argument; see _legacy_request.
    name = _LUA_FULLSCREEN_MODES.get(mode)
    if name is None:
        raise HyprctlError(f"fullscreen {mode}: expected 0 (fullscreen) or 1 (maximized)")
    target = f", window = {lua_str(window)}" if window else ""
    return f'hl.dsp.window.fullscreen({{ mode = "{name}", action = "toggle"{target} }})'


def _lua_togglefloating(window: str = "") -> str:
    target = f", window = {lua_str(window)}" if window else ""
    return f'hl.dsp.window.float({{ action = "toggle"{target} }})'


def _lua_tagwindow(tag: str, window: str = "") -> str:
    # the +/- prefix stays inside the tag string on both sides: Hyprland's
    # tag keeper reads it there ('+' sets, '-' unsets, bare toggles).
    target = f", window = {lua_str(window)}" if window else ""
    return f"hl.dsp.window.tag({{ tag = {lua_str(tag)}{target} }})"


# Every dispatcher hypruse emits, and the Lua expression that does the same
# thing. Each pair lands on the SAME C++ action, so the desktop behaves
# identically either way; the two places where the Lua defaults are not the
# legacy ones (a silent move, a fullscreen toggle) are spelled out above.
def _lua_sendshortcut(arg: str) -> str:
    # every comma, not the first two: the window field is a selector, and a
    # split that leaves later commas inside it hands Hyprland whatever
    # selector the text after them names (send_shortcut checks the fields;
    # this keeps the builder from being the place that check can be missed)
    fields = [p.strip() for p in arg.split(",")]
    if len(fields) != 3:
        raise ValueError(f"expected mods, key, window; got {len(fields)} fields")
    mods, key, window = fields
    # no window: Hyprland moves no focus and hands the key to the keyboard focus
    target = f", window = {lua_str(window)}" if window else ""
    return f"hl.dsp.send_shortcut({{ mods = {lua_str(mods)}, key = {lua_str(key)}{target} }})"


def _lua_setprop(window: str, prop: str, value: str) -> str:
    # Hyprland takes the value only as a string and parses it per property:
    # "0" and "1" for the booleans
    return (
        f"hl.dsp.window.set_prop({{ prop = {lua_str(prop)}, value = {lua_str(value)}, "
        f"window = {lua_str(window)} }})"
    )


def _lua_pin(window: str = "") -> str:
    target = f", window = {lua_str(window)}" if window else ""
    return f'hl.dsp.window.pin({{ action = "toggle"{target} }})'


def _window_vector(arg: str) -> tuple[int, int, str]:
    """The `exact X Y,WINDOW` argument of the legacy movewindowpixel and
    resizewindowpixel, as two integers and a window selector. Only the
    absolute form hypruse sends is taken, and the numbers go into the Lua
    source unquoted, so anything that is not an integer is refused here
    rather than spliced in."""
    vector, _, window = arg.partition(",")
    exact, x, y = vector.split()
    if exact != "exact":
        raise ValueError(f"expected 'exact X Y', got {vector!r}")
    return int(x), int(y), window


def _lua_movewindowpixel(arg: str) -> str:
    # the x, y form of hl.dsp.window.move is absolute (relative defaults to
    # false) and in global layout pixels, the space hyprctl reports `at` in
    x, y, window = _window_vector(arg)
    target = f", window = {lua_str(window)}" if window else ""
    return f"hl.dsp.window.move({{ x = {x}, y = {y}{target} }})"


def _lua_resizewindowpixel(arg: str) -> str:
    # hl.dsp.window.resize calls the new width and height x and y
    w, h, window = _window_vector(arg)
    target = f", window = {lua_str(window)}" if window else ""
    return f"hl.dsp.window.resize({{ x = {w}, y = {h}{target} }})"


def _lua_togglespecialworkspace(name: str = "") -> str:
    # the bare name, as the legacy dispatcher takes it: Hyprland adds the
    # `special:` prefix itself, so "special:term" would name
    # special:special:term. No name is its unnamed one, special:special.
    return f"hl.dsp.workspace.toggle_special({lua_str(name or 'special')})"


_LUA_DISPATCH = {
    "exec": _lua_exec,
    "movecursor": _lua_movecursor,
    "focuswindow": _lua_focuswindow,
    "workspace": _lua_workspace,
    "closewindow": _lua_closewindow,
    "movetoworkspacesilent": _lua_movetoworkspacesilent,
    "fullscreen": _lua_fullscreen,
    "togglefloating": _lua_togglefloating,
    "tagwindow": _lua_tagwindow,
    "sendshortcut": _lua_sendshortcut,
    "setprop": _lua_setprop,
    "pin": _lua_pin,
    "movewindowpixel": _lua_movewindowpixel,
    "resizewindowpixel": _lua_resizewindowpixel,
    "togglespecialworkspace": _lua_togglespecialworkspace,
}


def lua_dispatch(name: str, args: tuple[str, ...] = ()) -> str:
    """The Lua expression for a legacy dispatcher call, as one argument for
    `hyprctl dispatch`. Sent as a single argv element: hyprctl joins argv
    with spaces, and the expression already carries its own."""
    build = _LUA_DISPATCH.get(name)
    if build is None:
        raise HyprctlError(
            f"dispatch {name}: this session runs the Lua config manager, which does "
            "not speak the legacy dispatcher strings, and hypruse has no Lua form "
            f"for {name!r}"
        )
    try:
        return build(*args)
    except (TypeError, ValueError) as exc:
        raise HyprctlError(f"dispatch {name} {' '.join(args)}: {exc}") from exc


def eval_lua(code: str) -> None:
    """Run a snippet in the compositor's own Lua interpreter (`hyprctl
    eval`). The config-edit sibling of keyword(), and refused by the
    hyprlang manager the way keyword() is refused by the Lua one. Not an
    acting path: dispatchers go through dispatch(), which is where the
    dry-run barrier lives."""
    out = _run("eval", code)
    if out != "ok":
        raise HyprctlError(f"eval {code}: {out}")


# --- acting -----------------------------------------------------------------


def _legacy_request(name: str, args: tuple[str, ...]) -> tuple[str, ...]:
    """The argv of a legacy dispatcher call. The hyprlang `fullscreen` takes
    only a mode and set or unset, and acts on the focused window: it reads
    a window in the second word as neither, does nothing, and answers "ok"
    (DispatcherTranslator.cpp in 0.56). So a window for it is refused here,
    where both the first attempt and the retry after a config manager
    change pass, rather than sent to be ignored while the reply claims the
    toggle."""
    if name == "fullscreen" and len(args) > 1:
        raise RequestRefused(
            "the hyprlang config manager's fullscreen dispatcher works only on the "
            "focused window and has no way to name another"
        )
    return (name, *args)


def _dispatch_as(prov: str, name: str, args: tuple[str, ...]) -> None:
    request = (lua_dispatch(name, args),) if prov == LUA else _legacy_request(name, args)
    out = _run("dispatch", *request)
    if out != "ok":
        raise HyprctlError(f"dispatch {name} {' '.join(args)}: {out}")


def dispatch(name: str, *args: str) -> None:
    """Run a dispatcher; Hyprland answers 'ok' on success, an error string
    otherwise. Every dispatcher changes the desktop, so this is the second
    dry-run barrier alongside the input path (see journal.refuse_if_dry).
    Reads go through query/batch_query and are never barriered.

    Callers pass the legacy dispatcher name and arguments whichever config
    manager is running; translation to Lua happens here, so the shape of a
    window op is one thing described in one place."""
    journal.refuse_if_dry(f"dispatch {name}")
    was = provider()
    try:
        _dispatch_as(was, name, args)
    except RequestRefused:
        raise  # nothing was sent, so there is no manager change to look for
    except HyprctlError:
        # the failure may be that the session changed manager under us
        if not _provider_moved(was):
            raise
        _dispatch_as(provider(), name, args)


def focus_and_fullscreen(window: str, mode: str,
                         landed: Callable[[], None] | None = None) -> None:
    """Focus a window and toggle fullscreen (mode "0") or maximize ("1") on
    it, the toggle in ONE batch request with a focus. For the hyprlang
    config manager, whose fullscreen dispatcher acts only on the focused
    window: as two requests, a focus change of the human's between them
    would turn the toggle onto their window. Hyprland runs a batch inside
    one event-loop step, where nothing of theirs can land.

    Hyprland also runs every command of a batch, so a focus that failed
    there would leave the toggle on whatever window had the focus. The
    window is therefore focused on its own first, and when that fails (it
    closed in between, say) this raises and toggles nothing, as 0.16.0's
    two requests did. Only a window that closes between that focus and the
    batch can still leave the toggle on the focused window, and the error
    says so. Raises unless every answer is "ok".

    `landed` runs between that focus and the batch, to refuse when the focus
    did not move to the window: Hyprland answers "ok" to a focuswindow that
    a lock or a launcher kept from landing, and the batch would then toggle
    the window that kept it. When it raises, no toggle is sent."""
    journal.refuse_if_dry("dispatch fullscreen")
    dispatch("focuswindow", window)
    if landed is not None:
        landed()
    prov = provider()
    calls = (("focuswindow", (window,)), ("fullscreen", (mode,)))
    spec = _batch_spec([
        "dispatch " + (lua_dispatch(n, a) if prov == LUA else " ".join(_legacy_request(n, a)))
        for n, a in calls
    ])
    out = _run("--batch", spec)
    answers = [a.strip() for a in out.split(_BATCH_REPLY_SEP)] if out else []
    if answers == ["ok", "ok"]:
        return
    if len(answers) == 2 and answers[0] != "ok" and answers[1] == "ok":
        raise HyprctlError(
            f"Hyprland did not focus {window} ({answers[0]}), and its fullscreen toggle went "
            "to the focused window"
        )
    raise HyprctlError(
        f"focuswindow {window}, then fullscreen {mode}: {' | '.join(answers) or 'no answer'}"
    )


def _provider_moved(was: str) -> bool:
    """After a request in `was`'s language failed: re-probe the config
    manager and say whether it really moved. Only a re-probe that reached
    the compositor counts: provider() answers hyprlang on an unreachable
    one, and a guess is not evidence the manager moved. It matters because
    the failure could equally have been the compositor going quiet mid-call,
    where a retry would repeat a dispatch that did land. When the answer
    really did move, the first attempt was in the wrong language and inert
    (a legacy string does not parse as Lua, and an escaped Lua expression is
    not a dispatcher name), so there is nothing to repeat."""
    forget_provider()
    return provider() != was and _provider is not None


# What send_shortcut accepts in each of its three fields. They travel as ONE
# comma-separated string that both config managers split on commas (the
# hyprlang translator with CVarList2, the Lua builder above), and the third
# field is a window SELECTOR: text after a comma in a key or a modifier ends
# up there, where "active", "class:REGEX|" or "title:REGEX|" sends the key to
# a window no guard looked at, while every guard checked `address`. hyprlang
# on hyprutils 0.14 refuses the extra field today only because CVarList2
# ignores its field limit, which is an accident, not a contract. So the
# fields are held to the grammar hypruse itself produces, here, the one
# place every sendshortcut goes through.
# A name of digits alone is no keysym name: Hyprland reads two or more
# digits as a keycode, and one from 272 up as a mouse button, which a
# caller's key must never become. A single digit is the digit key.
KEYSYM_NAME = re.compile(r"(?![0-9]+\Z)[A-Za-z0-9_]+|[0-9]")
SHORTCUT_MODS = frozenset(
    {"SHIFT", "CAPS", "CTRL", "CONTROL", "ALT", "MOD2", "MOD3", "SUPER", "WIN", "LOGO",
     "MOD4", "META", "MOD5"})
_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
# The key field also takes `code:N`, the keycode keymap names a key by where
# Hyprland would find another key under its name. Only hypruse's own key
# mapping produces it: KEYSYM_NAME, which a caller's combo is held to, has
# no ":".
_SHORTCUT_KEY = re.compile(rf"{KEYSYM_NAME.pattern}|code:[0-9]+")


def _check_shortcut(mods: str, key: str, address: str, *, focus: bool = False) -> None:
    """Hold one key's three fields to that grammar. An empty address sends to
    the keyboard focus, taken only where `focus` says the caller means it.
    The message never repeats the key: on the typing path it names a typed
    character."""
    if not _SHORTCUT_KEY.fullmatch(key):
        raise RequestRefused("sendshortcut: the key is not a keysym name")
    if mods and not set(mods.split(" ")) <= SHORTCUT_MODS:
        raise RequestRefused("sendshortcut: the modifiers are not Hyprland modifier names")
    if not (_ADDRESS.fullmatch(address) or (focus and address == "")):
        raise RequestRefused(f"sendshortcut: {address!r} is not a window address")


def window_key(client: Any) -> str | None:
    """A window's identity that no later window can inherit. The address
    is the heap pointer of Hyprland's window object, which the allocator
    hands to a new window once the old one is freed, so ownership, the
    seat baseline and the known-window list keyed on it alone passed a
    recycled address to an unrelated window. Hyprland's stableId is never
    reused; a Hyprland without one gets the pid and the initial class,
    which a later window of the same process (a browser's second window)
    shares, so there the old weakness remains for one app's own windows.
    None for a record with no address (nothing focused)."""
    if not isinstance(client, dict) or not client.get("address"):
        return None
    address = str(client["address"]).lower()
    sid = client.get("stableId")
    if sid not in (None, ""):
        return f"{address}#{sid}"
    return f"{address}#{client.get('pid')}:{client.get('initialClass', client.get('class', ''))}"


def is_window_key(value: Any) -> bool:
    """Whether a stored value is a window_key, not a bare address an older
    hypruse wrote (which proves nothing about the window there now)."""
    return isinstance(value, str) and value.startswith("0x") and "#" in value


def send_shortcut(mods: str, key: str, address: str) -> None:
    """Send one key, with modifiers, to a window without focusing it.
    Hyprland moves keyboard focus to the window, sends the key and restores
    focus inside one event-loop step (Actions::pass), so the human's own
    keys cannot interleave. Only send to an XWayland window that is itself
    focused: between two XWayland windows Hyprland delivers to the focused
    one.

    `mods` is space-separated Hyprland modifier names, `key` one keysym
    name (or `code:N`), `address` a window address; anything else is
    refused before Hyprland is asked (see KEYSYM_NAME). Not echoed: on the
    typing path a key names a typed character."""
    _check_shortcut(mods, key, address)
    dispatch("sendshortcut", f"{mods}, {key}, address:{address}")


def set_prop(address: str, prop: str, value: str) -> None:
    """Set one of a window's properties at runtime: the `setprop`
    dispatcher, `hl.dsp.window.set_prop` under Lua (Hyprland 0.53 and later
    for the snake_case names). A value set this way outranks every window
    rule, and a config reload leaves it in place: a reload re-applies rule
    values and unsets nothing set here."""
    dispatch("setprop", f"address:{address}", prop, value)


# Keys for a window in the background go out as sendshortcut dispatches in
# one [[BATCH]] request per KEYS_PER_BATCH keys, not one request each (and,
# before the socket, one hyprctl process each). Hyprland runs a batch in
# order inside one event-loop step and answers every command, so each
# answer is the receipt for one key. 64 keeps that step short, since the
# human's own input waits behind it, and a request near 7 KB on the Lua
# path; computer-use-linux settled on the same size.
KEYS_PER_BATCH = 64
_BATCH_REPLY_SEP = "\n\n\n"  # Hyprland joins a batch's answers with it


class KeysUnconfirmed(HyprctlError):
    """send_shortcuts stopped before Hyprland confirmed every key. The first
    `confirmed` keys arrived, in order. With `unsure` 0, Hyprland refused
    the next key and every key after it in its batch, so none of the rest
    arrived; otherwise up to `unsure` keys after the confirmed ones may
    have. The message never names a key: keys spell out typed text."""

    def __init__(self, confirmed: int, unsure: int) -> None:
        self.confirmed, self.unsure = confirmed, unsure
        super().__init__(f"{confirmed} keys confirmed, {unsure} unconfirmed")


def _shortcut_command(prov: str, mods: str, key: str, address: str) -> str:
    if not address and prov != LUA:
        # Hyprland 0.56 splits `MODS, KEY,` with CVarList2, which keeps no
        # empty argument after the last comma, and refuses the two it gets
        raise ValueError("a hyprland.conf sendshortcut needs a window: Hyprland 0.56 "
                         "refuses one with none as invalid args")
    _check_shortcut(mods, key, address, focus=True)
    arg = f"{mods}, {key}, address:{address}" if address else f"{mods}, {key},"
    return "dispatch " + (
        lua_dispatch("sendshortcut", (arg,)) if prov == LUA else f"sendshortcut {arg}"
    )


def _key_answers(prov: str, chunk: list[tuple[str, str]], address: str) -> list[str] | None:
    """Hyprland's answer to each key of one batch, in order, or None when
    there is no answer to read (a timeout, a broken connection)."""
    spec = _batch_spec([_shortcut_command(prov, mods, key, address) for mods, key in chunk])
    try:
        out = _run("--batch", spec)
    except RequestRefused:
        raise  # hypruse sent nothing, so no key arrived; the message names no key
    except HyprctlError:  # its message holds the request, which names typed keys
        return None
    return [a.strip() for a in out.split(_BATCH_REPLY_SEP)] if out else []


def send_shortcuts(chords: list[tuple[str, str]], address: str) -> None:
    """Send keys, each (mods, key), to a window without focusing it: the
    batched send_shortcut, with its rules (only to an XWayland window that
    is itself focused). With no address, Hyprland moves no focus and hands
    each key to whatever surface has the keyboard; only a Lua session takes
    that, and on a hyprland.conf one it raises ValueError before sending
    anything. Either way the keys go
    past Hyprland's bind manager, so no compositor bind runs on them.
    Raises KeysUnconfirmed, saying how many keys arrived, as soon as
    Hyprland's answers stop being "ok", and sends nothing after that. Every
    chord is held to send_shortcut's grammar before the first batch goes,
    so a refused one leaves nothing half typed."""
    journal.refuse_if_dry("dispatch sendshortcut")
    for mods, key in chords:
        _check_shortcut(mods, key, address, focus=True)
    prov, retried, done = provider(), False, 0
    while done < len(chords):
        chunk = chords[done : done + KEYS_PER_BATCH]
        answers = _key_answers(prov, chunk, address)
        if answers is None:  # no receipt at all: any key of this batch may have landed
            raise KeysUnconfirmed(done, len(chunk))
        ok = next((i for i, a in enumerate(answers) if a != "ok"), len(answers))
        if ok == len(answers) == len(chunk):
            done += ok
            continue
        # one answer per key and no "ok" after the first refusal: the rest of
        # the batch was refused too, so nothing past the refusal arrived
        exact = len(answers) == len(chunk) and "ok" not in answers[ok:]
        if exact and ok == 0 and not retried and _provider_moved(prov):
            # every key was in the wrong language for a session that changed
            # config manager, and a wrong-language dispatch does nothing
            prov, retried = provider(), True
            continue
        raise KeysUnconfirmed(done + ok, 0 if exact else len(chunk) - ok)


def _typing_keyboard(kbs: list[dict[str, Any]]) -> dict[str, Any]:
    """The keyboard whose layout group counts: the main one, unless it is on
    its first layout and another keyboard is not. `main` is only the device
    the seat took last, and destroying a virtual keyboard (every wtype run,
    every lock restore) can hand that to a button device nobody switched,
    which would hide the human's second layout (see lock_state)."""
    main = next(k for k in kbs if k.get("main"))
    if int(main.get("active_layout_index") or 0):
        return main
    return next((k for k in kbs if int(k.get("active_layout_index") or 0)), main)


def active_layout() -> tuple[str, str, str]:
    """(layout, variant, options) of the keyboard the human types on
    (_typing_keyboard); ("us", "", "") if unknown."""
    with contextlib.suppress(Exception):
        kb = _typing_keyboard(query("devices")["keyboards"])
        layout = (kb.get("layout") or "us").split(",")[0]
        variant = (kb.get("variant") or "").split(",")[0]
        return layout, variant, kb.get("options") or ""
    return "us", "", ""


def lock_state() -> tuple[bool, bool, int] | None:
    """(Caps Lock, Num Lock, layout index) of the keyboard the human types
    on, for the focused app; None if unknown. Hyprland reports the locks
    as its Lock and Mod2 modifiers.

    Each keyboard keeps locks of its own, and `main` is only the one the
    seat took last. Destroying a virtual keyboard, as every wtype run and
    every lock restore does, makes the LAST keyboard in the list the
    seat's (CInputManager::destroyKeyboard), on a laptop a button device
    such as thinkpad-extra-buttons that never sees Caps Lock. So a lock is
    on when any keyboard has it on, which is how Hyprland merges them when
    it enters a surface (CSeatManager::setKeyboardFocus). The layout is
    main's, unless main is on the first one and another keyboard is not:
    a keyboard nobody switched stays on the first layout."""
    with contextlib.suppress(Exception):
        kbs = query("devices")["keyboards"]
        main = next(k for k in kbs if k.get("main"))
        groups = (int(k.get("active_layout_index") or 0) for k in [main, *kbs])
        return (any(k.get("capsLock") for k in kbs), any(k.get("numLock") for k in kbs),
                next((g for g in groups if g), 0))
    return None


def layout_group() -> tuple[int, int]:
    """(index, count) of the active layout of the keyboard the human types
    on (_typing_keyboard); (0, 1) if unknown. sendshortcut needs the first:
    Hyprland finds a key on the layout in use but delivers it with layout
    group 0, so on any other the app reads a different character."""
    with contextlib.suppress(Exception):
        kb = _typing_keyboard(query("devices")["keyboards"])
        count = len((kb.get("layout") or "us").split(","))
        return int(kb.get("active_layout_index") or 0), count
    return 0, 1


def keyword(name: str, *values: str) -> None:
    """Set a config keyword at runtime (`hyprctl keyword`, not a dispatcher):
    used for runtime windowrulev2/border rules. Answers 'ok' on success.
    Only the hyprlang manager has keywords; see border_rule()."""
    out = _run("keyword", name, *values)
    if out != "ok":
        raise HyprctlError(f"keyword {name} {' '.join(values)}: {out}")


# The matcher spelling changed across Hyprland versions (0.42+ dropped the
# colon: `tag NAME`, older is `tag:NAME`) and the field was renamed from the
# deprecated `windowrulev2 bordercolor` to `windowrule border_color` with a
# single 6-char color, so we try the current form first and fall back.
_BORDER_RULES = (
    "border_color {color}, tag {tag}",   # Hyprland 0.42+
    "border_color {color}, tag:{tag}",   # older
)


def border_rule(tag: str, color: str) -> None:
    """Install the runtime window rule that outlines a tagged window.

    A runtime rule is a config edit, and the two managers take config
    differently: hyprlang has `hyprctl keyword`, which the Lua manager
    refuses, and Lua has `hl.window_rule`, a table it registers and then
    re-applies to every open window. The rule is named on the Lua side so a
    restart reuses it instead of stacking a second copy. Session-scoped
    either way: a config reload drops it."""
    if provider() == LUA:
        eval_lua(
            f"hl.window_rule({{ name = {lua_str(tag)}, match = {{ tag = {lua_str(tag)} }}, "
            f"border_color = {lua_str(color)} }})"
        )
        return
    for rule in _BORDER_RULES:
        try:
            keyword("windowrule", rule.format(color=color, tag=tag))
            return  # first accepted form wins
        except HyprctlError:
            continue
    raise HyprctlError(f"no windowrule spelling this Hyprland accepts for tag {tag}")


def notify(message: str, ms: int = 4000, icon: int = -1, color: str = "0") -> None:
    """Show a Hyprland on-screen notification. Best-effort: a notify failure
    must never break the action that triggered it."""
    with contextlib.suppress(HyprctlError):
        _run("notify", str(icon), str(ms), color, message)


def cursor_pos() -> tuple[int, int]:
    pos = query("cursorpos")
    return int(pos["x"]), int(pos["y"])


def logical_rect(m: dict[str, Any]) -> tuple[int, int, int, int]:
    """A monitor's rect in global logical coordinates (the one space
    everything else in hypruse uses). hyprctl reports width/height as
    physical mode pixels, so the logical footprint is size/scale, with
    the axes swapped by 90/270-degree transforms (odd transform values).
    This is the single source of truth for monitor geometry."""
    scale = float(m.get("scale", 1.0)) or 1.0
    w, h = m["width"] / scale, m["height"] / scale
    if int(m.get("transform", 0)) % 2:
        w, h = h, w
    return int(m["x"]), int(m["y"]), round(w), round(h)


def contains(rect: tuple[int, int, int, int], x: float, y: float) -> bool:
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


def workspace_ref(ws: dict[str, Any] | None) -> int | str | None:
    """How hypruse names a workspace: its number when it has one, else its
    name ("special:vault", a named workspace). Hyprland 0.57 drops "id"
    from special and named workspaces everywhere a workspace object
    appears (hyprwm/Hyprland#16269), while 0.56 gives every workspace one.
    Both shapes name a workspace the same way in monitors, clients and the
    workspace list, so refs from one query compare equal across them.
    None for the empty slot a monitor reports when no special workspace
    is up (0.56: id 0 and name ""; 0.57: all empty strings)."""
    ws = ws or {}
    ref = ws["id"] if "id" in ws else ws.get("name")
    return ref or None


def visible_workspaces(monitors: list[dict[str, Any]]) -> set[Any]:
    """Refs (workspace_ref) of the workspaces shown on any monitor,
    INCLUDING a pulled-up special/scratchpad workspace (reported separately
    from activeWorkspace and drawn on top): a scratchpad password manager
    must not slip the coverage check."""
    visible: set[Any] = set()
    for m in monitors:
        for slot in ("activeWorkspace", "specialWorkspace"):
            ref = workspace_ref(m.get(slot))
            if ref is not None:
                visible.add(ref)
    return visible


def monitor_at(monitors: list[dict[str, Any]], x: float, y: float) -> dict[str, Any] | None:
    """The monitor whose logical rect contains (x, y), or None if the
    point is off every monitor."""
    return next((m for m in monitors if contains(logical_rect(m), x, y)), None)


# --- window selectors ---------------------------------------------------------

# Anything that takes a window address also takes a selector resolved at call
# time: a window's address is a heap pointer and dies with it, so a game that
# restarts, crashes or recreates its window has a new one, and agents spent
# whole loops re-finding it by class. One resolver for every tool, so each
# answers an ambiguous or missing window the same way.
SELECTOR_PREFIXES = ("class:", "title:", "pid:")


class WindowSelectError(ValueError):
    """A window address or selector that names no window, or several."""


def is_selector(window: Any) -> bool:
    """Whether `window` is a class:/title:/pid: selector, not an address."""
    return isinstance(window, str) and window.strip().lower().startswith(SELECTOR_PREFIXES)


def _brief(c: dict[str, Any]) -> str:
    ws = c.get("workspace") or {}
    ref = workspace_ref(ws) if isinstance(ws, dict) else ws
    return f"{c.get('address')} {c.get('class', '')} {json.dumps(c.get('title', ''))} ws {ref}"


def _similar(pattern: str, clients: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Windows whose class shares a word with a class pattern, for the
    'no match' answer: the window the agent wanted may now carry a
    slightly different class (a launcher stub, a renamed build)."""
    words = [w for w in re.split(r"[^a-z0-9]+", pattern.lower()) if len(w) >= 3]
    out = []
    for c in clients:
        cls = re.sub(r"[^a-z0-9]", "", str(c.get("class", "")).lower())
        if cls and any(w in cls or (len(cls) >= 3 and cls in w) for w in words):
            out.append(c)
    return out


def select_client(window: str, clients: list[dict[str, Any]]) -> dict[str, Any]:
    """The client a window address or selector names, among `clients`.

    An address matches exactly. `class:RE` and `title:RE` are a
    case-insensitive regex search, `pid:N` the process id. Exactly one
    match is the answer; several refuse with the candidates (address,
    class, title, workspace), so the agent picks one by address; none
    refuses and lists the windows of a similar class, if any."""
    sel = window.strip()
    if not is_selector(sel):
        hit = next((c for c in clients if c.get("address") == sel), None)
        if hit is None:
            raise WindowSelectError(
                f"window {sel!r} not found, call desktop() for current addresses "
                "(or pass class:REGEX, title:REGEX or pid:N, resolved when called)"
            )
        return hit
    kind, _, value = sel.partition(":")
    kind = kind.lower()
    if not value:
        raise WindowSelectError(f"empty selector {sel!r}: {kind}: needs a value")
    if kind == "pid":
        if not value.strip().isdigit():
            raise WindowSelectError(f"bad selector {sel!r}: pid: takes a number")
        matches = [c for c in clients if str(c.get("pid")) == value.strip()]
    else:
        try:
            rx = re.compile(value, re.IGNORECASE)
        except re.error as exc:
            raise WindowSelectError(f"bad selector {sel!r}: {exc}") from None
        matches = [c for c in clients
                   if c.get("mapped", True) and rx.search(str(c.get(kind, "")))]
    if len(matches) == 1:
        return matches[0]
    if matches:
        listed = "; ".join(_brief(c) for c in matches[:8])
        more = f" and {len(matches) - 8} more" if len(matches) > 8 else ""
        raise WindowSelectError(
            f"{sel!r} matches {len(matches)} windows, so it names none of them: {listed}{more}. "
            "Pass one address, or a narrower selector"
        )
    similar = _similar(value, clients) if kind == "class" else []
    if similar:
        listed = "; ".join(_brief(c) for c in similar[:8])
        raise WindowSelectError(f"no window matches {sel!r}; windows of a similar class: {listed}")
    raise WindowSelectError(f"no window matches {sel!r}; call desktop() for the current windows")


def _fullscreen_state(mode: Any) -> str | None:
    """What a client's `fullscreen` field says: "fullscreen", "maximized",
    or None. Hyprland reports an int since 0.42 (0 none, 1 maximized,
    2 fullscreen) and a bool before. The two states are reported apart
    because `hypr fullscreen` toggles real fullscreen: a maximized window
    read as fullscreen and "undone" that way went fullscreen instead."""
    if isinstance(mode, bool):
        return "fullscreen" if mode else None
    if not isinstance(mode, int):
        return None
    if mode >= 2:
        return "fullscreen"
    return "maximized" if mode == 1 else None


def _window(c: dict[str, Any], monitor_names: dict[Any, str] | None = None) -> dict[str, Any]:
    """Trim a hyprctl client to what a model needs to reason and act. The
    flags appear only where they apply, so an ordinary window costs its
    monitor and stable id and nothing more."""
    win: dict[str, Any] = {
        "address": c["address"],
        "workspace": workspace_ref(c.get("workspace")),
        "class": c.get("class", ""),
        "title": c.get("title", ""),
        "at": c.get("at"),
        "size": c.get("size"),
        "floating": c.get("floating", False),
        "pid": c.get("pid"),
    }
    monitor = (monitor_names or {}).get(c.get("monitor"))
    if monitor is not None:
        win["monitor"] = monitor
    if c.get("stableId"):
        # Hyprland's id for this window for the whole session; an address is
        # a heap pointer that a later window can reuse (#11)
        win["stable_id"] = str(c["stableId"])
    state = _fullscreen_state(c.get("fullscreen"))
    if state is not None:
        win[state] = True
    if c.get("hidden"):
        win["hidden"] = True
    # not drawn where it sits: an inactive tab of a group (Hyprland 0.56+;
    # older releases set `hidden`), or a window behind a fullscreen one. A
    # window on a workspace no monitor shows still reads visible, so this
    # never means "off screen"; the workspace's `visible` says that.
    if c.get("visible") is False:
        win["visible"] = False
    for flag in ("pinned", "xwayland"):
        if c.get(flag):
            win[flag] = True
    if c.get("grouped"):
        win["grouped"] = list(c["grouped"])  # every tab of its group, itself included
    if c.get("tags"):
        win["tags"] = list(c["tags"])
    return win


def _monitor(m: dict[str, Any]) -> dict[str, Any]:
    """Trim a hyprctl monitor to a model view, geometry in the same global
    logical space as window `at`/`size` (see logical_rect: hyprctl's raw
    width/height are physical mode pixels)."""
    x, y, w, h = logical_rect(m)
    out: dict[str, Any] = {
        "name": m["name"],
        "geometry": [x, y, w, h],
        "scale": m.get("scale", 1.0),
        "focused": m.get("focused", False),
        "active_workspace": workspace_ref(m.get("activeWorkspace")),
    }
    if int(m.get("transform", 0)):
        out["transform"] = int(m["transform"])
    if m.get("dpmsStatus") is False:  # asleep: captures of it hang, input wakes it
        out["dpms"] = "off"
    return out


# layer-shell surfaces are not windows: launchers, bars, and notification
# daemons live here, invisible to `clients`. Namespaces are app-chosen
# strings, so classification is a prefix heuristic that degrades to
# 'unknown' rather than mislabeling.

# stacking order, lowest first; also the ordering key for resolving which
# of several overlapping surfaces actually receives input
LAYER_LEVELS = ("background", "bottom", "top", "overlay")

# NOTE on `lock`: a MODERN lock screen (hyprlock, swaylock >= 1.7) is an
# ext-session-lock-v1 client, not a layer-shell client, so it never
# appears here at all and this kind cannot match it. Detecting a locked
# session is trust.session_locked()'s job. The kind is kept because older
# lockers did draw with layer-shell, and because a surface that names
# itself 'lockscreen' should not be mistaken for an ordinary overlay.
#
# `auth` is a polkit prompt drawn as a layer rather than a window, which a
# shell-integrated agent does, so the window class interlock
# (trust._AUTH_CLASSES) never sees it. Shells put their own name first
# (omarchy-polkit, quickshell:polkit in end-4's dots, dms:polkit-auth-surface in
# dux-shell, formerly DankMaterialShell), so "polkit" is matched anywhere in
# the namespace, before any other kind.
#
# The omarchy-* names are Omarchy 4's Quickshell surfaces (omacom/omarchy
# shell/plugins): its menu, pickers, bar popups, reminders and network
# panels grab the keyboard over the whole screen, which is a launcher's
# shape. Its lock preview grabs the keyboard too but takes no password,
# and a click dismisses it, so it is its own kind rather than a lock: the
# real lock is a session lock, which trust.session_locked() detects.
#
# The Quickshell-era shells (end-4's quickshell:*, dux-shell's dms:*,
# caelestia-*, noctalia-*) are listed by exact namespace, each checked in the
# shell's source (tests/fixtures/shell-layers.json has file and line). The rule
# for a grabbing kind: the shell creates the surface on open and destroys it
# on close, and Hyprland 0.57+ lists mapped layers only. A surface that stays
# mapped (caelestia-drawers holds Caelestia's bar AND its launcher; dms:bar)
# is never a grabbing kind, or every keystroke on that shell would be refused.
#
# The noctalia-* names are Noctalia 5.3's (src/shell, src/capture,
# src/idle). A panel it opens and closes (the app launcher, the control
# center, its polkit prompt) is a `noctalia-panel` layer, or a
# `noctalia-attached-panel` beside the bar, that takes the keyboard
# exclusively; on Hyprland it uses the compositor's focus-grab protocol, not
# the `noctalia-panel-click-shield` it lays over the screen elsewhere
# (PanelManager::activateClickShield returns early). The layer list cannot
# tell its polkit prompt from its launcher, so both panel names read as
# `panel`: a keyboard grab that may be a credential prompt. A persistent
# panel (a plugin's `persistent = true`), which stays open beside the apps
# and takes the keyboard only on demand, shares the name and reads the same.
# The shield, the overview launcher, the window switcher, the screenshot
# region, the color picker and the annotation overlay are launchers. Its
# desktop-widget editors take the keyboard on demand (`editor`, noted
# only). Its bar, dock, notifications, OSD, screen and hot corners, desktop
# widgets, backdrop and idle dimming take no keyboard. Its lock is a
# session lock.
_AUTH_MARK = "polkit"

# Namespaces whose name says nothing about what they hold. Noctalia draws
# every floating panel, its polkit prompt included, on one of these two, so
# an open one is treated as a possible credential prompt ("panel"); dux-shell's
# Wi-Fi password modal is a credential prompt outright.
_EXACT_KINDS = {
    "noctalia-panel": "panel",
    "noctalia-attached-panel": "panel",
    "dms:wifi-password": "auth",
}

_LAYER_KINDS = (
    (
        "launcher",
        (
            "wofi", "rofi", "fuzzel", "tofi", "anyrun", "walker", "launcher",
            "omarchy-menu", "omarchy-clipboard", "omarchy-emojis",
            "omarchy-image-selector", "omarchy-keyboard-panel", "omarchy-reminders",
            "omarchy-network-qr", "omarchy-network-speedtest", "omarchy-disk-speedtest",
            "omarchy-speed-test", "omarchy-shutdown", "omarchy-dock-apps",
            "omarchy-fingerprint",
            # end-4 dots-hyprland (illogical-impulse and waffle)
            "quickshell:overview", "quickshell:session", "quickshell:sidebarleft",
            "quickshell:sidebarright", "quickshell:wallpaperselector",
            "quickshell:regionselector", "quickshell:actioncenter",
            "quickshell:wtaskview", "quickshell:wstartmenu",
            "quickshell:wnotificationcenter",
            # dux-shell (formerly DankMaterialShell): modals and the popout host
            "dms:spotlight", "dms:popout", "dms:power-menu", "dms:clipboard",
            "dms:workspace-overview", "dms:slideout", "dms:dock-folder-menu",
            "dms:break-reminder", "dms:fade-to-lock", "dms:fade-to-dpms",
            "dms:annotate", "dms:screenshot-markup", "dms:bar-editor",
            "dms:desktop-widget-editor", "dms:lock-demo", "dms:profile-picker",
            "dms:mux", "dms:qr-generator", "dms:switch-user-modal",
            "dms:network-info", "dms:bluetooth-pairing", "dms:keybinds",
            "dms:power-profiles", "dms:color-picker", "dms:filebrowser",
            "dms:input-modal", "dms:confirm-modal", "dms:notification-center-modal",
            "dms:wifi-qrcode", "dms:icc-profile-info", "dms:modal",
            # Caelestia
            "caelestia-area-picker",
            # Noctalia: the two panel names themselves are exact kinds above;
            # these prefixes catch the click shield laid over the screen
            "noctalia-panel", "noctalia-attached-panel",
            "noctalia-overview-launcher", "noctalia-window-switcher",
            "noctalia-screenshot-region", "noctalia-annotate", "noctalia-color-picker",
        ),
    ),
    ("editor", ("noctalia-desktop-widgets-editor", "noctalia-lockscreen-widgets-editor")),
    (
        "bar",
        (
            "waybar", "hyprpanel", "ags-", "bar", "omarchy-bar", "omarchy-dock",
            "quickshell:bar", "dms:bar", "dms:dankisland", "dms:dock", "noctalia-bar",
            "noctalia-dock",
        ),
    ),
    (
        "notifications",
        (
            "mako", "dunst", "swaync", "notification", "omarchy-notifications",
            "quickshell:notificationpopup", "dms:notification-popup", "noctalia-notification",
            "noctalia-osd",
        ),
    ),
    ("decoration", ("noctalia-screen-corner", "hot_corner_", "noctalia-desktop-widget-",
                    "noctalia-backdrop", "noctalia-idle-grace")),
    ("lock-preview", ("omarchy-lock-preview",)),
    ("lock", ("hyprlock", "swaylock", "lockscreen")),
    ("osk", ("wvkbd", "squeekboard", "osk", "quickshell:osk")),
)


def layer_kind(namespace: str) -> str:
    ns = namespace.lower()
    if _AUTH_MARK in ns:
        return "auth"
    exact = _EXACT_KINDS.get(ns)
    if exact is not None:
        return exact
    for kind, prefixes in _LAYER_KINDS:
        if any(ns.startswith(p) for p in prefixes):
            return kind
    return "unknown"


# layer kinds that take the seat over from the windows beneath them.
# These do NOT all grab the keyboard: a launcher (and a legacy layer-shell
# lock screen) does, while an on-screen keyboard SENDS keys rather than
# eating them. What they share is that each one receives, or swallows, the
# POINTER input aimed at whatever its surface covers, and each is a seat
# takeover a running `sequence` must notice. Bars and notification popups
# are surfaces too, but not a takeover.
FOCUS_STEALING_KINDS = frozenset({"auth", "launcher", "lock", "lock-preview", "osk", "panel"})

# the subset that actually holds a keyboard grab, so synthetic keys reach
# the layer no matter which window was focused
KEYBOARD_GRABBING_KINDS = frozenset({"auth", "launcher", "lock", "lock-preview", "panel"})

# kinds the auth guard treats as a credential prompt: a "panel" may be one
AUTH_LIKE_KINDS = frozenset({"auth", "panel"})

# the kinds known to take no keyboard: any other layer mapped (an unknown
# one, a widget editor) may hold it, since Hyprland gives the keyboard to a layer
# that asks for it on map, at any level, and its layer list does not say
# which one has it
KEYBOARD_QUIET_KINDS = frozenset({"bar", "notifications", "decoration", "osk"})


def parse_layers(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten `hyprctl layers -j` (monitor -> level -> surfaces) into a
    model view. The background level (wallpaper daemons) is dropped as
    noise; geometry is already global logical, the same space as window
    `at`/`size`.

    A surface listed here is one Hyprland TRACKS, which is weaker than
    visible: up to 0.56 weaker even than mapped, since the compositor
    appends a layer surface to the monitor's list when the client creates
    it and drops it only when the client destroys it, so one that never
    mapped, or that unmapped and stayed alive, is reported exactly like a
    live launcher. 0.57 lists only mapped surfaces (hyprwm/Hyprland#15937),
    and a mapped one can still be fully transparent. The dump carries no
    visibility flag, so nothing downstream may read a namespace's presence
    as 'that overlay is up'; only a frame answers that."""
    out: list[dict[str, Any]] = []
    for monitor, entry in (raw or {}).items():
        for level_id, surfaces in (entry.get("levels") or {}).items():
            level = int(level_id)
            if level == 0 or not surfaces:
                continue
            for s in surfaces:
                ns = s.get("namespace", "")
                out.append(
                    {
                        "namespace": ns,
                        "kind": layer_kind(ns),
                        "level": LAYER_LEVELS[level] if level < 4 else str(level),
                        "monitor": monitor,
                        "geometry": [s.get("x"), s.get("y"), s.get("w"), s.get("h")],
                    }
                )
    return out


def _workspace_order(w: dict[str, Any]) -> tuple[bool, int, str]:
    """Numbered workspaces first, by number; then named and special ones
    by name (Hyprland 0.57 gives those no number to sort on)."""
    ref = workspace_ref(w)
    return (not isinstance(ref, int), ref if isinstance(ref, int) else 0, str(ref))


def snapshot_from(
    monitors: list[dict[str, Any]],
    workspaces: list[dict[str, Any]],
    clients: list[dict[str, Any]],
    active_window: dict[str, Any] | None,
    cursor: tuple[int, int] | None,
    layers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure assembly of the desktop state, separated from IPC for testability."""
    visible = visible_workspaces(monitors)
    monitor_names = {m["id"]: m["name"] for m in monitors if "id" in m}
    snap = {
        "monitors": [_monitor(m) for m in monitors],
        "workspaces": [
            {
                "id": workspace_ref(w),
                "name": w.get("name", ""),
                "monitor": w.get("monitor", ""),
                "windows": w.get("windows", 0),
                "visible": workspace_ref(w) in visible,
            }
            for w in sorted(workspaces, key=_workspace_order)
        ],
        "windows": [_window(c, monitor_names) for c in clients if c.get("mapped", True)],
        "active_window": (active_window or {}).get("address"),
        "cursor": list(cursor) if cursor else None,
    }
    surfaces = parse_layers(layers or {})
    if surfaces:  # token-lean: absent when there is nothing but wallpaper
        snap["layers"] = surfaces
    return snap


def snapshot() -> dict[str, Any]:
    """Compact, token-lean view of the whole desktop, from one batched
    hyprctl call (~4x faster than separate queries)."""
    monitors, workspaces, clients, active, cursor, layers = batch_query(
        ["monitors", "workspaces", "clients", "activewindow", "cursorpos", "layers"]
    )
    cur = (int(cursor["x"]), int(cursor["y"])) if cursor else None
    return snapshot_from(monitors, workspaces, clients, active or None, cur, layers)


# X11 modifier bits as Hyprland reports them in `binds` modmask
_MOD_BITS = (
    (64, "SUPER"),
    (4, "CTRL"),
    (1, "SHIFT"),
    (8, "ALT"),
    (2, "CAPS"),
    (16, "MOD2"),
    (32, "MOD3"),
    (128, "MOD5"),
)


def modmask_to_names(mask: int) -> list[str]:
    return [name for bit, name in _MOD_BITS if mask & bit]


# A Lua config binds a Lua value rather than a named dispatcher: an hl.dsp
# dispatcher (`hl.dsp.window.close()`) or a function. Hyprland 0.56 reports
# every one as the pseudo-dispatcher `__lua`; 0.57 reports the value as Lua
# prints it, `HL.Dispatcher(close)` for a dispatcher (its leaf name only, not
# its arguments) and `function: 0x...` for a function (hyprwm/Hyprland#15722).
# Either way `arg` is the bind's index in the compositor's Lua registry,
# which only run_lua_bind uses: parse_binds shows the dispatcher's name, never
# the index, which means nothing outside the compositor.
_LUA_HANDLER = "__lua"
_LUA_DISPATCHER = re.compile(r"HL\.Dispatcher\((.*)\)")
_LUA_FUNCTION = re.compile(r"function: (?:builtin: )?0x[0-9a-fA-F]+")
LUA_BIND = "lua"


def lua_bind_kind(handler: str) -> tuple[bool, str]:
    """(is this a Lua bind, the hl.dsp dispatcher's name when it names one)."""
    if handler == _LUA_HANDLER or _LUA_FUNCTION.fullmatch(handler):
        return True, ""
    m = _LUA_DISPATCHER.fullmatch(handler)
    if m:
        return True, "" if m.group(1) == "INVALID" else m.group(1)
    return False, ""


# A bind on a device that is not the keyboard. `mouse` is the hyprlang
# manager's own flag; a 0.56 Lua config never sets it and 0.57 sets it for
# button binds, so the key name has to be read too. Prefixes, not bare
# words: `mouse_up`/`mouse_down` are the scroll binds, and those DO carry a
# real dispatcher, so they stay listed and use_bind still runs them.
_UNPRESSABLE_KEYS = ("mouse:", "switch:")


def parse_binds(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim hyprctl's bind records to what an agent can actually use.

    Pointer-button and lid/switch binds are dropped (nothing here can
    reproduce them); keycode-only binds keep a code: marker so they are at
    least visible; a Lua bind's action reads `lua`, with the hl.dsp
    dispatcher's name when it is one, and no arg; a bind that runs when its
    keys are let go carries `release`.
    """
    out: list[dict[str, Any]] = []
    for b in raw:
        combo = _bind_combo(b)
        if combo is None:
            continue
        action = b.get("dispatcher", "")
        entry: dict[str, Any] = {"combo": combo}
        is_lua, name = lua_bind_kind(action)
        if is_lua:
            entry["action"] = LUA_BIND
            if name:
                entry["dispatcher"] = name
        else:
            entry["action"] = action
            entry["arg"] = b.get("arg", "")
        if b.get("description"):
            entry["description"] = b["description"]
        if b.get("submap"):
            entry["submap"] = b["submap"]
        if b.get("release"):
            entry["release"] = True
        out.append(entry)
    return out


def _bind_combo(b: dict[str, Any]) -> str | None:
    """A raw bind record's combo, or None for one nothing here can press."""
    if b.get("mouse"):
        return None
    key = b.get("key") or ""
    if not key and b.get("keycode"):
        key = f"code:{b['keycode']}"
    if not key or key.startswith(_UNPRESSABLE_KEYS):
        return None
    return "+".join([*modmask_to_names(int(b.get("modmask", 0))), key])


def binds() -> list[dict[str, Any]]:
    return parse_binds(query("binds"))


# run_lua_bind's guard against a reload. A reload builds a fresh Lua state
# (reinitLuaState, in 0.56 and 0.57 alike), which renumbers every bind's
# registry index and drops every global, so a token global set in the same
# request that reads the binds still being there proves the index read is
# the one about to be called. The token is in the global's NAME, so two
# callers at once (the MCP server and a shell verb) never clear each other's.
# Lua code holds no `;`, which a batch splits on.
_LUA_PROBE = "__hypruse_bind_probe_"
_LUA_BIND_STALE = "hypruse: the Lua config was reloaded while use_bind ran"
_LUA_BIND_CHANGED = "hypruse: the bind changed while use_bind ran"
_LUA_BIND_FAILED = "the bind reported a failure"


class LuaBindMoved(HyprctlError):
    """The bind's registry index no longer holds what `binds` reported: the
    config was reloaded, or the bind replaced, between the read and the call.
    Nothing ran."""


def run_lua_bind(combo: str, expect: str | None = None) -> tuple[str, str]:
    """Run the Lua bind on `combo`, as pressing it would: `hl.dispatch` on
    the value the bind holds, read from the registry index `binds` reports.

    Hyprland has no IPC to fire a bind, and a Lua bind's action lives only in
    the compositor's interpreter, so this is the one way in. The index is
    resolved in the same request that plants a token (a batch runs as one
    step of the compositor's loop), and the call checks the token first: a
    reload in between, which would put another bind's function at that
    index, refuses instead. A 0.57 function bind is also checked by
    identity, its printed address against the one `binds` reported.
    `expect` is the hl.dsp dispatcher name the caller read earlier ('' for a
    function bind): a bind of another kind on the combo now refuses too.

    What this cannot catch: a dispatcher bind (and every 0.56 bind) is
    checked by type only, so if Lua code unbinds it and refs another
    function in the milliseconds between the two requests, without a
    reload, the registry reuses the slot and that function runs. Hyprland
    exposes no identity for a dispatcher's function to check against.

    Returns (the handler as `binds` reported it, warnings the compositor
    printed: a bind whose dispatcher warned, e.g. a window not found, still
    ran, so it is not a failure to retry)."""
    journal.refuse_if_dry(f"use_bind {combo}")
    probe = _LUA_PROBE + secrets.token_hex(8)
    try:
        out = _run("--batch", f"eval {probe} = true ; j/binds")
    except HyprctlError as exc:
        raise HyprctlError(f"use_bind {combo}: {_reply_error(exc)}") from None
    reply, _, rest = out.partition("\n")
    if reply.strip() != "ok":
        raise HyprctlError(f"use_bind {combo}: hyprctl eval: {reply.strip()}")
    try:
        try:
            raw = json.JSONDecoder().raw_decode(rest.lstrip())[0]
        except json.JSONDecodeError as exc:
            raise HyprctlError(
                f"use_bind {combo}: unparseable binds reply {rest[:120]!r}") from exc
        target = _norm_combo(combo)
        record = next(
            (b for b in raw if isinstance(b, dict) and _norm_combo(_bind_combo(b) or "") == target),
            None,
        )
        if record is None:
            raise HyprctlError(f"use_bind {combo}: the bind is gone")
        handler, ref = str(record.get("dispatcher", "")), str(record.get("arg", ""))
        is_lua, name = lua_bind_kind(handler)
        if not is_lua or not ref.isdigit():
            raise HyprctlError(f"use_bind {combo}: not a Lua bind any more ({handler} {ref})")
        if expect is not None and name != expect:
            raise LuaBindMoved(f"use_bind {combo}: {_LUA_BIND_CHANGED}")
    except HyprctlError:
        with contextlib.suppress(HyprctlError):
            _run("eval", f"{probe} = nil")
        raise
    same = f" or tostring(f) ~= {lua_str(handler)}" if _LUA_FUNCTION.fullmatch(handler) else ""
    # error(..., 0) and the pcall keep position prefixes off the messages:
    # Lua names an eval's chunk by its source, so a prefix would carry this
    # whole snippet, guard messages included, into every failure. A bind
    # function's own `{ ok = false, error = ... }`, which a key press would
    # read as a failure, fails here too.
    code = (
        f"if {probe} ~= true then error({lua_str(_LUA_BIND_STALE)}, 0) end "
        f"{probe} = nil "
        f"local f = debug.getregistry()[{int(ref)}] "
        f'if type(f) ~= "function"{same} then error({lua_str(_LUA_BIND_CHANGED)}, 0) end '
        "local ok, r = pcall(hl.dispatch, f) "
        "if not ok then error(tostring(r), 0) end "
        'if type(r) == "table" and rawget(r, "ok") == false then '
        f"error(tostring(rawget(r, \"error\") or {lua_str(_LUA_BIND_FAILED)}), 0) end"
    )
    try:
        out = _run("eval", code)
    except HyprctlError as exc:  # the bind's own failure, or one of the guards above
        # a C function's position reads `=[C]:-1:`, which says nothing
        detail = _reply_error(exc).removeprefix("=[C]:-1: ")
        if detail.startswith((_LUA_BIND_STALE, _LUA_BIND_CHANGED)):
            raise LuaBindMoved(f"use_bind {combo}: {detail}") from None
        raise HyprctlError(f"use_bind {combo}: {detail}") from None
    if out == "ok":
        return handler, ""
    # eval answers `ok` only with no issue at all; a dispatcher's warning
    # (WARNING/INFO level) comes back instead, and the bind did run
    lines = [ln.strip().replace("=[C]:-1: ", "") for ln in out.splitlines() if ln.strip()]
    if lines and all(ln.startswith(("warning:", "info:")) for ln in lines):
        return handler, "; ".join(lines)
    raise HyprctlError(f"use_bind {combo}: {out}")


def _reply_error(exc: HyprctlError) -> str:
    """The compositor's own words from a failed request, without the
    request (`hyprctl eval <the whole snippet>: error: ...`)."""
    return str(exc).split(": error: ", 1)[-1]


def _norm_combo(combo: str) -> str:
    return combo.upper().replace(" ", "")


def find_bind(combo: str) -> dict[str, Any] | None:
    """The first bind on `combo`, with `hold` set when the combo is a hold:
    one bind for its keys going down and another, in the same submap, for
    their coming up. The two actions belong together (start and stop), and
    nothing here can run one and later the other as a held key does."""
    target = _norm_combo(combo)
    on = [b for b in binds() if _norm_combo(b["combo"]) == target]
    if not on:
        return None
    halves: dict[str, set[bool]] = {}
    for b in on:
        halves.setdefault(b.get("submap", ""), set()).add(bool(b.get("release")))
    if any(len(h) == 2 for h in halves.values()):
        return {**on[0], "hold": True}
    return on[0]
