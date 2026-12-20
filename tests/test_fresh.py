"""Fresh hidden windows: a window no monitor shows gets no frames from
Hyprland, and Chromium then keeps its page out of its accessibility tree.
hypruse enrolls such a window for frames the first time it acts on or reads
it when it is the agent's own, and gives any other one frames by capturing
it: once before a read, and a few times a second for a while after an
action. Every hyprctl call, capture and tree read here is a fake."""

import threading

import pytest

from hypruse import background as bg
from hypruse import hyprctl
from hypruse import screenshot as shot
from hypruse import server as srv

HIDDEN = {"address": "0xb", "pid": 7, "at": [0, 0], "size": [800, 600], "class": "chromium",
          "title": "Docs", "workspace": {"id": 92, "name": "92"}, "stableId": "77",
          "tags": []}
HUMAN = {"address": "0xh", "pid": 9, "at": [0, 0], "size": [800, 600], "class": "kitty",
         "title": "~", "workspace": {"id": 1, "name": "1"}, "stableId": "78", "tags": []}
MONITORS = [{"name": "DP-1", "id": 0, "focused": True, "x": 0, "y": 0, "width": 1920,
             "height": 1080, "scale": 1.0, "activeWorkspace": {"id": 1, "name": "1"},
             "specialWorkspace": {"id": 0, "name": ""}}]


@pytest.fixture
def desk(monkeypatch):
    """The human on workspace 1, a browser on hidden workspace 92, and every
    dispatch recorded."""
    clients = [dict(HIDDEN), dict(HUMAN)]
    answers = {"clients": clients, "monitors": MONITORS, "activewindow": {"address": "0xh"}}
    monkeypatch.setattr(hyprctl, "query", lambda what: answers[what])
    dispatched = []
    monkeypatch.setattr(hyprctl, "dispatch", lambda *a: dispatched.append(a))
    return {"clients": clients, "dispatched": dispatched, "answers": answers}


# --- the enrollment itself ------------------------------------------------------


def test_enroll_sets_render_unfocused_then_tags_the_window(desk):
    assert bg.enroll("0xb") is True
    assert desk["dispatched"] == [
        ("setprop", "address:0xb", "render_unfocused", "1"),
        # the tag change makes Hyprland re-read the window's rules, which is
        # when the frames start; the property alone waits for a title change
        ("tagwindow", "+hypruse-fresh", "address:0xb"),
    ]
    assert bg.enrolled({"address": "0xb"})


def test_enroll_on_a_lua_session_is_two_lua_dispatches(monkeypatch, lua_session):
    seen = []
    monkeypatch.setattr(hyprctl, "_run", lambda *a: seen.append(a) or "ok")
    assert bg.enroll("0xb") is True
    assert seen == [
        ("dispatch", 'hl.dsp.window.set_prop({ prop = "render_unfocused", value = "1", '
                     'window = "address:0xb" })'),
        ("dispatch", 'hl.dsp.window.tag({ tag = "+hypruse-fresh", window = "address:0xb" })'),
    ]


def test_a_refused_property_is_remembered_and_tags_nothing(monkeypatch):
    calls = []

    def refuse(*a):
        calls.append(a)
        raise hyprctl.HyprctlError("prop not found")

    monkeypatch.setattr(hyprctl, "dispatch", refuse)
    assert bg.enroll("0xb") is False
    assert bg.unenrollable("0xb") and not bg.enrolled({"address": "0xb"})
    assert [c[0] for c in calls] == ["setprop"]


@pytest.mark.parametrize("tags,expect", [
    (["hypruse-fresh"], True), (["hypruse-fresh*"], True),
    # calm() set render_unfocused before its tag
    (["hypruse-agent*"], True), (["hypruse-owned"], False), ([], False)])
def test_an_earlier_process_enrollment_is_read_from_the_tag(tags, expect):
    assert bg.enrolled({"address": "0xz", "tags": tags}) is expect


# --- when hypruse enrolls -------------------------------------------------------


def test_a_hidden_window_is_enrolled_once_per_process(desk, real_freshen):
    srv._freshen(desk["clients"][0])
    srv._freshen(desk["clients"][0])
    assert desk["dispatched"] == [
        ("setprop", "address:0xb", "render_unfocused", "1"),
        ("tagwindow", "+hypruse-fresh", "address:0xb"),
    ]


