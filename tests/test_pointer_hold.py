"""Holding a pointer button: `down` / `up`, and `hold_ms` on a click.

A held button outlives the call that pressed it, so the properties that
matter are the ones the safety story leans on: the hold is recorded
before the press (where the SIGTERM cleanup finds it), cleared by its
release, never doubled, and released by a sequence that stops before its
own `up`. And `down`/`up` are input delivered at a point, so they meet the
same guards as a click."""


import pytest

from hypruse import input as hinput
from hypruse import server as srv
from hypruse import verbs
from hypruse.wire import PRESSED, RELEASED


def _hold(button, at=None):
    """A hold of this process's own `pointer down`, as button_down records
    it once its press went out (nothing held for None)."""
    hinput._held_button = hinput._down = button
    hinput._down_at = at if button else None


class FakeVP:
    on_named_seat = False

    def __init__(self):
        self.events = []

    def button(self, button, state):
        # what a SIGTERM landing here would see
        self.events.append((button, state, hinput._held_button))

    def click(self, button, double=False, count=1):
        self.events.append(("click", button))

    def nudge(self, direction=1):
        pass


@pytest.fixture
def vp(monkeypatch):
    p = FakeVP()
    monkeypatch.setattr(hinput, "_vp", p)
    monkeypatch.setattr(hinput, "_held_button", None)
    monkeypatch.setattr(hinput, "_down", None)
    monkeypatch.setattr(hinput, "_down_at", None)
    monkeypatch.setattr(hinput.hyprctl, "dispatch", lambda *a: p.events.append(("warp",) + a[1:]))
    monkeypatch.setattr(hinput.time, "sleep", lambda s: p.events.append(("sleep", s)))
    return p


# --- input ------------------------------------------------------------------


def test_down_records_the_hold_before_pressing_and_up_clears_it(vp):
    hinput.button_down(10, 20)
    assert vp.events[0] == ("warp", "10", "20")
    assert vp.events[-1] == ("left", PRESSED, "left")
    assert hinput.held_down() == "left"
    hinput.button_up()
    assert vp.events[-1] == ("left", RELEASED, "left")
    assert hinput.held_down() is None


def test_a_second_down_is_refused_before_any_input(vp):
    hinput.button_down()
    vp.events.clear()
    with pytest.raises(hinput.InputError, match="already held"):
        hinput.button_down(button="right")
    assert vp.events == []
    assert hinput.held_down() == "left"


def test_the_shutdown_path_releases_a_down(vp):
    hinput.button_down()
    hinput.release_held()
    assert vp.events[-1][:2] == ("left", RELEASED)
    assert hinput.held_down() is None


def test_a_long_click_holds_then_releases(vp):
    hinput.click(5, 6, hold_ms=1500)
    assert vp.events[-3:] == [
        ("left", PRESSED, "left"), ("sleep", 1.5), ("left", RELEASED, "left")]
    assert hinput.held_down() is None


