"""launch() behaviour around single-instance apps and slow startups.

Regression source: real test session 2026-07-16, `google-chrome
--profile-picker` with workspace=2 opened its window from the existing
Chrome process on workspace 5, and the old 3s detection window missed it
entirely.
"""

import itertools
import json

import pytest

from hypruse import server


class FakeHyprctl:
    def __init__(self, snapshots):
        self._snapshots = snapshots  # list of client lists, consumed per query
        self.dispatched = []

    def query(self, cmd):
        assert cmd == "clients"
        return self._snapshots[0] if len(self._snapshots) == 1 else self._snapshots.pop(0)

    def dispatch(self, *args):
        self.dispatched.append(args)


EXISTING = {"address": "0xa", "class": "kitty", "title": "~", "workspace": {"id": 5, "name": "5"}}
CHROME = {
    "address": "0xb",
    "class": "google-chrome",
    "title": "profile picker",
    "workspace": {"id": 5, "name": "5"},
}


class NoSocket:
    def __init__(self):
        raise server.events.EventError("no socket in tests")


class FakeStream:
    """Event-socket double: yields one openwindow event."""

    def __init__(self, payload):
        self._payload = payload

    def wait_for(self, names, matcher, timeout):
        assert "openwindow" in names
        return ("openwindow", self._payload) if self._payload else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(server.time, "sleep", lambda s: None)


def _patch(monkeypatch, fake, stream="none"):
    monkeypatch.setattr(server.hyprctl, "query", fake.query)
    monkeypatch.setattr(server.hyprctl, "dispatch", fake.dispatch)
    if stream == "none":
        monkeypatch.setattr(server.events, "EventStream", NoSocket)
    else:
        monkeypatch.setattr(server.events, "EventStream", lambda: stream)


def test_launch_moves_single_instance_window(monkeypatch, no_sleep):
    fake = FakeHyprctl([[EXISTING], [EXISTING], [EXISTING, CHROME]])
    _patch(monkeypatch, fake)
    out = server.launch("google-chrome", workspace="2")
    assert out["address"] == "0xb"
    assert out["workspace"] == "2"
    assert "moved" in out["note"]
    assert ("movetoworkspacesilent", "2,address:0xb") in fake.dispatched


def test_launch_no_move_when_rule_worked(monkeypatch, no_sleep):
    landed_right = dict(CHROME, workspace={"id": 2, "name": "2"}, pid=4242)
    fake = FakeHyprctl([[EXISTING], [EXISTING, landed_right]])
    _patch(monkeypatch, fake)
    monkeypatch.setattr(server, "_carries_token", lambda pid, token: pid == 4242)
    out = server.launch("google-chrome", workspace="2")
    assert out["workspace"] == 2
    assert "note" not in out
    assert not any(d[0] == "movetoworkspacesilent" for d in fake.dispatched)


def test_launch_timeout_message_mentions_single_instance(monkeypatch, no_sleep):
    fake = FakeHyprctl([[EXISTING]])  # nothing ever appears
    _patch(monkeypatch, fake)
    clock = itertools.count(start=0, step=3.0)
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    out = server.launch("slowapp", workspace="2", wait_s=8)
    assert isinstance(out, str)
    assert "single-instance" in out
    assert "desktop()" in out


def test_launch_wait_s_clamped(monkeypatch, no_sleep):
    fake = FakeHyprctl([[EXISTING]])  # nothing ever appears
    _patch(monkeypatch, fake)
    clock = itertools.count(start=0, step=1.0)
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    server.launch("app", wait_s=999)  # must not loop for 999s
    assert next(clock) < 40


def test_launch_uses_event_socket_when_available(monkeypatch, no_sleep):
    fake = FakeHyprctl([[EXISTING, CHROME]])  # single snapshot: lookup by address
    stream = FakeStream({"address": "0xb", "workspace": "5", "class": "google-chrome"})
    _patch(monkeypatch, fake, stream=stream)
    out = server.launch("google-chrome", workspace="2")
    assert out["address"] == "0xb"
    assert out["workspace"] == "2"  # moved: event said it landed on 5
    assert ("movetoworkspacesilent", "2,address:0xb") in fake.dispatched