def test_enrolling_leaves_focus_on_activate_and_the_calm_tag_alone(desk, real_freshen):
    srv._freshen(desk["clients"][0])
    sent = " ".join(" ".join(c) for c in desk["dispatched"])
    assert "focus_on_activate" not in sent and "hypruse-agent" not in sent


def test_a_window_on_screen_is_not_enrolled(desk, real_freshen):
    srv._freshen(desk["clients"][1])
    assert desk["dispatched"] == []
    assert not bg.enrolled(desk["clients"][1])


def test_a_window_already_tagged_is_not_asked_again(desk, real_freshen, monkeypatch):
    asked = []
    monkeypatch.setattr(hyprctl, "query", lambda what: asked.append(what) or MONITORS)
    srv._freshen({**HIDDEN, "tags": ["hypruse-fresh*"]})
    assert desk["dispatched"] == [] and asked == []


def test_a_window_hyprland_refused_is_not_asked_again(desk, real_freshen):
    bg._unenrollable.add("0xb")
    srv._freshen(desk["clients"][0])
    assert desk["dispatched"] == []


@pytest.mark.parametrize("mode", ["readonly", "dryrun"])
def test_read_only_and_dry_run_enroll_nothing(desk, real_freshen, monkeypatch, mode):
    if mode == "readonly":
        monkeypatch.setattr(srv, "READONLY", True)
    else:
        monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    srv._freshen(desk["clients"][0])
    assert desk["dispatched"] == []


def test_a_window_outside_the_confinement_is_not_enrolled(desk, real_freshen, monkeypatch):
    def outside(client):
        raise srv.trust.TrustError("outside the agent's confinement scope")

    monkeypatch.setattr(srv.trust, "guard_client", outside)
    srv._freshen(desk["clients"][0])
    assert desk["dispatched"] == []


def test_a_failed_enrollment_never_fails_the_call(desk, real_freshen, monkeypatch):
    def broken(what):
        raise hyprctl.HyprctlError("compositor went quiet")

    monkeypatch.setattr(hyprctl, "query", broken)
    srv._freshen(desk["clients"][0])  # raises nothing
    assert desk["dispatched"] == []


# --- the tools that enroll ------------------------------------------------------


@pytest.fixture
def freshened(monkeypatch):
    seen = []
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: seen.append(client["address"]))
    return seen


def _tree(monkeypatch, reads):
    """A window whose tree answers each find_elements with the next of
    `reads`: (elements, report)."""
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.a11y, "connect", lambda: object())
    monkeypatch.setattr(srv.a11y, "app_for_pid", lambda *a: ("b", "/root"))
    monkeypatch.setattr(srv.a11y, "window_frame", lambda *a, **k: ("b", "/frame"))
    monkeypatch.setattr(srv, "_proven_frame", lambda bus, client, app: ("b", "/frame"))
    calls = []
    answers = iter(reads)

    def find(*a, **k):
        calls.append(k)
        elements, report = next(answers)
        k["report"].update(report)
        return elements, False

    monkeypatch.setattr(srv.a11y, "find_elements", find)
    return calls


def _el(name, y=100, **extra):
    return {"role": "link", "name": name, "extent": (10, y, 80, 20), "clickable": True,
            "svc": "b", "path": f"/{name}", **extra}


def test_ui_enrolls_a_hidden_window_before_reading_it(desk, freshened, monkeypatch):
    calls = _tree(monkeypatch, [([_el("Docs")], {})])
    srv.ui(window="0xb")
    assert freshened == ["0xb"] and len(calls) == 1


def test_a_hidden_window_screenshot_is_enrolled_first(desk, freshened, monkeypatch):
    order = []
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: order.append("enroll"))
    monkeypatch.setattr(srv, "_deliver_capture",
                        lambda *a, **k: order.append("capture") or ["image"])
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    srv.screenshot(window="0xb")
    assert order == ["enroll", "capture"]


def test_click_ui_enrolls_before_it_looks_the_control_up(desk, monkeypatch):
    order = []
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: order.append("enroll"))
    monkeypatch.setattr(srv, "_ui_read", lambda *a, **k: order.append("read") or "no tree")
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.trust, "guard_seat", lambda: None)
    srv.click_ui(name="Docs", window="0xb")
    assert order[:2] == ["enroll", "read"]


