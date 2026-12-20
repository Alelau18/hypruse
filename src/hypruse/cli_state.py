"""What a CLI verb remembers between calls.

The MCP server is one long-lived process, so the marks numbering, the
screenshot ids, the `launched` confinement set and the strict-mode seat
baseline can live in module globals. A CLI verb is a fresh process per call, and without this
file three things break: `click_ui --mark N` has no numbering to resolve
against, `HYPRUSE_CONFINE=launched` refuses every action after the launch
(the owned-set is empty again), and HYPRUSE_STRICT never fires (the seat
guard is a no-op until something remembered a seat), which is the one that
fails OPEN and is why this module exists.

The state is keyed by the compositor instance, one file each: window
addresses are heap pointers inside one Hyprland process, so anything
remembered under another instance is never read, and a verb against
another instance never overwrites this one's file. Losing the file is
safe in the other direction too: every consumer degrades to "nothing
remembered", which is more refusal, not less.

Verbs overlap (a background `wait_for` beside a `launch`), so a save is a
merge under a lock, not a rewrite: each process writes back only what it
changed since it restored, and the owned-set is a union.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from hypruse import hyprctl, shots, trust

STATE_VERSION = 1

_flags: dict[str, Any] = {}  # small per-instance facts (was the border rule installed)
_restored: dict[str, Any] = {}  # what restore() loaded, to tell our changes from the file's


def _dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    d = Path(base) / "hypruse"
    d.mkdir(parents=True, exist_ok=True)
    return d


def path() -> Path:
    """One file per compositor instance. A single shared file was rewritten
    by whichever instance's verb ran last (load() discards another
    instance's state), so two Hyprland sessions under one user (a nested
    test compositor beside the desktop) wiped each other's marks, owned
    windows and seat baseline."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", _instance()).strip(".") or "none"
    return _dir() / f"cli-state-{name}.json"


def _instance() -> str:
    return os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")