def test_launch_event_timeout_message(monkeypatch, no_sleep):
    fake = FakeHyprctl([[EXISTING]])
    _patch(monkeypatch, fake, stream=FakeStream(None))
    out = server.launch("slowapp", wait_s=2)
    assert isinstance(out, str) and "no new window" in out


def test_a_launch_with_no_window_does_not_claim_the_command_ran(monkeypatch, no_sleep):
    # Hyprland answers ok to exec whatever the shell does next, so a command
    # the shell could not run (exit 127, not found) read as "launched, but ..."
    from hypruse import verbs

    fake = FakeHyprctl([[EXISTING]])
    _patch(monkeypatch, fake, stream=FakeStream(None))
    out = server.launch("kwirte", wait_s=2)
    assert not out.startswith("launched")
    assert "Hyprland does not report whether the command ran" in out
    assert verbs.exit_for("launch", out) == verbs.EXIT_NORESULT


def test_wait_for_tool_matching(monkeypatch):
    hits = iter([("openwindow", {"address": "0xc", "class": "firefox", "title": "Docs"})])

    class S:
        def wait_for(self, names, matcher, timeout):
            for name, p in hits:
                if matcher is None or matcher(name, p):
                    return name, p
            return None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    monkeypatch.setattr(server.events, "EventStream", lambda: S())
    out = server.wait_for("window_open", match="FIRE")
    assert out["class"] == "firefox"


def test_wait_for_rejects_unknown_event():
    with pytest.raises(ValueError, match="unknown event"):
        server.wait_for("coffee_ready")


# --- workspace arguments are not free-form ----------------------------------
#
# `hypr action=workspace` is deliberately the one action that skips the
# confinement guard, and on a Lua config `hyprctl dispatch` evaluates its
# argument inside the compositor's own interpreter. A workspace identifier
# never contains this punctuation, so refusing it costs nothing real.


@pytest.mark.parametrize(
    "workspace",
    ['3") or os.execute("touch /tmp/pwn', "3;4", "3,address:0xa", "a=b", "x\ny"],
)
def test_workspace_refuses_expression_punctuation(workspace):
    with pytest.raises(ValueError, match="is not a workspace"):
        server._workspace(workspace)


@pytest.mark.parametrize(
    "workspace", ["3", "-3", "+1", "e+1", "previous", "special:magic", "name:my notes"]
)
def test_workspace_keeps_every_shape_hyprland_accepts(workspace):
    assert server._workspace(workspace) == workspace


def test_hypr_refuses_a_bad_workspace_before_dispatching(monkeypatch):
    monkeypatch.setattr(server.safety, "touch", lambda *a: None)
    dispatched = []
    monkeypatch.setattr(server.hyprctl, "dispatch", lambda *a: dispatched.append(a))
    with pytest.raises(ValueError, match="is not a workspace"):
        server.hypr("workspace", workspace='3") or os.execute("id')
    assert dispatched == []


def test_launch_refuses_a_bad_workspace_before_spawning(monkeypatch):
    monkeypatch.setattr(server.safety, "touch", lambda *a: None)
    dispatched = []
    monkeypatch.setattr(server.hyprctl, "dispatch", lambda *a: dispatched.append(a))
    with pytest.raises(ValueError, match="is not a workspace"):
        server.launch("foot", workspace="2] tag pwned [")
    assert dispatched == []


@pytest.mark.parametrize(
    "ws, expect",
    [({"address": "special:scratch", "type": "special", "name": "special:scratch"},
      "special:scratch"),
     ({"address": "notes", "type": "normal", "name": "notes"}, "notes")],
)
def test_launch_reports_an_id_less_057_workspace_by_name(monkeypatch, no_sleep, ws, expect):
    # Hyprland 0.57 gives special and named workspaces no id
    fake = FakeHyprctl([[EXISTING], [EXISTING, dict(CHROME, workspace=ws)]])
    _patch(monkeypatch, fake)
    out = server.launch("google-chrome")
    assert out["workspace"] == expect