def test_click_ui_by_mark_enrolls_the_marked_window(desk, monkeypatch):
    seen = []
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: seen.append(client["address"]))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.trust, "guard_seat", lambda: None)
    monkeypatch.setattr(srv, "_last_marks", {
        "window": "0xb", "class": "chromium", "ts": srv.time.time(), "size": [800, 600],
        "items": {1: {"dx": 10, "dy": 10, "label": "link 'Docs'", "role": "link"}}})
    monkeypatch.setattr(srv, "_click_in_background", lambda *a: "pressed")
    monkeypatch.delenv("HYPRUSE_BACKGROUND")
    assert srv.click_ui(mark=1) == "pressed"
    assert seen == ["0xb"]


def test_keyboard_in_the_background_enrolls_its_window(desk, monkeypatch):
    order = []
    monkeypatch.setattr(srv, "_freshen",
                        lambda client, **_: order.append(("enroll", client["address"])))
    monkeypatch.setattr(srv, "_keyboard_in_background",
                        lambda client, *a: order.append(("keys", client["address"])) or "sent")
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv.trust, "guard_seat", lambda: None)
    monkeypatch.delenv("HYPRUSE_BACKGROUND")
    assert srv.keyboard("key", keys="Return", window="0xb") == "sent"
    assert order == [("enroll", "0xb"), ("keys", "0xb")]


def test_a_background_scroll_enrolls_its_window(desk, monkeypatch):
    order = []
    monkeypatch.setattr(srv, "_freshen",
                        lambda client, **_: order.append(("enroll", client["address"])))
    monkeypatch.setattr(srv, "_scroll_in_background",
                        lambda client, *a: order.append(("scroll", client["address"])) or "done")
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.delenv("HYPRUSE_BACKGROUND")
    assert srv.pointer("scroll", scroll_dy=2, window="0xb") == "done"
    assert order == [("enroll", "0xb"), ("scroll", "0xb")]


def test_a_scroll_on_the_humans_window_enrolls_nothing(desk, monkeypatch):
    seen = []
    monkeypatch.setattr(srv, "_freshen", lambda client, **_: seen.append(client["address"]))
    monkeypatch.setattr(srv, "_scroll_target", lambda window, sh, background: (HUMAN, False))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)

    def stop():
        raise RuntimeError("the pointer path, past the background branch")

    monkeypatch.setattr(srv.trust, "guard_seat", stop)
    with pytest.raises(RuntimeError, match="past the background branch"):
        srv.pointer("scroll", scroll_dy=2, window="0xh")
    assert seen == []


# --- the placeholder page: one capture, one more read ---------------------------


@pytest.fixture
def wakes(monkeypatch):
    seen = []
    monkeypatch.setattr(shot, "wake", lambda c: seen.append(c["address"]) or True)
    monkeypatch.setattr(srv, "_WAKE_SETTLE", 0)
    return seen


def test_a_hidden_page_not_in_the_tree_is_woken_once_and_read_again(desk, wakes, monkeypatch):
    calls = _tree(monkeypatch, [([], {"placeholder": True}), ([_el("Docs")], {})])
    out = srv.ui(window="0xb")
    assert wakes == ["0xb"] and len(calls) == 2
    assert [e["name"] for e in out if "name" in e] == ["Docs"]
    assert not any("accessibility tree yet" in str(e.get("note", "")) for e in out)


def test_a_page_still_missing_after_the_capture_is_said_and_never_polled(desk, wakes,
                                                                         monkeypatch):
    calls = _tree(monkeypatch, [([], {"placeholder": True}), ([], {"placeholder": True})])
    out = srv.ui(window="0xb")
    assert wakes == ["0xb"] and len(calls) == 2  # one capture, one more read
    assert isinstance(out, str)
    assert "the page has not reached the accessibility tree yet" in out
    assert "wait_for(event='ui')" in out


def test_a_page_missing_on_screen_is_not_captured(desk, wakes, monkeypatch):
    desk["answers"]["monitors"] = [{**MONITORS[0], "activeWorkspace": {"id": 92, "name": "92"}}]
    calls = _tree(monkeypatch, [([_el("Back")], {"placeholder": True})])
    out = srv.ui(window="0xb", name="Back")
    assert wakes == [] and len(calls) == 1
    assert out[-1] == {"note": srv._UNDELIVERED}


