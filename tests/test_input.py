import math
from itertools import pairwise

import pytest

from hypruse import input as hinput


def test_parse_combo_mods_and_key():
    assert hinput.parse_combo("ctrl+shift+t") == (["ctrl", "shift"], "t")
    assert hinput.parse_combo("super+enter") == (["logo"], "Return")
    assert hinput.parse_combo("Alt+F4") == (["alt"], "F4")
    assert hinput.parse_combo("esc") == ([], "Escape")
    assert hinput.parse_combo("q") == ([], "q")


def test_parse_combo_bare_modifier_tap():
    assert hinput.parse_combo("super") == (["logo"], None)


def test_parse_combo_passes_unknown_keysyms_through():
    assert hinput.parse_combo("XF86AudioPlay") == ([], "XF86AudioPlay")


def test_parse_combo_accepts_keysym_names_and_single_characters():
    for name in ("XF86AudioPlay", "Page_Up", "KP_Add", "F5"):
        assert hinput.parse_combo(name) == ([], name)
    assert hinput.parse_combo("f5") == ([], "F5")
    assert hinput.parse_combo("ctrl+shift+t") == (["ctrl", "shift"], "t")
    assert hinput.parse_combo("super") == (["logo"], None)
    assert hinput.parse_combo(";") == ([], ";")
    assert hinput.parse_combo("ctrl+/") == (["ctrl"], "/")


@pytest.mark.parametrize("combo", ["ctrl+x/--batch;dispatch exec true", "x;y", "Return;", "a b",
                                   "code:10", "x/hyprpaper"])
def test_parse_combo_refuses_a_key_that_is_not_a_keysym_name(combo):
    with pytest.raises(hinput.InputError, match="is not a key name"):
        hinput.parse_combo(combo)


def test_parse_combo_rejects_garbage():
    with pytest.raises(hinput.InputError):
        hinput.parse_combo("")
    with pytest.raises(hinput.InputError, match="unknown modifier"):
        hinput.parse_combo("banana+t")


# keys that carry a Hyprland window selector after a comma (F1, F10, F49):
# on the Lua config manager the text after the comma used to become
# sendshortcut's window field and send the key to whatever it named
SELECTOR_KEYS = ["x, active", "Return, active", "z, title:WIN_B|", "x, class:^kitty$|\\",
                 "alt+F4, active", "ctrl+a, class:^(kitty)$|", "Return, class:.*polkit.*|",
                 "Page Up", "x\\", "Return,", "a|b"]


@pytest.mark.parametrize("combo", SELECTOR_KEYS)
def test_parse_combo_refuses_a_key_that_is_not_a_key_name(combo):
    with pytest.raises(hinput.InputError, match="not a key name"):
        hinput.parse_combo(combo)


def test_parse_combo_keeps_punctuation_keys_and_keysym_names():
    # one character is a key whatever it is: the background path maps it to
    # its keysym name ("comma", "bar") through the layout before Hyprland
    assert hinput.parse_combo("ctrl+,") == (["ctrl"], ",")
    assert hinput.parse_combo("shift+|") == (["shift"], "|")
    assert hinput.parse_combo("KP_Enter") == ([], "KP_Enter")
    assert hinput.parse_combo("ctrl+dead_acute") == (["ctrl"], "dead_acute")


def test_combo_to_wtype_args_press_release_order():
    args = hinput.combo_to_wtype_args(["ctrl", "shift"], "t")
    assert args == ["-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"]
    assert hinput.combo_to_wtype_args(["logo"], None) == ["-M", "logo", "-m", "logo"]


def test_click_validates_before_touching_compositor():
    with pytest.raises(hinput.InputError, match="both x and y"):
        hinput.click(x=100)  # y missing, must fail before any socket use
    with pytest.raises(hinput.InputError, match="unknown button"):
        hinput.click(button="laser")


def test_scroll_requires_a_direction():
    with pytest.raises(hinput.InputError, match="non-zero"):
        hinput.scroll()