def test_a_long_click_that_dies_mid_hold_still_releases(vp, monkeypatch):
    def interrupted(s):
        raise KeyboardInterrupt

    monkeypatch.setattr(hinput.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        hinput.click(hold_ms=500)
    assert [e[:2] for e in vp.events] == [("left", PRESSED), ("left", RELEASED)]
    assert hinput.held_down() is None


def test_a_click_of_the_held_button_is_refused(vp):
    # its release would end the down's hold behind its back
    hinput.button_down()
    with pytest.raises(hinput.InputError, match="already held"):
        hinput.click()
    assert hinput.held_down() == "left"


def test_a_drag_or_a_long_click_is_refused_during_a_hold(vp, monkeypatch):
    # one tracked hold at a time, so the shutdown path never misses one
    monkeypatch.setattr(hinput, "move", lambda x, y: None)
    hinput.button_down(button="right")
    vp.events.clear()
    with pytest.raises(hinput.InputError, match="right button is already held"):
        hinput.drag(0, 0, 1, 1)
    with pytest.raises(hinput.InputError, match="already held"):
        hinput.click(hold_ms=200)
    assert vp.events == [] and hinput.held_down() == "right"
    hinput.click()  # a plain click is not a hold of its own
    assert vp.events == [("click", "left")]


def test_the_tool_refuses_them_too_and_in_rehearsal(tool, monkeypatch):
    srv.pointer("down")
    for kw in ({"action": "drag", "x": 1, "y": 2, "to_x": 3, "to_y": 4},
               {"action": "click", "hold_ms": 100}):
        with pytest.raises(hinput.InputError, match="already held"):
            srv.pointer(**kw)
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    with pytest.raises(hinput.InputError, match="already held"):
        srv.pointer("drag", x=1, y=2, to_x=3, to_y=4)


@pytest.mark.parametrize(
    ("kw", "msg"),
    [({"hold_ms": -1}, "hold_ms"), ({"hold_ms": 10001}, "hold_ms"),
     ({"hold_ms": 100, "double": True}, "cannot be combined")],
)
def test_hold_bounds_are_checked_before_any_input(vp, kw, msg):
    with pytest.raises(hinput.InputError, match=msg):
        hinput.click(1, 2, **kw)
    assert vp.events == []


# --- the pointer tool ----------------------------------------------------------


@pytest.fixture
def tool(monkeypatch):
    """The pointer tool with its guards and the input layer recorded."""
    calls = {"guard": [], "input": [], "lock": 0}
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.trust, "guard_pointer",
                        lambda x, y, allow_auth=False: calls["guard"].append((x, y)))

    def lock(window_given, allow_auth):
        calls["lock"] += 1
        return ""

    monkeypatch.setattr(srv.trust, "guard_session_lock", lock)
    monkeypatch.setattr(srv.trust, "covering_layer", lambda x, y: None)
    monkeypatch.setattr(srv.hyprctl, "cursor_pos", lambda: (7, 8))
    monkeypatch.setattr(hinput, "_held_button", None)
    monkeypatch.setattr(hinput, "_down", None)
    monkeypatch.setattr(hinput, "_down_at", None)

    def down(x=None, y=None, button="left", precheck=None):
        if precheck is not None:
            precheck()
        calls["input"].append(("down", x, y, button))
        _hold(button)
        hinput._down_at = (x, y) if x is not None else (7, 8)  # as the input layer records it

    def up(x=None, y=None, precheck=None):
        held = hinput._down
        if held is None:  # nothing to release: nothing is checked or sent
            return None
        if precheck is not None:
            precheck()
        calls["input"].append(("up", x, y, held))
        _hold(None)
        return held

    monkeypatch.setattr(hinput, "button_down", down)
    monkeypatch.setattr(hinput, "button_up", up)
    monkeypatch.setattr(hinput, "move", lambda x, y: calls["input"].append(("move", x, y)))
    monkeypatch.setattr(hinput, "click", lambda *a, **k: calls["input"].append(("click", a, k)))
    return calls


def test_down_and_up_go_through_the_click_guards(tool):
    out = srv.pointer("down", x=10, y=20, button="right")
    assert tool["input"] == [("down", 10, 20, "right")]
    # checked, then again right before the press (V14)
    assert tool["guard"] == [(10, 20), (10, 20)] and tool["lock"] == 1
    assert "the right button stays held until action='up'" in out
    out = srv.pointer("up", x=30, y=40)  # a move first: guarded
    assert tool["input"][-1] == ("up", 30, 40, "right")
    # checked, then again right before the release, the drop of a paced drag
    assert tool["guard"][-2:] == [(30, 40), (30, 40)] and tool["lock"] == 2
    assert out == "up ok; cursor now at (7, 8); released the right button"


def test_a_move_with_a_button_down_is_guarded_like_a_drag(tool):
    srv.pointer("move", x=1, y=2)
    assert tool["guard"] == [] and tool["lock"] == 0  # a bare move only shifts the cursor
    srv.pointer("down")
    tool["guard"].clear()
    srv.pointer("move", x=3, y=4)
    assert tool["guard"] == [(3, 4)] and tool["lock"] == 2


