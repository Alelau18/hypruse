"""What the review of the upstream 0.17.0 merge found, each as the case
that failed: a shot's point checked unrounded, a window the agent was told
about reported again by the kept event feed, a scroll aimed at a window
landing on another, and the smaller ones."""

import pytest
import test_a11y as T
from conftest import REAL_NOTE_CLIENTS

from hypruse import a11y, shots, trust
from hypruse import server as srv


class FakeFeed:
    def __init__(self):
        self.items = []
        self.alive = True

    @property
    def seq(self):
        return self.items[-1][0] if self.items else 0

    def push(self, name, **payload):
        self.items.append((self.seq + 1, name, payload))

    def complete_since(self, mark):
        return True

    def since(self, mark):
        return [i for i in self.items if i[0] > mark]

    def wait(self, mark, pick, timeout):
        return pick([i for i in self.items if i[0] > mark])

    def close(self):
        self.alive = False


@pytest.fixture
def feed(monkeypatch):
    fake = FakeFeed()
    monkeypatch.setattr(srv, "_KEEP_FEED", True)
    monkeypatch.setattr(srv, "_feed", {"feed": None, "mark": None, "used": set()})
    monkeypatch.setattr(srv.events, "EventFeed", lambda: fake)
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    return fake


def act(feed, *events_):
    def body():
        for name, payload in events_:
            feed.push(name, **payload)
        return "acted"

    return srv._acting(body)()


W = {"address": "0xd", "class": "foot", "title": "foot", "workspace": {"id": 1, "name": "1"},
     "mapped": True, "pid": 5, "stableId": "77"}
OPEN = ("openwindow", {"address": "0xd", "workspace": "1", "class": "foot", "title": "foot"})


def _desk(monkeypatch, *clients):
    monkeypatch.setattr(srv.hyprctl, "query", lambda cmd: list(clients) if cmd == "clients" else {})
    monkeypatch.setattr(srv, "_known_clients", set())


# --- a window the agent was told about is no news to a later wait ----------------


@pytest.mark.parametrize("match", ["foot", ""], ids=["filtered", "unfiltered"])
def test_a_launched_window_is_not_reported_again_by_the_feed(feed, monkeypatch, match):
    _desk(monkeypatch, W)
    act(feed, OPEN)  # launch: its window maps during the call
    srv._learn_client(W)  # and its result names the window
    assert srv.wait_for("window_open", match=match, timeout_s=1).startswith("timeout")


def test_a_window_a_sequences_wait_reported_is_not_reported_by_the_next_wait(feed, monkeypatch):
    _desk(monkeypatch, W)

    class Stream:
        def wait_for(self, *a, **k):
            return None

    act(feed, OPEN)  # the sequence's click step opened the window
    step = {"op": "wait_for", "event": "window_open", "match": "foot"}
    assert srv._seq_wait_for(Stream(), [OPEN], step, 10)["address"] == "0xd"
    assert srv.wait_for("window_open", match="foot", timeout_s=1).startswith("timeout")


def test_a_window_desktop_listed_is_not_reported_by_the_next_wait(feed, monkeypatch):
    _desk(monkeypatch, W)
    act(feed, OPEN)
    REAL_NOTE_CLIENTS()  # what desktop does: every window it lists is seen
    assert srv.wait_for("window_open", match="foot", timeout_s=1).startswith("timeout")


def test_a_wait_answered_from_the_feed_is_not_answered_again(feed, monkeypatch):
    _desk(monkeypatch)  # the pre-check sees no window: the feed answers
    act(feed, OPEN)
    assert srv.wait_for("window_open", match="foot", timeout_s=1)["already"] is True
    assert srv.wait_for("window_open", match="foot", timeout_s=1).startswith("timeout")


def test_a_new_window_at_the_address_a_told_one_left_is_reported(feed, monkeypatch):
    _desk(monkeypatch)
    act(feed)  # the feed is open
    srv._tell(["0xd"])  # the agent knows the window at 0xd
    act(feed, ("closewindow", {"address": "0xd"}), OPEN)  # it closed; a new one took 0xd
    out = srv.wait_for("window_open", match="foot", timeout_s=1)
    assert out["address"] == "0xd" and out["already"] is True


def test_a_title_wait_still_sees_a_window_the_agent_knows(feed, monkeypatch):
    _desk(monkeypatch, W)
    act(feed)
    srv._tell(["0xd"])
    act(feed, ("windowtitlev2", {"address": "0xd", "title": "foot: done"}))
    assert srv.wait_for("title_change", match="done", timeout_s=1)["already"] is True