def test_a_read_of_a_missing_page_is_not_pressed_from(desk, wakes, monkeypatch):
    _tree(monkeypatch, [([_el("Back")], {"placeholder": True})] * 2)
    with srv._kept_reads():
        srv._ui_read("0xb", name="Back")
    assert srv._ui_memory == {}


def test_the_wake_capture_is_of_the_window_alone(monkeypatch):
    args = []
    monkeypatch.setattr(shot, "_grim", lambda a, timeout: args.append((a, timeout)) or b"\xff\xd8")
    assert shot.wake(HIDDEN) is True
    # its own surface, never a crop of the screen, and not for grim's ten seconds
    assert args == [(["-t", "jpeg", "-T", "77"], shot.WAKE_TIMEOUT)] and shot.WAKE_TIMEOUT <= 2


def test_no_wake_capture_without_a_window_id_or_under_a_lock(monkeypatch):
    args = []
    monkeypatch.setattr(shot, "_grim", lambda a, **k: args.append(a) or b"")
    assert shot.wake({**HIDDEN, "stableId": ""}) is False
    monkeypatch.setattr(shot.trust, "session_locked", lambda: "hyprlock")
    assert shot.wake(HIDDEN) is False
    assert args == []


def test_a_failed_wake_capture_reads_once(desk, monkeypatch):
    monkeypatch.setattr(shot, "wake", lambda c: False)
    calls = _tree(monkeypatch, [([], {"placeholder": True})])
    out = srv.ui(window="0xb")
    assert len(calls) == 1 and "has not reached the accessibility tree" in out


# --- the fallback where Hyprland will not enroll --------------------------------


class _Feed:
    alive = True

    def __init__(self, items):
        self.items = items
        self.waited = []

    def wait(self, mark, pick, timeout):
        self.waited.append((mark, timeout))
        return pick([i for i in self.items if i[0] > mark])


@pytest.fixture
def fed(monkeypatch, desk):
    def install(items):
        feed = _Feed(items)
        monkeypatch.setattr(srv, "_live_feed", lambda: feed)
        monkeypatch.setattr(srv, "_feed", {"feed": feed, "mark": (feed, 5), "used": set()})
        monkeypatch.setattr(srv, "_spawn", lambda run: run())  # at once, not on a thread
        return feed

    return install


def test_after_a_background_action_the_new_title_brings_one_capture(fed, wakes):
    feed = fed([(6, "windowtitlev2", {"address": "0xb", "title": "Release notes"})])
    bg._unenrollable.add("0xb")
    assert srv._acted("pressed link 'Release notes'", "none", window="0xb",
                      fallback=False) == "pressed link 'Release notes'"
    assert feed.waited == [(5, srv._WAKE_TITLE_S)]  # events since the action started
    assert wakes == ["0xb"]


def test_another_windows_title_brings_no_capture(fed, wakes):
    fed([(6, "windowtitlev2", {"address": "0xh", "title": "vim"}),
         (4, "windowtitlev2", {"address": "0xb", "title": "from before the action"})])
    bg._unenrollable.add("0xb")
    srv._acted("pressed", "none", window="0xb", fallback=False)
    assert wakes == []


def test_an_enrolled_window_needs_no_fallback(fed, wakes):
    feed = fed([(6, "windowtitlev2", {"address": "0xb", "title": "Release notes"})])
    srv._acted("pressed", "none", window="0xb", fallback=False)
    assert feed.waited == [] and wakes == []


def test_without_the_server_feed_there_is_no_fallback(monkeypatch, wakes):
    bg._unenrollable.add("0xb")
    started = []
    monkeypatch.setattr(srv, "_spawn", started.append)
    srv._acted("pressed", "none", window="0xb", fallback=False)  # no feed in a unit test
    assert started == [] and wakes == []


def test_the_fallback_runs_off_the_call(fed, monkeypatch, wakes):
    fed([])
    started = []
    monkeypatch.setattr(srv, "_spawn", started.append)
    bg._unenrollable.add("0xb")
    srv._acted("pressed", "none", window="0xb", fallback=False)
    assert len(started) == 1 and wakes == []  # the reply does not wait for the title


