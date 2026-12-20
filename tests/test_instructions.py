"""The server instructions fit what a client passes on.

Claude Code gives a model the first 4096 characters of a server's
instructions and drops the rest. At 4871 the default text lost the second
half of its background-mode rules in every session, and with dry run on
the DRY RUN note, which came last, was lost whole."""

import importlib

import pytest

from hypruse import server as srv
from hypruse import skill

DEFAULT_WS = "workspaces 99 down to 90"
LONG_WS = "HYPRUSE_AGENT_WORKSPACES=name:agent-one,name:agent-two"  # what a set variable reads as


def _variants():
    for ws in (DEFAULT_WS, LONG_WS):
        for name in ("BACKGROUND_AUTO", "BACKGROUND_GUARANTEE", "BACKGROUND_OFF"):
            body = srv.INSTRUCTIONS + getattr(srv, name).format(workspaces=ws)
            yield f"{name} ({ws[:8]})", body
            yield f"{name} + dry run ({ws[:8]})", srv.DRYRUN_NOTE + body
            # file mode adds its note at the end
            yield f"{name} + dry run + file mode ({ws[:8]})", (
                srv.DRYRUN_NOTE + body + srv.FILE_MODE_NOTE)
    yield "read-only + file mode", srv.READONLY_INSTRUCTIONS + srv.FILE_MODE_NOTE
    yield "read-only", srv.READONLY_INSTRUCTIONS


@pytest.mark.parametrize("name, text", list(_variants()), ids=[n for n, _ in _variants()])
def test_every_variant_fits_what_a_client_passes_on(name, text):
    assert len(text) <= srv.INSTRUCTIONS_LIMIT, f"{name}: {len(text)} characters"


def test_a_proxy_has_room_for_its_note():
    # hypruse-sandbox runs hypruse with background mode off and puts its
    # own note in front; its tests hold the note to this room
    text = srv.DRYRUN_NOTE + srv.INSTRUCTIONS + srv.BACKGROUND_OFF
    assert len(text) + srv.PROXY_NOTE_ROOM <= srv.INSTRUCTIONS_LIMIT


def test_the_dry_run_note_comes_first(monkeypatch):
    # it overrides the rest, and the end of a long text is what gets cut
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    monkeypatch.delenv("HYPRUSE_READONLY", raising=False)
    try:
        module = importlib.reload(srv)
        assert module._instructions.startswith("DRY RUN IS ON")
        assert "Call `desktop` first" in module._instructions
    finally:
        monkeypatch.undo()
        importlib.reload(srv)


def test_the_rules_an_agent_cannot_look_up_are_all_there():
    # what each paragraph is for: a trim that drops one of these drops a rule
    common = " ".join(srv.INSTRUCTIONS.split())
    for rule in ("Call `desktop` first", "under `layers`", "not one you can see",
                 "call `click_ui` FIRST",
                 "click_ui(mark=N)", "then='ui'", "`wait_for`", "`sequence`",
                 "bare focus change", "do NOT trigger compositor binds",
                 "pass shot= with image pixels", "click from the zoom's shot",
                 "event='ui'", "since your last action", "how far delivery got",
                 "`zoom`",
                 "stable=true", "class:REGEX, title:REGEX", "pid:N", "exactly one window",
                 "an app that restarts", "SHARED with the human", "keyboard(window=...)"):
        assert rule in common, rule
    auto = " ".join(srv.BACKGROUND_AUTO.split())
    for rule in ("WARNING means the human's focus moved", "slider or field back",
                 "pointer is refused",
                 "use `click_ui` there", "screenshot can be stale", "`background=false`",
                 "agent's own workspaces"):
        assert rule in auto, rule
    sure = " ".join(srv.BACKGROUND_GUARANTEE.split())
    for rule in ("only on windows you opened", "use_bind are refused",
                 "background=false cannot override", "start a separate instance",
                 "WARNING in a result", "ask the human"):
        assert rule in sure, rule


_VARS = (
    "HYPRUSE_READONLY", "HYPRUSE_BACKGROUND", "HYPRUSE_DRYRUN", "HYPRUSE_AGENT_WORKSPACES",
    "HYPRUSE_SCREENSHOT_MODE",
)
LONG_WORKSPACES = ",".join(str(n) for n in range(99, 59, -1))  # 40 workspaces, 119 characters


@pytest.fixture
def reload_with(monkeypatch):
    def _go(env):
        for var in _VARS:
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        return importlib.reload(srv)

    yield _go
    for var in _VARS:
        monkeypatch.delenv(var, raising=False)
    importlib.reload(srv)