def test_a_window_close_is_not_answered_by_an_earlier_windows_close(feed, monkeypatch):
    # Hyprland gives a closed window's address to a later one
    _desk(monkeypatch, dict(W, **{"class": "dlg"}))
    act(feed, ("closewindow", {"address": "0xd"}))  # the old window at 0xd closed
    assert srv.wait_for("window_close", match="dlg", timeout_s=1).startswith("timeout")


# --- the pointer ------------------------------------------------------------------

MONITORS = [{"name": "eDP-1", "id": 0, "x": 0, "y": 0, "width": 3840, "height": 2160,
             "scale": 2.0, "focused": True, "activeWorkspace": {"id": 1, "name": "1"},
             "specialWorkspace": {"id": 0}}]
APP = {"address": "0xa1", "class": "app", "at": [100, 50], "size": [800, 600], "mapped": True,
       "workspace": {"id": 1, "name": "1"}, "monitor": 0, "stableId": "18000010", "pid": 10}
HIDDEN = {"address": "0xb2", "class": "browser", "title": "page", "pid": 11, "mapped": True,
          "workspace": {"id": 2, "name": "2"}, "at": [100, 50], "size": [800, 600],
          "monitor": 0, "stableId": "18000011"}


@pytest.fixture
def screen(monkeypatch):
    state = {"clients": [dict(APP), dict(HIDDEN)], "monitors": MONITORS,
             "activewindow": {"address": APP["address"]}}
    monkeypatch.setattr(srv.hyprctl, "batch_query", lambda cmds: [state[c] for c in cmds])
    monkeypatch.setattr(srv.hyprctl, "query", lambda what: state[what])
    monkeypatch.setattr(srv.hyprctl, "cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.trust, "covering_layer", lambda x, y: None)
    monkeypatch.setattr(srv.trust, "remember_seat_after", lambda **k: "")
    seen = {"guards": [], "sent": []}
    monkeypatch.setattr(srv.trust, "guard_pointer",
                        lambda x, y, a: seen["guards"].append((x, y)))
    monkeypatch.setattr(srv.hinput, "click", lambda x, y, **k: seen["sent"].append((x, y)))
    monkeypatch.setattr(srv.hinput, "scroll", lambda **k: seen["sent"].append((k["x"], k["y"])))
    return seen


def test_a_shots_point_reaches_the_guards_as_the_pixel_the_cursor_goes_to(screen, monkeypatch):
    monkeypatch.setattr(srv.trust, "other_window_at", lambda x, y, a: None)
    (x, y), (w, h) = APP["at"], APP["size"]
    sh = shots.add(kind="window", origin=(x, y), size=(w, h), scale=2.0, image=(1600, 1200),
                   window=APP["address"], stable_id=APP["stableId"], window_rect=(x, y, w, h),
                   monitor="eDP-1", views=shots.views_of(MONITORS, (x, y, w, h)), raw=())
    # image pixel 1599 of a scale 2 shot is logical 899.5: the last pixel
    # of the window, or the first one outside it
    srv.pointer("click", x=1599, y=10, shot=sh.id)
    assert screen["sent"] and all(isinstance(v, int) for v in screen["sent"][0])
    assert set(screen["guards"]) == {screen["sent"][0]}


@pytest.mark.parametrize(("mode", "background"), [("0", None), ("", False)])
def test_a_scroll_aimed_at_a_hidden_window_never_goes_to_what_is_on_screen(
        screen, monkeypatch, mode, background):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", mode)
    with pytest.raises(trust.TrustError, match="is not on screen.*nothing was scrolled"):
        srv.pointer("scroll", scroll_dy=3, window=HIDDEN["address"], background=background)
    assert screen["sent"] == []


def test_a_scroll_aimed_at_a_covered_point_of_a_window_is_refused(screen, monkeypatch):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "0")
    cover = {"address": "0xc3", "class": "popup"}
    monkeypatch.setattr(srv.trust, "other_window_at", lambda x, y, a: cover)
    with pytest.raises(trust.TrustError, match="is under popup"):
        srv.pointer("scroll", scroll_dy=3, window=APP["address"])
    assert screen["sent"] == []


def test_a_scroll_aimed_at_a_point_off_its_window_is_refused(screen, monkeypatch):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "0")
    with pytest.raises(ValueError, match="is not on 0xa1"):
        srv.pointer("scroll", scroll_dy=3, window=APP["address"], x=5, y=5)