def test_a_dry_run_starts_no_fallback(fed, monkeypatch, wakes):
    feed = fed([(6, "windowtitlev2", {"address": "0xb", "title": "x"})])
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    bg._unenrollable.add("0xb")
    srv._acted("DRY RUN", "none", window="0xb", fallback=False)
    assert feed.waited == []


def test_unshown_reads_only_the_workspaces_on_screen():
    assert shot.unshown(HIDDEN, MONITORS) is True
    assert shot.unshown(HUMAN, MONITORS) is False
    special = [{**MONITORS[0], "specialWorkspace": {"id": -98, "name": "special:x"}}]
    assert shot.unshown({**HIDDEN, "workspace": {"id": -98, "name": "special:x"}},
                        special) is False


# --- whose windows are kept drawing -----------------------------------------------

PARKED = dict(HIDDEN, address="0xp", stableId="79", workspace={"id": 5, "name": "5"})


def test_a_read_sets_nothing_on_a_hidden_window_that_is_not_the_agents(desk, real_freshen):
    # one the human parked on a workspace of theirs: enrolling cannot be
    # undone, and it would draw at misc:render_unfocused_fps until it closes.
    # It is captured once instead, so that the read is of what it holds now
    desk["clients"].append(dict(PARKED))
    srv._freshen(dict(PARKED))
    assert desk["dispatched"] == [] and not bg.enrolled(PARKED)
    assert real_freshen == {"captures": ["0xp"], "pumps": []}


def test_an_action_on_a_hidden_window_that_is_not_the_agents_pumps_it_and_sets_nothing(
        desk, real_freshen):
    desk["clients"].append(dict(PARKED))
    srv._freshen(dict(PARKED), acting=True)
    assert desk["dispatched"] == [] and not bg.enrolled(PARKED)
    # one capture before the action, then the pump
    assert real_freshen["captures"] == ["0xp"] and len(real_freshen["pumps"]) == 1
    assert "0xp" in srv._pumps


def test_an_action_enrolls_a_hidden_window_of_the_agents(desk, real_freshen):
    srv._freshen(dict(HIDDEN), acting=True)  # workspace 92, inside the default 99-90
    assert desk["dispatched"][0] == ("setprop", "address:0xb", "render_unfocused", "1")
    assert real_freshen == {"captures": [], "pumps": []}


def test_a_read_enrolls_a_window_the_agent_opened_wherever_it_is(desk, real_freshen, monkeypatch):
    desk["clients"].append(dict(PARKED))
    monkeypatch.setattr(srv.trust, "_owned", {hyprctl.window_key(PARKED)})
    srv._freshen(dict(PARKED))
    assert desk["dispatched"][0] == ("setprop", "address:0xp", "render_unfocused", "1")


def test_a_read_enrolls_a_window_on_a_workspace_of_the_agents(desk, real_freshen):
    srv._freshen(dict(HIDDEN))  # workspace 92, inside the default 99-90
    assert desk["dispatched"][0] == ("setprop", "address:0xb", "render_unfocused", "1")


def test_click_ui_enrolls_as_an_action(desk, monkeypatch):
    seen = []
    monkeypatch.setattr(srv, "_freshen", lambda client, acting=False: seen.append(acting))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv, "_ui_read", lambda *a, **k: "no tree")
    srv.click_ui(name="Docs", window="0xb")
    assert seen == [True]


@pytest.fixture
def how(monkeypatch):
    """How each call enrolled its window: True as an action, False as a read."""
    seen = []
    monkeypatch.setattr(srv, "_freshen", lambda client, acting=False: seen.append(acting))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.delenv("HYPRUSE_BACKGROUND")
    return seen


def test_the_reads_enroll_as_reads(desk, how, monkeypatch):
    monkeypatch.setattr(srv, "_tree_frame", lambda client: "no tree")
    monkeypatch.setattr(srv, "_deliver_capture", lambda *a, **k: ["image"])
    srv.ui(window="0xb")
    srv.screenshot(window="0xb")
    srv.wait_for("ui", match="Docs", window="0xb", timeout_s=1)
    assert how == [False, False, False]


def test_keyboard_scroll_and_click_enroll_as_actions(desk, how, monkeypatch):
    monkeypatch.setattr(srv, "_keyboard_in_background", lambda client, *a: "sent")
    monkeypatch.setattr(srv, "_scroll_in_background", lambda client, *a: "done")
    monkeypatch.setattr(srv, "_ui_read", lambda *a, **k: "no tree")
    srv.keyboard("type", text="x", window="0xb")
    srv.pointer("scroll", scroll_dy=1, window="0xb")
    srv.click_ui(name="Docs", window="0xb")
    assert how == [True, True, True]