class FakeVP:
    # not on a named seat, so positioning falls back to the compositor the
    # way it does in a default single-seat session (see input.move)
    on_named_seat = False

    def __init__(self):
        self.events = []
        self.nudges = []

    def button(self, button, state):
        self.events.append((button, state))

    def nudge(self, direction=1):  # move() follows each warp with one
        self.nudges.append(direction)
        self.events.append("nudge" if direction == 1 else ("nudge", direction))

    def move_to(self, x, y, origin=None):
        self.events.append(("move_to", x, y))


def test_drag_tracks_and_clears_held_button(monkeypatch):
    vp = FakeVP()
    seen = []
    monkeypatch.setattr(hinput, "_vp", vp)
    # every path move observes the flag: this is what a SIGTERM landing
    # mid-drag would see, so it must read "left" for the entire hold
    monkeypatch.setattr(hinput, "move", lambda x, y: seen.append(hinput._held_button))
    monkeypatch.setattr(hinput.time, "sleep", lambda s: None)
    hinput.drag(0, 0, 10, 10)
    from hypruse.wire import PRESSED, RELEASED

    assert vp.events == [("left", PRESSED), ("left", RELEASED)]
    assert hinput._held_button is None
    assert len(seen) == 1 + hinput.DRAG_MIN_STEPS  # the placement move + the path
    assert seen[1:] == ["left"] * hinput.DRAG_MIN_STEPS  # tracked through the whole hold