def test_a_second_down_is_refused_by_the_tool(tool):
    srv.pointer("down")
    with pytest.raises(hinput.InputError, match="already held"):
        srv.pointer("down", button="right")
    assert [c[0] for c in tool["input"]] == ["down"]


def test_hold_ms_reaches_the_click(tool):
    srv.pointer("click", x=1, y=2, hold_ms=750)
    ((_, args, kwargs),) = tool["input"]
    assert callable(kwargs.pop("precheck"))
    assert (args, kwargs) == ((1, 2), {"button": "left", "double": False, "triple": False,
                                       "hold_ms": 750, "mods": []})


def test_down_up_and_a_long_click_rehearse(tool, monkeypatch):
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    out = srv.pointer("down", x=1, y=2)
    assert "would press and hold left at (1, 2)" in out
    # the rehearsed hold ends as a real one would: where the cursor is, unguarded
    assert "would release the held button at the cursor" in srv.pointer("up")
    assert "holding it 300 ms" in srv.pointer("click", x=1, y=2, hold_ms=300)
    assert tool["input"] == [] and hinput.held_down() is None
    assert tool["guard"] == [(1, 2), (1, 2)]


def test_the_guarantee_refuses_down_and_up(tool, monkeypatch):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "1")
    for action in ("down", "up"):
        with pytest.raises(srv.trust.TrustError, match="HYPRUSE_BACKGROUND"):
            srv.pointer(action, x=1, y=1)
    assert tool["input"] == []


def test_automatic_mode_refuses_a_down_over_another_window(tool, monkeypatch):
    monkeypatch.delenv("HYPRUSE_BACKGROUND")
    monkeypatch.setattr(srv, "_active_address", lambda: "0xme")
    monkeypatch.setattr(srv.trust, "other_window_at",
                        lambda x, y, active: {"address": "0xother", "class": "foot"})
    with pytest.raises(srv.trust.TrustError, match="not the window the human is in"):
        srv.pointer("down", x=1, y=1)
    assert tool["input"] == []


def test_unknown_action_lists_down_and_up(tool):
    with pytest.raises(ValueError, match="move|click|down|up|drag|scroll"):
        srv.pointer("press")


# --- sequence -------------------------------------------------------------------


def test_a_sequence_that_stops_before_its_up_releases_the_button(tool, monkeypatch):
    monkeypatch.setattr(srv.events, "EventStream", lambda: (_ for _ in ()).throw(
        srv.events.EventError("no socket")))
    steps = [
        {"op": "pointer", "action": "down", "x": 1, "y": 1},
        {"op": "pointer", "action": "move", "x": 50, "y": 50},
        {"op": "pointer", "action": "drag", "x": 1, "y": 1, "to_x": 2, "to_y": 2},  # refused: held
        {"op": "pointer", "action": "up"},
    ]
    out = srv.sequence(steps, then="none")
    assert tool["input"][-1] == ("up", None, None, "left")  # where the cursor stopped
    assert "released the left button a down step held" in out
    assert hinput.held_down() is None


def test_a_sequence_that_runs_to_the_end_leaves_a_deliberate_hold(tool, monkeypatch):
    monkeypatch.setattr(srv.events, "EventStream", lambda: (_ for _ in ()).throw(
        srv.events.EventError("no socket")))
    out = srv.sequence([{"op": "pointer", "action": "down", "x": 1, "y": 1}], then="none")
    assert "all 1/1" in out and hinput.held_down() == "left"


def _releases(log, ok=True):
    """A release_held that records the button and reports `ok`."""
    def release():
        log.append(hinput.held_down())
        if ok:
            _hold(None)
        return ok

    return release


def test_a_stopped_sequence_does_not_claim_a_release_that_failed(tool, monkeypatch):
    monkeypatch.setattr(srv.events, "EventStream", lambda: (_ for _ in ()).throw(
        srv.events.EventError("no socket")))
    def lost(x=None, y=None, precheck=None):
        raise hinput.WireError("compositor connection lost")

    srv.pointer("down")
    monkeypatch.setattr(hinput, "button_up", lost)
    hinput._down = hinput._held_button = None  # the run's own press, below
    out = srv.sequence([{"op": "pointer", "action": "down"},
                        {"op": "pointer", "action": "drag", "x": 1, "y": 1, "to_x": 2,
                         "to_y": 2}], then="none")
    assert "the left button is still held" in out and hinput.held_down() == "left"