# C7 (F4, F16, F40, V45): a launch adopted the first window anyone opened
# during its wait (with no placement rule), or any window whose class shared
# a substring with a word of the command, and made it the agent's: in
# `launched` scope, tagged hypruse-owned, moved.
HUMAN = {"address": "0xh", "class": "kitty", "title": "~", "pid": 777,
         "workspace": {"id": 1, "name": "1"}}
OURS = {"address": "0xo", "class": "foot", "title": "~", "pid": 4242,
        "workspace": {"id": 1, "name": "1"}}


@pytest.fixture
def owned(monkeypatch):
    from hypruse import trust

    trust._owned.clear()
    monkeypatch.setattr(server, "_carries_token", lambda pid, token: pid == 4242 and bool(token))
    yield trust.owned
    trust._owned.clear()


def test_a_launch_without_a_rule_does_not_take_the_humans_window(monkeypatch, no_sleep, owned):
    fake = FakeHyprctl([[EXISTING], [EXISTING, HUMAN]])
    _patch(monkeypatch, fake)  # the polling fallback (V45) as well as the event path
    clock = itertools.count(start=0, step=1.0)
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    out = server.launch("foot", background=False, wait_s=3)
    assert isinstance(out, str) and "no new window" in out
    assert owned() == set()


def test_the_launchs_own_window_is_the_agents(monkeypatch, no_sleep, owned):
    fake = FakeHyprctl([[EXISTING], [EXISTING, HUMAN, OURS]])
    _patch(monkeypatch, fake)
    out = server.launch("foot", background=False)
    assert out["address"] == "0xo" and "note" not in out
    assert owned() == {server.hyprctl.window_key(OURS)}
    (exec_,) = [d for d in fake.dispatched if d[0] == "exec"]
    assert exec_[1].startswith("export HYPRUSE_LAUNCH=") and exec_[1].endswith("; foot")


def test_a_single_instance_window_is_found_and_moved_but_not_the_agents(monkeypatch, no_sleep,
                                                                       owned):
    # its window opens from the running process: no token, not on the rule's
    # workspace, so only its class says it is this launch's
    fake = FakeHyprctl([[EXISTING], [EXISTING, dict(CHROME, pid=999)]])
    _patch(monkeypatch, fake)
    out = server.launch("google-chrome", workspace="2")
    assert out["address"] == "0xb" and ("movetoworkspacesilent", "2,address:0xb") in fake.dispatched
    assert "not counted as one the agent opened" in out["note"] and "moved" in out["note"]
    assert owned() == set()


def test_a_command_word_that_contains_a_class_owns_nothing(monkeypatch, no_sleep, owned):
    # F40: the model chose a command whose name contains the human app's class
    fake = FakeHyprctl([[EXISTING], [EXISTING, HUMAN]])
    _patch(monkeypatch, fake)
    out = server.launch("kittyfoo", background=False)
    assert owned() == set() and "not counted" in out["note"]


def test_the_token_goes_after_a_rule_the_command_starts_with():
    assert server._with_token("[float] kitty", "t") == "[float] export HYPRUSE_LAUNCH=t; kitty"
    assert server._with_token("sh -c 'a; b'", "t") == "export HYPRUSE_LAUNCH=t; sh -c 'a; b'"


def test_a_process_carries_the_token_it_was_started_with():
    import os
    import subprocess
    import time

    child = subprocess.Popen(["sleep", "5"], env={**os.environ, "HYPRUSE_LAUNCH": "abc123"})
    try:
        # Popen can return before the child has exec'd; a window maps long after
        deadline = time.monotonic() + 2
        while not server._carries_token(child.pid, "abc123") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server._carries_token(child.pid, "abc123")
        assert not server._carries_token(child.pid, "abc12")
        assert not server._carries_token(child.pid, "")
        assert not server._carries_token(None, "abc123")
    finally:
        child.kill()
        child.wait()