def test_concurrent_drags_never_interleave(monkeypatch):
    # MCP hosts can issue tool calls in parallel and sync tools run on
    # worker threads: the seat lock must keep each drag's press/move/release
    # atomic on the shared virtual pointer
    import threading

    from hypruse.wire import PRESSED, RELEASED

    vp = FakeVP()
    monkeypatch.setattr(hinput, "_vp", vp)
    monkeypatch.setattr(hinput.hyprctl, "dispatch", lambda *a: None)
    monkeypatch.setattr(hinput.time, "sleep", lambda s: None)
    threads = [threading.Thread(target=lambda: hinput.drag(0, 0, 5, 5)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    buttons = [s for e in vp.events if isinstance(e, tuple) for s in e[1:]]
    assert buttons == [PRESSED, RELEASED] * 4


def test_release_held_releases_mid_drag_state(monkeypatch):
    # the state a SIGTERM would see if it lands between press and release
    from hypruse.wire import RELEASED

    vp = FakeVP()
    monkeypatch.setattr(hinput, "_vp", vp)
    monkeypatch.setattr(hinput, "_held_button", "left")
    hinput.release_held()
    assert vp.events == [("left", RELEASED)]
    assert hinput._held_button is None
    hinput.release_held()  # idempotent: nothing held, nothing sent
    assert vp.events == [("left", RELEASED)]


# --- motion apps can see ----------------------------------------------------


@pytest.fixture
def seat(monkeypatch):
    """A default-seat pointer with the compositor's warp recorded."""
    vp = FakeVP()
    log = vp.events
    monkeypatch.setattr(hinput, "_vp", vp)
    monkeypatch.setattr(
        hinput.hyprctl, "dispatch", lambda *a: log.append(("warp", *a[1:])) if a[0] == "movecursor"
        else log.append(a)
    )
    monkeypatch.setattr(hinput.time, "sleep", lambda s: log.append(("sleep", s)))
    monkeypatch.delenv("HYPRUSE_POINTER_NUDGE", raising=False)
    return vp


def test_a_warp_is_followed_by_real_motion(seat):
    # XWayland and Wine games never see a warp; the wiggle after it is what
    # makes hover work there
    hinput.move(10.4, 20.6)
    assert seat.events == [("warp", "10", "21"), "nudge"]


def test_the_nudge_can_be_turned_off(seat, monkeypatch):
    monkeypatch.setenv("HYPRUSE_POINTER_NUDGE", "0")
    hinput.move(1, 2)
    assert seat.events == [("warp", "1", "2")]


def test_a_named_seat_moves_by_motion_and_needs_no_nudge(seat, monkeypatch):
    monkeypatch.setattr(seat, "on_named_seat", True, raising=False)
    hinput.move(5, 6)
    assert seat.events == [("move_to", 5, 6)]


def test_a_failed_nudge_does_not_fail_the_move(seat, monkeypatch):
    # the cursor is already where it was asked to be
    def broken(direction=1):
        raise hinput.WireError("gone")

    monkeypatch.setattr(seat, "nudge", broken)
    monkeypatch.setattr(hinput, "VirtualPointer", FakeVP)  # the reconnect attempt
    hinput.move(1, 2)
    assert ("warp", "1", "2") in seat.events


def test_every_drag_step_is_warp_plus_motion_and_ends_on_target(seat):
    from hypruse.wire import PRESSED, RELEASED

    hinput.drag(0, 0, 0.3, 10, steps=3, duration_ms=300)
    ev = [e for e in seat.events if not (isinstance(e, tuple) and e[0] == "sleep")]
    assert ev == [
        ("warp", "0", "0"), "nudge",
        ("left", PRESSED),
        ("warp", "0", "3"), "nudge",
        ("warp", "0", "7"), "nudge",
        ("warp", "0", "10"), "nudge",
        ("left", RELEASED),
    ]
    # the path is paced over the duration: 3 pauses of 100 ms, between the
    # holds after the press and before the release
    pauses = [e[1] for e in seat.events if isinstance(e, tuple) and e[0] == "sleep"]
    assert pauses[-5:] == [hinput.DRAG_HOLD_S, *[pytest.approx(0.1)] * 3, hinput.DRAG_HOLD_S]


def test_a_drag_ends_exactly_at_its_target(monkeypatch):
    seen = []
    monkeypatch.setattr(hinput, "_vp", FakeVP())
    monkeypatch.setattr(hinput, "move", lambda x, y: seen.append((x, y)))
    monkeypatch.setattr(hinput.time, "sleep", lambda s: None)
    hinput.drag(0.1, 0.1, 0.3, 0.7, steps=7)
    assert seen[-1] == (0.3, 0.7)  # not 0.30000000000000004
    assert len(seen) == 8


def test_a_drag_that_fails_midway_still_releases(seat, monkeypatch):
    from hypruse.wire import PRESSED, RELEASED

    calls = {"n": 0}
    real = hinput.move

    def flaky(x, y):
        calls["n"] += 1
        if calls["n"] == 3:
            raise hinput.hyprctl.HyprctlError("compositor went away")
        real(x, y)

    monkeypatch.setattr(hinput, "move", flaky)
    with pytest.raises(hinput.hyprctl.HyprctlError):
        hinput.drag(0, 0, 10, 10)
    buttons = [e for e in seat.events if isinstance(e, tuple) and e[0] == "left"]
    assert buttons == [("left", PRESSED), ("left", RELEASED)]
    assert hinput._held_button is None


@pytest.mark.parametrize(
    ("kw", "msg"),
    [({"steps": 0}, "steps"), ({"steps": 101}, "steps"), ({"steps": 2.5}, "steps"),
     ({"duration_ms": -1}, "duration_ms"), ({"duration_ms": 5001}, "duration_ms")],
)
def test_drag_bounds_are_checked_before_any_input(seat, kw, msg):
    with pytest.raises(hinput.InputError, match=msg):
        hinput.drag(0, 0, 1, 1, **kw)
    assert seat.events == []


EDGE = [{"name": "DP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0},
        {"name": "DP-2", "x": 1920, "y": 0, "width": 1920, "height": 540, "scale": 1.0}]


def test_the_nudge_goes_inward_at_the_layouts_right_edge(seat, monkeypatch):
    # +1 would be clamped and -1 kept: the move would end a pixel short
    queries = []
    monkeypatch.setattr(hinput.hyprctl, "query", lambda w: queries.append(w) or EDGE)
    hinput.move(3839, 100)
    hinput.move(1919, 800)  # DP-2 is shorter: nothing right of here at y=800
    hinput.move(1919, 100)  # DP-2 continues the layout: outward is fine
    hinput.move(10, 10)
    nudges = [e for e in seat.events if e == "nudge" or isinstance(e, tuple)
              and e[0] == "nudge"]
    assert nudges == [("nudge", -1), ("nudge", -1), "nudge", "nudge"]
    assert queries == ["monitors"]  # cached across a burst of moves


def test_an_unreadable_layout_nudges_the_usual_way(seat):
    hinput.move(3839, 100)  # conftest: no compositor to ask
    assert seat.events[-1] == "nudge"


def test_an_f_key_takes_only_ascii_digits():
    assert hinput.parse_combo("F12") == ([], "F12")
    with pytest.raises(hinput.InputError, match="not a key name"):
        hinput.parse_combo("F٤")  # ARABIC-INDIC DIGIT FOUR: isdigit() but no key


# F9, V14, V15: the caller's guards run again at the moment of delivery,
# under the seat lock, and a refusal delivers nothing (a drag: no drop)


class _Pointer:
    def __init__(self, log):
        self.log = log

    def click(self, button, count=1):
        self.log.append(("click", button))

    def button(self, button, state):
        self.log.append(("button", button, state))

    def scroll(self, dy=0.0, dx=0.0):
        self.log.append(("scroll", dy, dx))


@pytest.fixture
def pointer_log(monkeypatch):
    log = []
    monkeypatch.setattr(hinput, "move", lambda x, y: log.append(("move", x, y)))
    monkeypatch.setattr(hinput, "_with_pointer", lambda fn: fn(_Pointer(log)))
    monkeypatch.setattr(hinput.time, "sleep", lambda s: None)
    monkeypatch.setattr(hinput, "_held_button", None)
    return log


def _refuse():
    assert hinput._seat_lock._is_owned()  # the same lock as the event it gates
    raise RuntimeError("a dialog mapped over the point")


@pytest.mark.parametrize("deliver", [
    lambda c: hinput.click(5, 6, precheck=c),
    lambda c: hinput.button_down(5, 6, precheck=c),
    lambda c: hinput.scroll(dy=1, x=5, y=6, precheck=c),
    lambda c: hinput.drag(5, 6, 9, 9, steps=2, press_check=c),  # review of d181d77
])
def test_a_refusal_at_delivery_sends_no_event(pointer_log, deliver):
    with pytest.raises(RuntimeError, match="mapped over"):
        deliver(_refuse)
    assert pointer_log == [("move", 5, 6)]  # the cursor went there, nothing was pressed
    assert hinput.held_down() is None


def test_a_drop_refused_at_delivery_is_released_back_where_it_started(pointer_log):
    with pytest.raises(RuntimeError, match="mapped over"):
        hinput.drag(1, 2, 9, 9, steps=2, drop_check=_refuse)
    assert pointer_log[-2:] == [("move", 1, 2), ("button", "left", hinput.RELEASED)]
    assert ("button", "left", hinput.PRESSED) in pointer_log
    assert hinput.held_down() is None  # never left held


def test_a_drop_that_passes_is_released_at_the_target(pointer_log):
    hinput.drag(1, 2, 9, 9, steps=2, drop_check=lambda: None)
    assert pointer_log[-2:] == [("move", 9, 9), ("button", "left", hinput.RELEASED)]


def _holding_left(monkeypatch):
    """A `pointer down` of the left button, as button_down leaves it."""
    monkeypatch.setattr(hinput, "_held_button", "left")
    monkeypatch.setattr(hinput, "_down", "left")


def test_a_release_refused_at_the_point_goes_back_before_releasing(pointer_log, monkeypatch):
    # review of d30e11c: pointer up at a point is the drop of a paced drag
    _holding_left(monkeypatch)
    monkeypatch.setattr(hinput.hyprctl, "cursor_pos", lambda: (40, 50))
    with pytest.raises(RuntimeError, match="mapped over"):
        hinput.button_up(5, 6, precheck=_refuse)
    assert pointer_log == [("move", 5, 6), ("move", 40, 50), ("button", "left", hinput.RELEASED)]


def test_a_release_with_no_known_way_back_is_refused_before_moving(pointer_log, monkeypatch):
    def unreadable():
        raise hinput.hyprctl.HyprctlError("no compositor")

    _holding_left(monkeypatch)
    monkeypatch.setattr(hinput.hyprctl, "cursor_pos", unreadable)
    with pytest.raises(hinput.InputError, match="nothing was released"):
        hinput.button_up(5, 6, precheck=lambda: None)
    assert pointer_log == [] and hinput.held_down() == "left"


def test_a_cancelled_drop_that_cannot_go_back_says_where_it_was_released(pointer_log,
                                                                       monkeypatch):
    moves = []

    def move(x, y):
        moves.append((x, y))
        if (x, y) == (1, 2) and len(moves) > 1:  # moving back to the start fails
            raise hinput.WireError("compositor gone")
        pointer_log.append(("move", x, y))

    monkeypatch.setattr(hinput, "move", move)
    with pytest.raises(hinput.InputError, match="released at the drop point"):
        hinput.drag(1, 2, 9, 9, steps=2, drop_check=_refuse)
    assert pointer_log[-1] == ("button", "left", hinput.RELEASED)
    assert hinput.held_down() is None


def _seats(monkeypatch, names, wanted):
    """_resolve_seat against a compositor advertising these wl_seats."""
    from hypruse import wire

    vp = wire.VirtualPointer.__new__(wire.VirtualPointer)
    vp._registry, vp._next_id = 2, 3
    sent = []
    vp._send = lambda *a: sent.append(a)

    def roundtrip():
        for oid, name in zip(sorted(vp._seat_names), names, strict=True):
            vp._seat_names[oid] = name

    vp._roundtrip = roundtrip
    monkeypatch.setenv(wire.SEAT_ENV, wanted)
    globals_seen = [(10 + i, wire.SEAT_INTERFACE, 9) for i in range(len(names))]
    return vp._resolve_seat(globals_seen)


def test_naming_a_compositors_only_seat_is_its_default(monkeypatch):
    # V33: on Hyprland HYPRUSE_SEAT=Hyprland named the human's own seat, and
    # tracked motion there drifted from the point the guards checked
    import warnings

    with warnings.catch_warnings(record=True) as caught:  # not pytest.warns: it re-emits
        warnings.simplefilter("always")  # whatever else a collection turns up meanwhile
        assert _seats(monkeypatch, ["Hyprland"], "Hyprland") == 0
    assert any(w.category is RuntimeWarning and "only seat" in str(w.message) for w in caught)


def test_a_second_seat_is_used_when_named(monkeypatch):
    assert _seats(monkeypatch, ["seat0", "agent"], "agent") == 4  # the second bound id


def test_a_second_seats_cursor_starts_at_the_layouts_corner():
    # review of 311df10: the sweep parks it at the layout's top-left, which is
    # (0, 0) only when a monitor sits there
    from hypruse import wire

    vp = wire.VirtualPointer.__new__(wire.VirtualPointer)
    vp._pos, moves = None, []
    vp.move = lambda dx, dy: moves.append((dx, dy))
    vp.move_to(100, 50, origin=lambda: (-1920.0, 0.0))
    assert moves[-1] == (2020.0, 50.0) and vp._pos == (100.0, 50.0)
    vp.move_to(110, 50, origin=lambda: pytest.fail("read only for the first sweep"))
    assert moves[-1] == (10.0, 0.0)


def _monitor(x, y, w=1920, h=1080):
    return {"x": x, "y": y, "width": w, "height": h, "scale": 1.0, "transform": 0}


@pytest.mark.parametrize("monitors, corner", [
    ([_monitor(0, 0), _monitor(1920, 0)], (0.0, 0.0)),
    ([_monitor(1920, 0), _monitor(-1920, 0)], (-1920.0, 0.0)),
])
def test_the_layouts_corner_is_where_a_monitor_sits(monkeypatch, monitors, corner):
    monkeypatch.setattr(hinput.hyprctl, "query", lambda what: monitors)
    assert hinput._layout_origin() == corner


def test_a_layout_with_no_monitor_at_its_corner_refuses_to_guess(monkeypatch):
    # an L shape: the clamp could leave the cursor at either monitor's edge
    monkeypatch.setattr(hinput.hyprctl, "query",
                        lambda what: [_monitor(0, 200), _monitor(1920, 0)])
    with pytest.raises(hinput.InputError, match="cannot be known"):
        hinput._layout_origin()


def test_a_named_seat_on_an_l_shaped_layout_is_not_moved_at_all(monkeypatch):
    # review of 30549e9: pins input.move's origin wiring, which a fake pointer
    # that swallows `origin` did not
    from hypruse import wire

    vp = wire.VirtualPointer.__new__(wire.VirtualPointer)
    vp._seat, vp._pos, motion = 7, None, []  # a seat of its own, its cursor not found yet
    vp.move = lambda dx, dy: motion.append((dx, dy))
    monkeypatch.setattr(hinput, "_vp", vp)
    dispatched = []
    monkeypatch.setattr(hinput.hyprctl, "dispatch", lambda *a: dispatched.append(a))
    monkeypatch.setattr(hinput.hyprctl, "query",
                        lambda what: [_monitor(0, 200), _monitor(1920, 0)])
    with pytest.raises(hinput.InputError, match="cannot be known"):
        hinput.move(100, 300)
    assert motion == [] and dispatched == []


# --- drag pacing ---------------------------------------------------------------

EPS = 1e-9  # float sums of the step interval are not exact


class Clock:
    """time.monotonic and time.sleep for a drag, without real waiting: the
    clock advances only when the drag sleeps or a move costs time. Every
    sleep records the held button, which is what a SIGTERM landing in that
    wait would see."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []  # (started at, held button)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.sleeps.append((self.now, hinput._held_button))
        self.now += seconds


def _timed_drag(monkeypatch, x1, y1, x2, y2, move_cost=0.0):
    """Run a real drag on fakes; return its events as (kind, time, point)."""
    from hypruse.wire import PRESSED

    clock = Clock()
    events = []

    class TimedVP(FakeVP):
        def button(self, button, state):
            super().button(button, state)
            events.append(("press" if state == PRESSED else "release", clock.now, None))

    def move(x, y):
        events.append(("move", clock.now, (x, y)))
        clock.now += move_cost

    monkeypatch.setattr(hinput, "_vp", TimedVP())
    monkeypatch.setattr(hinput, "move", move)
    monkeypatch.setattr(hinput.time, "sleep", clock.sleep)
    monkeypatch.setattr(hinput.time, "monotonic", clock.monotonic)
    hinput.drag(x1, y1, x2, y2)
    return events, clock


def _between_press_and_release(events):
    kinds = [kind for kind, _, _ in events]
    return events[kinds.index("press") + 1 : kinds.index("release")]


def test_drag_holds_after_the_press_and_before_the_release(monkeypatch):
    # Firefox's HTML5 drag and drop needs time after the press to start its
    # drag, and time after the last move for the drop target to accept it:
    # Hyprland cancels a drop that no offer has accepted at the release
    events, _ = _timed_drag(monkeypatch, 100, 100, 400, 100)
    assert events[0] == ("move", 0.0, (100, 100))  # placed before the press
    press = next(e for e in events if e[0] == "press")
    release = next(e for e in events if e[0] == "release")
    path = _between_press_and_release(events)
    assert {kind for kind, _, _ in path} == {"move"}
    assert path[0][1] - press[1] >= hinput.DRAG_HOLD_S - EPS
    assert release[1] - path[-1][1] >= hinput.DRAG_HOLD_S - EPS
    assert path[-1][2] == (400, 100)


def test_drag_steps_are_spaced_and_last_at_least_200_ms(monkeypatch):
    events, _ = _timed_drag(monkeypatch, 0, 0, 30, 0)  # short: the minimum step count
    times = [t for _, t, _ in _between_press_and_release(events)]
    assert len(times) == hinput.DRAG_MIN_STEPS
    assert min(b - a for a, b in pairwise(times)) >= hinput.DRAG_STEP_S - EPS
    assert times[-1] - times[0] >= 0.2 - EPS


def test_a_slow_compositor_call_is_not_padded_with_a_step_wait(monkeypatch):
    # every step is a compositor call: when the call alone outlasts the step
    # interval the drag adds no wait on top, so a long drag stays short
    events, _ = _timed_drag(monkeypatch, 0, 0, 30, 0, move_cost=0.03)
    times = [t for _, t, _ in _between_press_and_release(events)]
    assert max(b - a for a, b in pairwise(times)) == pytest.approx(0.03)


def test_every_wait_inside_a_drag_sees_the_held_button(monkeypatch):
    # the kill switch can land in the hold before the release too, and
    # release_held only releases a button it can see
    events, clock = _timed_drag(monkeypatch, 0, 0, 100, 0)
    press = next(t for kind, t, _ in events if kind == "press")
    release = next(t for kind, t, _ in events if kind == "release")
    held = [button for t, button in clock.sleeps if press <= t < release]
    assert len(held) >= hinput.DRAG_MIN_STEPS  # both holds and the step waits
    assert set(held) == {"left"}
    assert hinput._held_button is None


@pytest.mark.parametrize(
    "to,steps",
    [
        ((0, 0), 21),  # pressed and held in place still takes the minimum
        ((30, 0), 21),  # short: 21 steps of under 10 px
        ((300, 400), 50),  # 500 px: 10 px steps
        ((3000, 0), 100),  # long: capped, so the steps grow instead of the time
    ],
)
def test_drag_path(to, steps):
    path = hinput.drag_path(0, 0, *to)
    assert len(path) == steps
    assert path[-1] == to  # exactly the target, not a float near it
    points = [(0, 0), *path]
    longest = max(math.dist(a, b) for a, b in pairwise(points))
    allowed = max(hinput.DRAG_STEP_PX, math.dist((0, 0), to) / hinput.DRAG_MAX_STEPS)
    assert longest <= allowed + EPS


def test_a_failed_move_mid_drag_still_releases_the_button(monkeypatch):
    from hypruse.wire import PRESSED, RELEASED

    vp = FakeVP()
    calls = []

    def move(x, y):
        calls.append((x, y))
        if len(calls) == 5:  # the placement, then the fourth path step
            raise hinput.hyprctl.HyprctlError("the compositor went away")

    monkeypatch.setattr(hinput, "_vp", vp)
    monkeypatch.setattr(hinput, "move", move)
    monkeypatch.setattr(hinput.time, "sleep", lambda s: None)
    with pytest.raises(hinput.hyprctl.HyprctlError, match="went away"):
        hinput.drag(0, 0, 300, 0)
    assert vp.events == [("left", PRESSED), ("left", RELEASED)]
    assert hinput._held_button is None


# A number of two or more digits is a keycode to Hyprland, and one from 272
# up a mouse button: keyboard(keys="272") was a left click past every
# pointer guard, so a caller's key is never a bare number
@pytest.mark.parametrize("combo", ["38", "272", "ctrl+38", "00"])
def test_parse_combo_refuses_a_number_of_more_than_one_digit(combo):
    with pytest.raises(hinput.InputError, match="keycode"):
        hinput.parse_combo(combo)


@pytest.mark.parametrize("name", ["5", "F5", "3270_Duplicate", "U20AC"])
def test_parse_combo_still_takes_a_digit_and_names_with_digits(name):
    assert hinput.parse_combo(name) == ([], name)


@pytest.mark.parametrize("combo,shown", [("ctl+hunter2", "'ctl'"), ("a+b", "at part 1")])
def test_an_unknown_modifier_is_named_without_the_rest_of_the_combo(combo, shown):
    # the key after it can be a typed character, and the journal keeps the error
    with pytest.raises(hinput.InputError, match="unknown modifier") as err:
        hinput.parse_combo(combo)
    assert shown in str(err.value)
    assert combo not in str(err.value) and "hunter2" not in str(err.value)
    assert "'b'" not in str(err.value)


def test_a_wtype_timeout_does_not_carry_the_command_line(monkeypatch):
    # subprocess.TimeoutExpired's message is the whole argv, the key included,
    # and the server writes an error's traceback to the client's log
    def hang(argv, **kw):
        raise hinput.subprocess.TimeoutExpired(cmd=argv, timeout=15)

    monkeypatch.setattr(hinput.shutil, "which", lambda name: "/usr/bin/wtype")
    monkeypatch.setattr(hinput.subprocess, "run", hang)
    with pytest.raises(hinput.InputError) as err:
        hinput._wtype(["-k", "h"])
    assert str(err.value) == "wtype timed out after 15 s"
    assert err.value.__cause__ is None and err.value.__suppress_context__