# --- captures instead of enrollment: a hidden window that is not enrolled -----------


@pytest.fixture
def parked(desk, real_freshen):
    """A hidden window of the human's, and what real_freshen records."""
    desk["clients"].append(dict(PARKED))
    return real_freshen


def test_a_pump_captures_until_its_time_is_up(parked):
    srv._freshen(dict(PARKED), acting=True)
    assert srv._pump_tick("0xp") and srv._pump_tick("0xp")
    assert parked["captures"] == ["0xp"] * 3
    srv._pumps["0xp"][0] = 0.0  # its time is up
    assert srv._pump_tick("0xp") is False and "0xp" not in srv._pumps
    assert parked["captures"] == ["0xp"] * 3  # and no capture after it


def test_another_action_keeps_the_one_pump_going_and_adds_no_capture(parked):
    srv._freshen(dict(PARKED), acting=True)
    srv._pumps["0xp"][0] -= 3  # three seconds later
    late = srv._pumps["0xp"][0]
    srv._freshen(dict(PARKED), acting=True)  # a sequence's next step
    assert len(parked["pumps"]) == 1 and parked["captures"] == ["0xp"]
    assert srv._pumps["0xp"][0] > late


def test_a_read_just_after_a_capture_adds_none_and_a_later_one_does(parked):
    srv._freshen(dict(PARKED), acting=True)
    srv._freshen(dict(PARKED))  # as click_ui's own lookup, right after
    assert parked["captures"] == ["0xp"]
    srv._captured["0xp"] -= 1  # a second later
    srv._freshen(dict(PARKED))
    assert parked["captures"] == ["0xp", "0xp"] and len(parked["pumps"]) == 1


def test_click_ui_captures_once_for_its_action_and_its_lookup(desk, real_freshen, monkeypatch):
    desk["clients"].append(dict(PARKED, address="0xc"))
    monkeypatch.setattr(srv.safety, "touch", lambda *a: None)
    monkeypatch.setattr(srv, "_tree_frame", lambda client: "no tree")
    srv.click_ui(name="Docs", window="0xc")
    assert real_freshen["captures"] == ["0xc"] and len(real_freshen["pumps"]) == 1


def test_the_end_of_an_action_keeps_a_running_pump_going_and_starts_none(parked):
    srv._acted("pressed", "none", window="0xp", fallback=False)
    assert srv._pumps == {} and parked["pumps"] == []
    srv._freshen(dict(PARKED), acting=True)
    srv._pumps["0xp"][0] -= 4  # a slow action: four of its five seconds are gone
    late = srv._pumps["0xp"][0]
    srv._acted("pressed", "none", window="0xp", fallback=False)
    assert srv._pumps["0xp"][0] > late and len(parked["pumps"]) == 1


def test_a_real_pump_thread_captures_and_ends_by_itself(parked, monkeypatch):
    threads = []

    def spawn(run):
        threads.append(threading.Thread(target=run, daemon=True))
        threads[-1].start()

    monkeypatch.setattr(srv, "_spawn", spawn)
    monkeypatch.setattr(srv, "_PUMP_HZ", 200.0)
    monkeypatch.setattr(srv, "_PUMP_S", 0.05)
    srv._freshen(dict(PARKED), acting=True)
    threads[0].join(5)
    assert not threads[0].is_alive() and srv._pumps == {}
    assert len(threads) == 1 and len(parked["captures"]) >= 3


def test_a_pump_whose_thread_cannot_start_is_not_kept(parked, monkeypatch):
    def no_thread(run):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(srv, "_spawn", no_thread)
    srv._freshen(dict(PARKED), acting=True)  # raises nothing
    assert srv._pumps == {} and parked["captures"] == ["0xp"]