def load() -> dict[str, Any]:
    """The stored state, or {} when there is none, it is unreadable, it was
    written by another version, or it belongs to another compositor."""
    try:
        raw = json.loads(path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("v") != STATE_VERSION:
        return {}
    if raw.get("instance") != _instance():
        return {}
    return raw


def _plain(value: Any) -> Any:
    """Through JSON and back, so a tuple and its list read as equal."""
    return json.loads(json.dumps(value, default=str))


def restore() -> None:
    """Load the remembered state into the modules that consume it."""
    from hypruse import server

    global _flags, _restored
    state = load()
    remembered = state.get("trust")
    remembered = dict(remembered) if isinstance(remembered, dict) else {}
    # every consumer, not only `launched` confinement: launch placement
    # reads the owned-set too
    global _closed
    before = remembered.get("owned")
    remembered["owned"] = _prune_owned(before)
    _closed = set(before if isinstance(before, list) else []) - set(remembered["owned"])
    trust.restore_state(remembered)
    server.restore_marks(state.get("marks"))
    # a shot id is handed out under the file's lock, so two verbs capturing
    # at once never give the same id to two images
    shots.restore_state(state.get("shots"), allocate=_allocate_shot)
    flags = state.get("flags")
    _flags = dict(flags) if isinstance(flags, dict) else {}
    _restored = {
        "trust": _plain(trust.export_state()),
        "marks": _plain(server.marks_state()),
        "flags": _plain(_flags),
    }


def _allocate_shot() -> int:
    """The next shot number, counted in the state file under its lock. A
    verb's own counter would start where the file stood when it began, so
    two screenshots taken in parallel would both be s7, and a click from
    one would map through the other's transform."""
    target = path()
    with open(target.with_suffix(".lock"), "w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        state = load() or {"v": STATE_VERSION, "instance": _instance()}
        held = state.get("shots") if isinstance(state.get("shots"), dict) else {}
        try:
            n = int(held.get("next") or 0) + 1
        except (TypeError, ValueError):
            n = 1
        state["shots"] = {**held, "next": n}
        state["updated"] = time.time()
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(target)
    return n


def _merge_shots(current: Any, mine: dict[str, Any]) -> dict[str, Any]:
    """The file's shots with this process's on top: every id is unique
    (_allocate_shot), so the union loses nothing; the newest CLI_KEEP stay."""
    cur = current if isinstance(current, dict) else {}
    items = dict(cur.get("items") or {}) if isinstance(cur.get("items"), dict) else {}
    items.update(mine.get("items") or {})
    newest = sorted(items, key=lambda k: int(k.lstrip("s")) if k.lstrip("s").isdigit() else 0)
    items = {k: items[k] for k in newest[-shots.CLI_KEEP:]}
    try:
        nxt = max(int(cur.get("next") or 0), int(mine.get("next") or 0))
    except (TypeError, ValueError):
        nxt = int(mine.get("next") or 0)
    return {"next": nxt, "items": items}


_closed: set[Any] = set()  # owned windows the last restore found gone; the merge drops them


def _prune_owned(owned: Any) -> list[str]:
    """The owned windows still open. Entries are hyprctl.window_key values,
    which a later window at the same address does not match, so a dead one
    cannot be inherited; dropping them keeps the file from growing for the
    compositor's lifetime. An unreadable window list leaves the set alone:
    the action about to run will fail on the same IPC anyway."""
    if not isinstance(owned, list) or not owned:
        return []
    with contextlib.suppress(Exception):
        live = {hyprctl.window_key(c) for c in hyprctl.query("clients")}
        return sorted(a for a in owned if a in live)
    return list(owned)


def flag(name: str) -> Any:
    return _flags.get(name)


def set_flag(name: str, value: Any) -> None:
    _flags[name] = value


def _merge(current: dict[str, Any], mine: dict[str, Any]) -> dict[str, Any]:
    """What goes on disk: the file's view, with this process's changes on
    top. A field this process did not touch keeps whatever a concurrent
    verb wrote meanwhile; the owned-set is a union, since a launch in
    another process is as much ours as one here."""
    cur_trust = current.get("trust") if isinstance(current.get("trust"), dict) else {}
    my_trust, old_trust = mine["trust"], _restored.get("trust", {})
    # a bare address an older hypruse wrote proves nothing and is dropped,
    # here as on restore: the union would otherwise carry it forever
    owned = {a for a in cur_trust.get("owned") or []
             if hyprctl.is_window_key(a) and a not in _closed} | set(my_trust["owned"])
    seat = my_trust["seat"] if my_trust["seat"] != old_trust.get("seat") else (
        cur_trust.get("seat") or my_trust["seat"]
    )
    notify_ts = max(trust.clamp_notify_ts(cur_trust.get("notify_ts")), float(my_trust["notify_ts"]))
    # this process's launches when it launched or stopped something, else
    # the file's, as for the seat: a stop's clearing must not be undone
    launches = my_trust["launches"] if my_trust["launches"] != old_trust.get("launches") else (
        cur_trust.get("launches") or my_trust["launches"])
    marks = mine["marks"] if mine["marks"] != _restored.get("marks") else (
        current.get("marks") or mine["marks"]
    )
    flags = dict(current.get("flags") or {}) if isinstance(current.get("flags"), dict) else {}
    # only the flags this process changed: a long wait_for must not write
    # back a flag or a window list another verb has since updated
    old_flags = _restored.get("flags") or {}
    changed = {k: v for k, v in mine["flags"].items() if k not in old_flags or old_flags[k] != v}
    # the windows the agent has seen: a union, like the owned-set, so two
    # verbs that each refreshed it do not drop each other's windows
    known = changed.get("known_clients")
    if isinstance(known, list) and isinstance(flags.get("known_clients"), list):
        changed["known_clients"] = sorted(
            {a for a in flags["known_clients"] if hyprctl.is_window_key(a)} | set(known))
    flags.update(changed)
    return {
        "trust": {"owned": sorted(owned), "seat": seat, "notify_ts": notify_ts,
                  "launches": launches},
        "marks": marks,
        "flags": flags,
        "shots": _merge_shots(current.get("shots"), mine.get("shots") or {}),
    }


def save() -> None:
    """Write the current state atomically, merged with whatever another verb
    saved meanwhile. Best effort: this file is a convenience across calls,
    and a verb that acted must not report failure over it; the next call
    simply remembers less."""
    from hypruse import server

    mine = {
        "trust": _plain(trust.export_state()),
        "marks": _plain(server.marks_state()),
        "flags": _plain(_flags),
        "shots": _plain(shots.export_state()),
    }
    target = path()
    with (
        contextlib.suppress(OSError, TypeError, ValueError),
        open(target.with_suffix(".lock"), "w") as guard,
    ):
        fcntl.flock(guard, fcntl.LOCK_EX)
        merged = _merge(load(), mine)
        payload = {
            "v": STATE_VERSION,
            "instance": _instance(),
            "updated": time.time(),
            **merged,
        }
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(target)