def test_a_scroll_aimed_at_the_humans_own_window_turns_the_wheel_at_its_middle(
        screen, monkeypatch):
    monkeypatch.setenv("HYPRUSE_BACKGROUND", "0")
    monkeypatch.setattr(srv.trust, "other_window_at", lambda x, y, a: None)
    assert srv.pointer("scroll", scroll_dy=3, window=APP["address"]).startswith("scroll ok")
    assert screen["sent"] == [(500, 350)]


def test_a_selector_on_pointer_says_when_its_window_is_new(monkeypatch):
    clients = [dict(APP), dict(HIDDEN, **{"class": "htop"})]
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.hyprctl, "query",
                        lambda cmd: clients if cmd == "clients" else {"address": "0xa1"})
    monkeypatch.setattr(srv, "_note_clients", REAL_NOTE_CLIENTS)
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: None)
    monkeypatch.setattr(srv, "_scroll_in_background", lambda *a: srv._acted("scrolled", "none"))
    monkeypatch.setattr(srv, "_known_clients", set())  # the agent has seen nothing
    out = srv.pointer("scroll", scroll_dy=1, window="class:htop", background=True)
    assert "matched 0xb2" in out and "was not there at the agent's previous call" in out


def test_the_strict_seat_guard_is_not_asked_for_a_background_scroll(monkeypatch):
    def moved():
        raise trust.TrustError("the seat changed")

    monkeypatch.setattr(srv.trust, "guard_seat", moved)
    with pytest.raises(Exception) as refused:  # past the seat guard: no bus in a unit test
        srv._scroll_in_background(dict(HIDDEN), None, None, 1, 0, "", "none", False)
    assert "the seat changed" not in str(refused.value)


# --- a sequence's checks ----------------------------------------------------------


def test_a_step_may_name_the_active_window_where_its_tool_takes_it(monkeypatch):
    monkeypatch.setattr(srv.hyprctl, "batch_query", lambda cmds: [[], [dict(APP)]])
    srv._check_steps([{"op": "click_ui", "name": "OK", "window": "active"},
                      {"op": "pointer", "action": "scroll", "scroll_dy": 1, "window": "active"}])
    with pytest.raises(ValueError, match="step 0: 'active' is not a window address"):
        srv._check_steps([{"op": "keyboard", "action": "key", "keys": "enter",
                           "window": "active"}])


def test_the_first_pass_reads_no_value_before_its_type_is_checked():
    # "false" is False once the step is checked against wait_for's types
    step = {"op": "wait_for", "event": "window_open", "gone": "false"}
    srv._check_structure([step])
    assert srv._checked_step(step)["gone"] is False
    with pytest.raises(ValueError, match="unknown event"):
        srv._check_structure([{"op": "wait_for", "event": "nope"}])


# --- the accessibility readers ----------------------------------------------------


def test_an_infinite_count_reads_as_unreadable():
    assert a11y._count([float("inf")]) == -1


def test_an_infinite_action_count_does_not_escape_a_name_search():
    bus = T.OneOdd(T._form(), "NActions", [float("inf")])
    found, _ = a11y.find_elements(bus, "app", "/root", name="row")
    assert found == []  # the row's action could not be counted: not offered


def test_an_infinite_child_count_does_not_escape_a_qt_walk():
    nodes = T._form()
    nodes[("app", "/frame")]["role"] = 31  # a list container
    bus = T.OneOdd(nodes, "ChildCount", [float("inf")])
    bus.toolkits["app"] = "Qt"
    a11y.find_elements(bus, "app", "/root")  # raises nothing


def test_a_parent_on_another_apps_connection_is_never_asked():
    nodes = {("app", "/e"): {"role": 62, "name": "", "children": [],
                             "parent": ["victim", "/combo"]},
             ("victim", "/combo"): {"role": 11, "name": "Secret", "children": []}}
    bus = T.FakeBus(nodes)
    bus.pids = {"app": 100, "victim": 200}
    asked = []
    orig = bus.call
    bus.call = lambda s, *a: asked.append(s) or orig(s, *a)
    owner = a11y.Owner(bus, "app", 100)
    assert a11y.parent_role(bus, "app", "/e", owner=owner) == -1
    assert a11y.parent_name(bus, "app", "/e", owner=owner) == ""
    assert "victim" not in asked