def test_a_window_on_the_humans_own_workspace_is_not_proven_by_landing(monkeypatch, no_sleep,
                                                                      owned):
    # review of C7: launch(workspace=1) with 1 on screen; the human opens a
    # window there during the wait
    human_here = dict(HUMAN, address="0xh2", workspace={"id": 1, "name": "1"})
    fake = FakeHyprctl([[EXISTING], [EXISTING, human_here]])
    monkeypatch.setattr(server.hyprctl, "query", lambda cmd: [{
        "activeWorkspace": {"id": 1, "name": "1"}, "specialWorkspace": {}}]
        if cmd == "monitors" else fake.query(cmd))
    monkeypatch.setattr(server.hyprctl, "dispatch", fake.dispatch)
    monkeypatch.setattr(server.events, "EventStream", NoSocket)
    clock = itertools.count(start=0, step=1.0)
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    out = server.launch("sleep 30", workspace="1", wait_s=3)
    assert isinstance(out, str) and "no new window" in out
    assert owned() == set()


# V68: a window a timed-out launch opens late is still the agent's, on the
# token's proof alone


from conftest import REAL_NOTE_CLIENTS  # noqa: E402  (conftest stubs the module attribute)


@pytest.fixture
def launches(monkeypatch):
    from hypruse import trust

    trust._launches.clear()
    trust._owned.clear()
    yield trust
    trust._launches.clear()
    trust._owned.clear()


def _timed_out_launch(monkeypatch):
    issued = []
    real = server._with_token
    monkeypatch.setattr(server, "_with_token", lambda c, t: issued.append(t) or real(c, t))
    fake = FakeHyprctl([[EXISTING]])
    _patch(monkeypatch, fake)
    clock = itertools.count(start=0, step=1.0)
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    out = server.launch("slowapp", background=False, wait_s=2)
    return issued[0], out


def test_a_late_window_carrying_the_token_is_adopted(monkeypatch, no_sleep, launches):
    token, out = _timed_out_launch(monkeypatch)
    assert token not in out and "still recorded as the agent's" in out
    late = dict(OURS, pid=5151)
    other = dict(HUMAN, pid=6161)
    envs = {5151: token, 6161: "made-up"}
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: envs.get(pid))
    REAL_NOTE_CLIENTS([EXISTING, late, other])
    assert launches.owned() == {server.hyprctl.window_key(late)}


def test_a_stop_ends_the_wait_for_a_late_window(monkeypatch, no_sleep, launches):
    token, _ = _timed_out_launch(monkeypatch)
    launches.clear_pending_launches()
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    REAL_NOTE_CLIENTS([dict(OURS, pid=5151)])
    assert launches.owned() == set()


def test_a_late_window_after_the_pending_time_is_not_adopted(monkeypatch, no_sleep, launches):
    token, _ = _timed_out_launch(monkeypatch)
    for entry in launches._launches.values():
        entry["pending_until"] = launches.time.time() - 1
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    REAL_NOTE_CLIENTS([dict(OURS, pid=5151)])
    assert launches.owned() == set()


def test_the_record_keeps_digests_and_only_believable_ones(launches):
    import time

    launches.note_launch("secret-token", pending=True)
    exported = launches.export_state()["launches"]
    assert "secret-token" not in json.dumps(exported)
    now = time.time()
    launches.restore_state({"launches": {
        **exported,
        "0123456789abcdef": {"at": now + 999, "pending_until": 0},       # issued in the future
        "fedcba9876543210": {"at": now, "pending_until": now + 9999},    # pending too long
        "not-a-digest": {"at": now, "pending_until": 0},
    }})
    assert launches.launch_pending("secret-token")
    assert set(launches._launches) == {*exported, "fedcba9876543210"}
    assert launches._launches["fedcba9876543210"]["pending_until"] == 0.0


def test_a_late_window_is_tagged_under_marking(monkeypatch, no_sleep, launches):
    # review of 574651b: adoption goes through note_launched, tag included
    token, _ = _timed_out_launch(monkeypatch)
    monkeypatch.setenv("HYPRUSE_MARK", "1")
    sent = []
    monkeypatch.setattr(server.hyprctl, "dispatch", lambda *a: sent.append(a))
    monkeypatch.setattr(server.hyprctl, "notify", lambda *a, **k: None)
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    REAL_NOTE_CLIENTS([dict(OURS, pid=5151)])
    assert ("tagwindow", "+hypruse-owned", "address:0xo") in sent


