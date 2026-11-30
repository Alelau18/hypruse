"""Layer kinds for the Quickshell-era shells, checked against their source.

A namespace counts as holding the keyboard only when the shell creates the
surface on open and destroys it on close. An always-mapped surface must
never count, or every keystroke on that shell would be refused.
"""

import json
from pathlib import Path

import pytest

from hypruse import hyprctl, trust

CASES = json.loads((Path(__file__).parent / "fixtures" / "shell-layers.json").read_text())


def _layers(*namespaces):
    return {"DP-1": {"levels": {"3": [
        {"namespace": ns, "x": 0, "y": 0, "w": 1920, "h": 1080} for ns in namespaces
    ]}}}


@pytest.mark.parametrize("case", CASES, ids=[c["namespace"] for c in CASES])
def test_each_shell_namespace_gets_its_kind(case):
    assert hyprctl.layer_kind(case["namespace"]) == case["kind"]


def test_no_always_mapped_surface_counts_as_holding_the_keyboard():
    persistent = [c for c in CASES if c["lifecycle"] == "persistent"]
    assert len(persistent) >= 8  # the fixture must keep covering them
    grabbing = [c["namespace"] for c in persistent
                if hyprctl.layer_kind(c["namespace"]) in hyprctl.KEYBOARD_GRABBING_KINDS]
    assert grabbing == []


def test_typing_is_refused_while_a_noctalia_panel_holds_the_keyboard(monkeypatch):
    monkeypatch.setattr(trust.hyprctl, "query", lambda cmd: _layers("noctalia-panel"))
    with pytest.raises(trust.TrustError, match="authentication prompt"):
        trust.guard_keyboard_layer(False, False)


def test_allow_auth_lets_an_intended_entry_through_a_noctalia_panel(monkeypatch):
    monkeypatch.setattr(trust.hyprctl, "query", lambda cmd: _layers("noctalia-panel"))
    assert "noctalia-panel" in trust.guard_keyboard_layer(False, True)


def test_a_click_under_a_noctalia_panel_is_refused(monkeypatch):
    monkeypatch.setattr(trust.hyprctl, "query", lambda cmd: _layers("noctalia-panel"))
    with pytest.raises(trust.TrustError, match="covered by the panel layer"):
        trust.guard_covering_layer(500, 500)


@pytest.mark.parametrize(
    "namespace",
    ["quickshell:overview", "dms:spotlight", "caelestia-area-picker", "omarchy-shutdown"],
)
def test_keys_for_a_window_are_refused_while_a_shell_launcher_is_open(monkeypatch, namespace):
    monkeypatch.setattr(trust.hyprctl, "query", lambda cmd: _layers(namespace))
    with pytest.raises(trust.TrustError, match="holds the keyboard grab"):
        trust.guard_keyboard_layer(True, False)


def test_always_mapped_shell_layers_do_not_block_typing(monkeypatch):
    monkeypatch.setattr(
        trust.hyprctl, "query",
        lambda cmd: _layers("caelestia-drawers", "quickshell:bar", "dms:bar", "omarchy-dock"),
    )
    # caelestia-drawers holds the launcher too, so it is noted, never refused
    note = trust.guard_keyboard_layer(True, False)
    assert "caelestia-drawers" in note
    assert not any(ns in note for ns in ("quickshell:bar", "dms:bar", "omarchy-dock"))
    monkeypatch.setattr(
        trust.hyprctl, "query", lambda cmd: _layers("quickshell:bar", "dms:bar", "omarchy-dock"),
    )
    assert trust.guard_keyboard_layer(True, False) == ""


def test_noctalia_kinds():
    # its two panel names may hold the polkit prompt; the widget editors take
    # the keyboard only on demand and are noted, never refused
    assert hyprctl.layer_kind("noctalia-panel") == "panel"
    assert hyprctl.layer_kind("noctalia-attached-panel") == "panel"
    assert hyprctl.layer_kind("noctalia-panel-click-shield") == "launcher"
    assert hyprctl.layer_kind("noctalia-overview-launcher") == "launcher"
    for ns in ("noctalia-desktop-widgets-editor", "noctalia-lockscreen-widgets-editor"):
        kind = hyprctl.layer_kind(ns)
        assert kind == "editor"
        assert kind not in hyprctl.KEYBOARD_GRABBING_KINDS | hyprctl.KEYBOARD_QUIET_KINDS
        assert kind not in hyprctl.FOCUS_STEALING_KINDS | hyprctl.AUTH_LIKE_KINDS
    assert {"panel"} <= hyprctl.FOCUS_STEALING_KINDS & hyprctl.KEYBOARD_GRABBING_KINDS
    assert "panel" in hyprctl.AUTH_LIKE_KINDS
    for ns, kind in [("noctalia-dock", "bar"), ("noctalia-osd", "notifications"),
                     ("noctalia-screen-corner-tl", "decoration"),
                     ("noctalia-backdrop", "decoration"), ("noctalia-idle-grace", "decoration")]:
        assert hyprctl.layer_kind(ns) == kind