# --- the shell verbs ----------------------------------------------------------------


def _kwargs(*argv):
    ns = verbs.build_parser().parse_args(list(argv))
    return verbs.normalize(ns.verb, ns)[0]


def test_cli_hold_ms_and_no_shell_down():
    assert _kwargs("pointer", "click", "1", "2", "--hold-ms", "800") == {
        "action": "click", "x": 1.0, "y": 2.0, "hold_ms": 800.0}
    # one shell verb's process cannot keep a button held for the next one:
    # its own exit releases it, so down and up run inside one sequence
    with pytest.raises(verbs.Usage, match="sequence"):
        _kwargs("pointer", "down", "10", "20", "--button", "right")


def test_release_held_reports_a_failed_release_and_keeps_the_hold(monkeypatch):
    class Broken(FakeVP):
        def button(self, button, state):
            raise hinput.WireError("no compositor")

    monkeypatch.setattr(hinput, "_vp", Broken())
    _hold("left")
    assert hinput.release_held() is False
    assert hinput.held_down() == "left"
    _hold(None)
    assert hinput.release_held() is False  # nothing held, nothing sent


# --- an `up` that ends the hold is never left down ------------------------------------


def _refusing(monkeypatch, calls):
    def refuse(*a, **k):
        raise srv.trust.TrustError("refused")

    for name in ("guard_seat", "guard_pointer", "guard_session_lock"):
        monkeypatch.setattr(srv.trust, name, refuse)
    monkeypatch.setattr(srv, "_pointer_policy", refuse)


def test_a_bare_up_of_the_held_button_is_checked_only_right_before_the_release(tool):
    # review of dab6be9: the drop of a paced drag (down, moves, bare up) went
    # unchecked; the guards that would refuse before anything happens stay off
    srv.pointer("down", x=1, y=2)
    tool["guard"].clear()
    out = srv.pointer("up")
    assert tool["guard"] == [(None, None)]  # once, at delivery, at the cursor
    assert out.startswith("up ok") and hinput.held_down() is None


def test_a_bare_up_refused_at_delivery_says_it_released_where_it_pressed(tool, monkeypatch):
    srv.pointer("down", x=1, y=2)
    _refusing(monkeypatch, tool)  # the seat and lock guards would refuse with a plain "refused"
    with pytest.raises(srv.trust.TrustError, match=r"the pointer guard refused the release "
                       r"\(cancelled: released back where it was pressed, at \(1, 2\)\) right "
                       "before it was delivered: refused"):
        srv.pointer("up")


def test_a_bare_up_with_nothing_held_says_nothing_was_released(tool, monkeypatch):
    answers = iter([None])

    def guard(x, y, allow_auth=False):  # passes the first check, refuses at delivery
        if next(answers, "refuse") == "refuse":
            raise srv.trust.TrustError("refused")

    monkeypatch.setattr(srv.trust, "guard_pointer", guard)
    # nothing is held, so nothing is moved, checked or sent
    assert srv.pointer("up").startswith("up: no button is held by pointer down")
    assert tool["input"] == []


def _no(*a):
    raise srv.trust.TrustError("a dialog mapped under the cursor")


def _warps(vp):
    return [e[1:] for e in vp.events if e[0] == "warp"]


def test_a_refused_bare_up_goes_back_to_where_the_down_pressed(vp):
    hinput.button_down(10, 20)
    hinput.move(50, 60)  # the paced drag
    with pytest.raises(srv.trust.TrustError, match="mapped"):
        hinput.button_up(precheck=_no)
    assert _warps(vp)[-1] == ("10", "20")
    assert vp.events[-1][:2] == ("left", RELEASED) and hinput.held_down() is None