@pytest.mark.parametrize("why", ["closed", "shown", "enrolled", "locked"])
def test_a_pump_ends_when_its_window_can_no_longer_be_captured(parked, desk, monkeypatch, why):
    srv._freshen(dict(PARKED), acting=True)
    if why == "closed":
        desk["clients"].pop()
    elif why == "shown":
        desk["answers"]["monitors"] = [{**MONITORS[0], "activeWorkspace": {"id": 5, "name": "5"}}]
    elif why == "enrolled":
        desk["clients"][-1]["tags"] = ["hypruse-fresh"]
    else:
        monkeypatch.setattr(shot, "wake", lambda c: False)  # as under a lock screen
    assert srv._pump_tick("0xp") is True  # one miss is not the end
    assert srv._pump_tick("0xp") is False and "0xp" not in srv._pumps
    assert parked["captures"] == ["0xp"]


def test_a_first_capture_that_cannot_be_made_starts_no_pump(parked, monkeypatch):
    monkeypatch.setattr(shot, "wake", lambda c: False)
    srv._freshen(dict(PARKED), acting=True)
    assert parked["pumps"] == [] and srv._pumps == {}


def test_the_pumps_thread_sleeps_between_captures_and_ends_with_it(parked, monkeypatch):
    srv._freshen(dict(PARKED), acting=True)
    naps, ticks = [], iter([True, True, False])
    monkeypatch.setattr(srv.time, "sleep", naps.append)
    monkeypatch.setattr(srv, "_pump_tick", lambda address: next(ticks))
    parked["pumps"][0]()  # the thread's loop, run here
    assert naps == [1 / srv._PUMP_HZ] * 3


def test_read_only_mode_captures_before_a_read_and_sets_nothing(desk, real_freshen, monkeypatch):
    monkeypatch.setattr(srv, "READONLY", True)
    srv._freshen(desk["clients"][0])  # the agent's own, which is enrolled otherwise
    assert desk["dispatched"] == [] and real_freshen["captures"] == ["0xb"]


def test_a_dry_run_captures_nothing(parked, monkeypatch):
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    srv._freshen(dict(PARKED), acting=True)
    assert parked == {"captures": [], "pumps": []}


def test_a_window_hyprland_would_not_enroll_is_captured_instead(desk, real_freshen):
    bg._unenrollable.add("0xb")
    srv._freshen(desk["clients"][0])
    assert desk["dispatched"] == [] and real_freshen["captures"] == ["0xb"]


def test_a_window_on_screen_is_neither_captured_nor_pumped(desk, real_freshen):
    srv._freshen(desk["clients"][1], acting=True)
    assert real_freshen == {"captures": [], "pumps": []}


def test_a_window_outside_the_confinement_is_not_captured(parked, monkeypatch):
    def outside(client):
        raise srv.trust.TrustError("outside the agent's confinement scope")

    monkeypatch.setattr(srv.trust, "guard_client", outside)
    srv._freshen(dict(PARKED), acting=True)
    assert parked == {"captures": [], "pumps": []}


def test_a_ui_wait_on_a_window_that_is_not_enrolled_captures_before_each_read(
        desk, real_freshen, monkeypatch):
    desk["clients"].append(dict(PARKED, address="0xc"))  # (a wait takes a real address)
    calls = _tree(monkeypatch, [([], {}), ([], {}), ([_el("Saved")], {})])
    monkeypatch.setattr(srv, "_UI_WAIT_STEP", 0)
    out = srv.wait_for("ui", match="Saved", window="0xc", timeout_s=5)
    assert out["name"] == "Saved" and len(calls) == 3
    # the wait is the window's pump while it lasts: one capture per read
    assert real_freshen["captures"] == ["0xc"] * 3


def test_a_ui_wait_in_a_dry_run_captures_nothing(desk, real_freshen, monkeypatch):
    desk["clients"].append(dict(PARKED, address="0xc"))
    _tree(monkeypatch, [([], {}), ([_el("Saved")], {})])
    monkeypatch.setattr(srv, "_UI_WAIT_STEP", 0)
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    srv.wait_for("ui", match="Saved", window="0xc", timeout_s=5)
    assert real_freshen["captures"] == []


def test_a_ui_wait_on_an_enrolled_window_captures_nothing(desk, real_freshen, monkeypatch):
    _tree(monkeypatch, [([], {}), ([_el("Saved")], {})])
    monkeypatch.setattr(srv, "_UI_WAIT_STEP", 0)
    assert srv.wait_for("ui", match="Saved", window="0xb", timeout_s=5)["name"] == "Saved"
    assert real_freshen["captures"] == [] and bg.enrolled(desk["clients"][0])