def test_a_late_window_in_a_rehearsal_is_recorded_not_tagged(monkeypatch, no_sleep, launches):
    # a pending launch restored into a HYPRUSE_DRYRUN session made every
    # tool's refresh raise on the tag dispatch
    token, _ = _timed_out_launch(monkeypatch)
    monkeypatch.setenv("HYPRUSE_MARK", "1")
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    sent = []
    monkeypatch.setattr(server.hyprctl, "dispatch", lambda *a: sent.append(a))
    monkeypatch.setattr(server.hyprctl, "notify", lambda *a, **k: sent.append(("notify",)))
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    REAL_NOTE_CLIENTS([dict(OURS, pid=5151)])  # must not raise
    assert sent == [] and launches.owned() == {server.hyprctl.window_key(dict(OURS, pid=5151))}


def test_a_late_window_in_a_rehearsal_reaches_no_socket(monkeypatch, no_sleep, launches):
    # the same, through the real dispatch barrier and notify: only the
    # socket write is replaced, so a dispatch the gate missed would raise
    token, _ = _timed_out_launch(monkeypatch)
    monkeypatch.setenv("HYPRUSE_MARK", "1")
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    sent = []
    monkeypatch.setattr(server.hyprctl, "_run", lambda *a: sent.append(a) or "ok")
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    REAL_NOTE_CLIENTS([dict(OURS, pid=5151)])
    assert sent == [] and launches.owned() == {server.hyprctl.window_key(dict(OURS, pid=5151))}


# a window adopted late by its token, on the agent's workspace, gets what
# launch gives one it waited for: focus_on_activate off, render_unfocused,
# the hypruse-agent tag


def _late_on(monkeypatch, workspace):
    token, _ = _timed_out_launch(monkeypatch)
    sent = []
    monkeypatch.setattr(server.hyprctl, "dispatch", lambda *a: sent.append(a))
    monkeypatch.setattr(server, "_launch_token_of", lambda pid: token)
    late = dict(OURS, pid=5151, workspace={"id": workspace, "name": str(workspace)})
    return late, sent


def test_a_late_window_on_an_agent_workspace_is_calmed(monkeypatch, no_sleep, launches):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "")
    late, sent = _late_on(monkeypatch, 99)
    REAL_NOTE_CLIENTS([late])
    assert launches.owned() == {server.hyprctl.window_key(late)}
    assert ("setprop", "address:0xo", "focus_on_activate", "0") in sent
    assert ("setprop", "address:0xo", "render_unfocused", "1") in sent
    assert ("tagwindow", "+hypruse-agent", "address:0xo") in sent


@pytest.mark.parametrize("why", ["human's workspace", "background off", "dry run", "read-only"])
def test_a_late_window_is_not_calmed_where_launch_would_not_or_could_not(
        monkeypatch, no_sleep, launches, why):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "0" if why == "background off" else "")
    late, sent = _late_on(monkeypatch, 1 if why == "human's workspace" else 99)
    if why == "dry run":
        monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    if why == "read-only":
        monkeypatch.setenv("HYPRUSE_READONLY", "1")
    REAL_NOTE_CLIENTS([late])
    assert launches.owned() == {server.hyprctl.window_key(late)}
    assert not [a for a in sent if a[0] in ("setprop", "tagwindow")]


def test_a_late_window_that_cannot_be_calmed_raises_nothing(monkeypatch, no_sleep, launches):
    # the adoption runs in every tool's known-window refresh, desktop included
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "")
    late, _ = _late_on(monkeypatch, 99)

    def broken(*a):
        raise RuntimeError("compositor gone")

    monkeypatch.setattr(server.hyprctl, "dispatch", broken)
    REAL_NOTE_CLIENTS([late])
    assert launches.owned() == {server.hyprctl.window_key(late)}