def test_a_refused_bare_up_whose_press_point_is_unknown_still_releases(vp):
    hinput.button_down()  # the cursor cannot be read here
    assert hinput.held_at() is None
    with pytest.raises(srv.trust.TrustError, match="mapped"):
        hinput.button_up(precheck=_no)
    assert _warps(vp) == []  # released where it is
    assert vp.events[-1][:2] == ("left", RELEASED) and hinput.held_down() is None


def test_a_refused_bare_up_that_cannot_go_back_releases_and_says_where(vp, monkeypatch):
    hinput.button_down(10, 20)

    def stuck(x, y):
        raise hinput.WireError("compositor gone")

    monkeypatch.setattr(hinput, "move", stuck)
    with pytest.raises(hinput.InputError, match=r"moving back to \(10, 20\), where the left "
                       "button was pressed, failed .* released where the cursor is"):
        hinput.button_up(precheck=_no)
    assert vp.events[-1][:2] == ("left", RELEASED) and hinput.held_down() is None


def test_a_refused_bare_up_with_nothing_held_releases_nothing(vp):
    assert hinput.button_up(precheck=_no) is None  # nothing held: nothing checked or sent
    assert vp.events == []


def test_a_release_at_a_point_that_cannot_go_back_says_the_button_is_still_down(vp,
                                                                                monkeypatch):
    hinput.button_down(10, 20)
    monkeypatch.setattr(hinput.hyprctl, "cursor_pos", lambda: (40, 50))
    moved = []

    def move(x, y):
        moved.append((x, y))
        if (x, y) == (40, 50):
            raise hinput.WireError("compositor gone")

    monkeypatch.setattr(hinput, "move", move)
    with pytest.raises(hinput.InputError, match=r"moving back to \(40, 50\) failed .* the left "
                       r"button was not released; the cursor is still at \(5, 6\)"):
        hinput.button_up(5, 6, precheck=_no)
    buttons = [e[:2] for e in vp.events if e[0] == "left"]
    assert moved == [(5, 6), (40, 50)] and buttons == [("left", PRESSED)]
    assert hinput.held_down() == "left"  # a bare up ends it, back where it was pressed


def test_an_up_elsewhere_or_of_another_button_keeps_the_guards(tool, monkeypatch):
    srv.pointer("down", x=1, y=2)
    _refusing(monkeypatch, tool)
    with pytest.raises(srv.trust.TrustError):
        srv.pointer("up", x=50, y=60)  # a move first
    assert [c[0] for c in tool["input"]] == ["down"]


def test_a_drag_in_flight_is_not_a_down_waiting_for_its_up(monkeypatch):
    # the tool checks before taking the seat lock; another worker's drag
    # holds a button then, which must not read as a stranded `down`
    monkeypatch.setattr(hinput, "_held_button", "left")
    monkeypatch.setattr(hinput, "_down", None)
    hinput.check_free("left")  # no raise
    assert hinput.held_down() is None


def test_a_hold_from_before_the_sequence_is_left_alone(tool, monkeypatch):
    monkeypatch.setattr(srv.events, "EventStream", lambda: (_ for _ in ()).throw(
        srv.events.EventError("no socket")))
    srv.pointer("down")  # the caller's own hold, from an earlier call
    out = srv.sequence([{"op": "pointer", "action": "move", "x": 5, "y": 5},
                        {"op": "pointer", "action": "drag", "x": 1, "y": 1, "to_x": 2,
                         "to_y": 2}], then="none")
    assert ("up", None, None, "left") not in tool["input"]
    assert hinput.held_down() == "left" and "released" not in out


def test_a_button_released_and_pressed_again_in_the_run_is_released(tool, monkeypatch):
    # the hold before the run and after it are the same button, but the
    # press that is left is the run's own
    monkeypatch.setattr(srv.events, "EventStream", lambda: (_ for _ in ()).throw(
        srv.events.EventError("no socket")))
    srv.pointer("down")
    out = srv.sequence([{"op": "pointer", "action": "up"},
                        {"op": "pointer", "action": "down", "x": 9, "y": 9},
                        {"op": "pointer", "action": "drag", "x": 1, "y": 1, "to_x": 2,
                         "to_y": 2}], then="none")
    assert "released the left button a down step held" in out and hinput.held_down() is None


