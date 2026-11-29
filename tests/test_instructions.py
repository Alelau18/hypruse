"""The server instructions fit what a client passes on.

Claude Code gives a model the first 4096 characters of a server's
instructions and drops the rest. At 4871 the default text lost the second
half of its background-mode rules in every session, and with dry run on
the DRY RUN note, which came last, was lost whole."""

import pytest

from hypruse import server as srv

DEFAULT_WS = "workspaces 99 down to 90"
LONG_WS = "HYPRUSE_AGENT_WORKSPACES=name:agent-one,name:agent-two"  # what a set variable reads as


def _variants():
    for ws in (DEFAULT_WS, LONG_WS):
        for name in ("BACKGROUND_AUTO", "BACKGROUND_GUARANTEE", "BACKGROUND_OFF"):
            body = srv.INSTRUCTIONS + getattr(srv, name).format(workspaces=ws)
            yield f"{name} ({ws[:8]})", body
            yield f"{name} + dry run ({ws[:8]})", srv.DRYRUN_NOTE + body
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
    import importlib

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
                 "global = geometry[:2] + image_pixel / scale", "any downscaling", "read that file",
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