@pytest.mark.parametrize("readonly", [None, "1"])
@pytest.mark.parametrize("background", [None, "1", "0"])
@pytest.mark.parametrize("dryrun", [None, "1"])
@pytest.mark.parametrize("screenshot_mode", [None, "file"])
def test_instructions_fit_in_every_mode(reload_with, readonly, background, dryrun,
                                        screenshot_mode):
    env = {"HYPRUSE_AGENT_WORKSPACES": LONG_WORKSPACES}
    if readonly:
        env["HYPRUSE_READONLY"] = readonly
    if background:
        env["HYPRUSE_BACKGROUND"] = background
    if dryrun:
        env["HYPRUSE_DRYRUN"] = dryrun
    if screenshot_mode:
        env["HYPRUSE_SCREENSHOT_MODE"] = screenshot_mode
    text = reload_with(env)._instructions
    assert len(text) <= srv.INSTRUCTIONS_LIMIT, f"{len(text)} characters"


def test_the_rules_that_used_to_fall_off_the_end_arrive(reload_with):
    auto = " ".join(reload_with({})._instructions.split())  # a phrase may wrap
    assert "read its state with `ui`" in auto
    assert "`background=false` does it on the human's screen" in auto
    assert "A refusal says why" in auto
    assert "Check a press or keys with `ui`" in auto
    guarantee = " ".join(reload_with({"HYPRUSE_BACKGROUND": "1"})._instructions.split())
    assert "GUARANTEED" in guarantee
    assert "Read a hidden window's" in guarantee


def test_the_guarantee_names_every_action_it_refuses(reload_with):
    # maximize, toggle_pin and toggle_special were refused and not named, so
    # an agent learned of them only from the refusal
    mod = reload_with({"HYPRUSE_BACKGROUND": "1"})
    text = " ".join(mod._instructions.split())
    guarantee = text[text.index("GUARANTEED"):]
    for action in ("pointer", "use_bind", *mod._HYPR_TAKES_VIEW,
                   "toggle_floating with no target"):
        assert action in guarantee, action


def _hypr_guarantee(text: str) -> str:
    flat = " ".join(text.split())
    return flat[flat.index("HYPRUSE_BACKGROUND=1"):]


def test_the_hypr_docs_name_every_action_the_guarantee_refuses():
    # toggle_floating with no target was refused and named in the
    # instructions, but not in the tool's docstring or verbs.md
    verbs = (skill.packaged_dir() / "references" / "verbs.md").read_text()
    hypr_notes = verbs[verbs.index("## hypr\n"):verbs.index("## launch\n")]
    for doc in (srv.hypr.__doc__ or "", hypr_notes):
        guarantee = _hypr_guarantee(doc)
        for action in srv._HYPR_TAKES_VIEW:
            assert action in guarantee, action
        assert "toggle_floating" in guarantee
        assert "no target" in guarantee or "no `ADDR`" in guarantee


@pytest.mark.parametrize("action", ["fullscreen", "maximize"])
def test_the_guarantee_says_when_fullscreen_takes_the_focus(action):
    # on a Lua config a named window is toggled without any focus, so the
    # focus is taken only with no target, or for a named one on hyprlang
    reason = srv._HYPR_TAKES_VIEW[action]
    assert "no target" in reason and "hyprlang" in reason


def test_a_long_workspace_list_is_shortened(reload_with):
    text = reload_with({"HYPRUSE_AGENT_WORKSPACES": LONG_WORKSPACES})._instructions
    assert LONG_WORKSPACES not in text
    assert "HYPRUSE_AGENT_WORKSPACES=99,98," in text


def test_one_long_workspace_name_is_marked_as_cut(reload_with):
    # no comma to cut at: the name is truncated and says so, and it is not
    # mistaken for a list that continues
    text = reload_with({"HYPRUSE_AGENT_WORKSPACES": "name:" + "x" * 50})._instructions
    assert "HYPRUSE_AGENT_WORKSPACES=name:" in text
    assert "x" * 50 not in text
    assert ",..." not in text


@pytest.mark.parametrize("readonly", [None, "1"])
def test_inline_images_need_no_word_about_files(reload_with, readonly):
    text = " ".join(reload_with({"HYPRUSE_READONLY": readonly} if readonly else {})
                    ._instructions.split())
    assert "file path" not in text


@pytest.mark.parametrize("readonly", [None, "1"])
def test_file_mode_tells_the_agent_to_read_the_file(reload_with, readonly):
    env = {"HYPRUSE_SCREENSHOT_MODE": "file"}
    if readonly:
        env["HYPRUSE_READONLY"] = readonly
    text = " ".join(reload_with(env)._instructions.split())
    assert "Screenshots come back as file paths: read the file to see one." in text