# --- the server's holds reach a CLI verb run beside it -----------------------------------


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "test")
    return tmp_path


def test_a_click_refused_at_delivery_names_the_guard(tool, monkeypatch):
    # V14: the point passed when checked; a dialog mapped there before the press
    answers = iter([None])

    def guard(x, y, allow_auth=False):
        if next(answers, "refuse") == "refuse":
            raise srv.trust.TrustError("an authentication dialog covers (1, 2)")

    monkeypatch.setattr(srv.trust, "guard_pointer", guard)
    monkeypatch.setattr(hinput, "click", lambda x, y, precheck=None, **k: (
        precheck(), tool["input"].append(("click", x, y))))
    with pytest.raises(srv.trust.TrustError,
                       match="the pointer guard refused the click right before it was delivered"):
        srv.pointer("click", x=1, y=2)
    assert tool["input"] == []


def test_a_release_at_a_point_refused_at_delivery_names_the_guard(tool, monkeypatch):
    answers = iter([None])

    def guard(x, y, allow_auth=False):
        if next(answers, "refuse") == "refuse":
            raise srv.trust.TrustError("an authentication dialog covers (30, 40)")

    monkeypatch.setattr(srv.trust, "guard_pointer", guard)
    _hold("right")
    with pytest.raises(srv.trust.TrustError, match="the pointer guard refused the release "
                       r"\(cancelled: released back where the cursor was\) right before"):
        srv.pointer("up", x=30, y=40)
    assert tool["input"] == []


def test_a_release_that_cannot_go_back_quotes_the_guard_not_its_plan(vp, monkeypatch):
    hinput.button_down(10, 20)

    def stuck(x, y):
        raise hinput.WireError("compositor gone")

    monkeypatch.setattr(hinput, "move", stuck)
    check = srv._at_delivery("the pointer guard", "the release (cancelled: released back "
                             "where it was pressed, at (10, 20))", lambda: _no())
    with pytest.raises(hinput.InputError) as caught:
        hinput.button_up(precheck=check)
    assert "cancelled" not in str(caught.value)
    assert "(the pointer guard: a dialog mapped under the cursor)" in str(caught.value)


# a middle-button press pastes the primary selection into the field under the
# pointer: under HYPRUSE_AUTH_GUARD=strict, text into a password field needs
# allow_auth however it gets in. These stub only what the code before the
# check had too (trust._seat_at, server._census), so on that code they fail
# by showing the press go through.

LOGIN = {"address": "0xl", "class": "login"}


def _census(*roles, focused=None):
    return srv._Census(None, focused, focused is not None,
                       [("svc", f"/f{i}", r) for i, r in enumerate(roles)], True, False)


@pytest.fixture
def login_form(tool, monkeypatch):
    monkeypatch.setenv("HYPRUSE_AUTH_GUARD", "strict")
    monkeypatch.setattr(srv.trust, "_seat_at", lambda x, y: ([], [LOGIN]))
    monkeypatch.setattr(srv, "_census", lambda client, every_field: _census(
        61, srv.a11y.PASSWORD_ROLE))
    monkeypatch.setattr(hinput, "drag", lambda *a, **k: tool["input"].append(("drag",)))
    return tool


@pytest.mark.parametrize("call", [
    lambda: srv.pointer("click", x=1, y=2, button="middle"),
    lambda: srv.pointer("down", x=1, y=2, button="middle"),
    lambda: srv.pointer("drag", x=1, y=2, to_x=5, to_y=6, button="middle"),
    lambda: srv.pointer("up", x=1, y=2, button="middle"),  # Qt pastes on the release
])
def test_a_middle_press_into_a_window_with_a_password_field_is_refused(login_form, call):
    with pytest.raises(srv.trust.TrustError, match="middle click pastes .* login has a "
                       "password field"):
        call()
    assert login_form["input"] == []


def test_a_focused_password_field_counts_when_the_walk_was_cut_short(login_form, monkeypatch):
    # review of d554a1a: a large page's walk stops early, but the focused
    # field is found without it
    monkeypatch.setattr(srv, "_census", lambda client, every_field: srv._Census(
        None, ("svc", "/pw", srv.a11y.PASSWORD_ROLE), True, [], False, False))
    with pytest.raises(srv.trust.TrustError, match="middle click pastes"):
        srv.pointer("click", x=1, y=2, button="middle")
    assert login_form["input"] == []


def test_allow_auth_another_button_or_the_default_guard_lets_it_through(login_form,
                                                                        monkeypatch):
    srv.pointer("click", x=1, y=2, button="middle", allow_auth=True)
    srv.pointer("click", x=1, y=2)  # a left click focuses, it pastes nothing
    monkeypatch.setenv("HYPRUSE_AUTH_GUARD", "1")  # the default checks no field on screen
    srv.pointer("click", x=1, y=2, button="middle")
    assert [c[0] for c in login_form["input"]] == ["click"] * 3


@pytest.mark.parametrize("census", [_census(61), _census(), srv._Census(
    None, None, False, [], False, False)])  # no password field, no tree, a cut-short walk
def test_a_window_with_no_password_field_found_takes_the_middle_click(login_form, monkeypatch,
                                                                     census):
    monkeypatch.setattr(srv, "_census", lambda client, every_field: census)
    srv.pointer("click", x=1, y=2, button="middle")
    assert [c[0] for c in login_form["input"]] == ["click"]


@pytest.mark.parametrize("call", [
    lambda: srv.pointer("click", x=1, y=2, button="middle"),
    lambda: srv.pointer("down", x=1, y=2, button="middle"),
    lambda: srv.pointer("drag", x=1, y=2, to_x=5, to_y=6, button="middle"),
    lambda: srv.pointer("up", x=1, y=2, button="middle"),
])
def test_a_rehearsal_refuses_a_middle_press_the_real_run_would(login_form, monkeypatch, call):
    # review of fd14e71: the release was checked only at delivery, which a
    # dry run never reaches, so its plan read as allowed
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    with pytest.raises(srv.trust.TrustError, match="middle click pastes"):
        call()


@pytest.mark.parametrize("action, what", [("click", "the click"), ("up", "the release")])
def test_a_password_field_that_appears_before_delivery_is_caught_there(login_form, monkeypatch,
                                                                        action, what):
    # checked first with no password field, then again right before the
    # press or release, when one is there; the refusal names the paste check
    found = iter([_census(61), _census(61, srv.a11y.PASSWORD_ROLE)])
    monkeypatch.setattr(srv, "_census", lambda client, every_field: next(found))

    def click(*a, precheck=None, **k):
        precheck()
        login_form["input"].append(("click",))

    monkeypatch.setattr(hinput, "click", click)
    if action == "up":
        _hold("middle")  # what a release ends
    with pytest.raises(srv.trust.TrustError,
                       match=f"the paste check refused {what}.* right before it was delivered"):
        srv.pointer(action, x=1, y=2, button="middle")
    assert login_form["input"] == []


def test_a_middle_drags_press_is_checked_when_it_lands(login_form, monkeypatch):
    # review of d181d77: GTK pastes on the press, which landed ~30 ms after
    # the only check of the start point
    found = iter([_census(61), _census(61), _census(61, srv.a11y.PASSWORD_ROLE)])
    monkeypatch.setattr(srv, "_census", lambda client, every_field: next(found))

    def drag(*a, press_check=None, drop_check=None, **k):
        if press_check is not None:  # the code before it had none: the drag went through
            press_check()
        login_form["input"].append(("drag",))

    monkeypatch.setattr(hinput, "drag", drag)
    with pytest.raises(srv.trust.TrustError,
                       match="the paste check refused the press right before it was delivered"):
        srv.pointer("drag", x=1, y=2, to_x=5, to_y=6, button="middle")
    assert login_form["input"] == []
