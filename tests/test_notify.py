"""Notify text reaches Hyprland as it was written.

It goes over the request socket as the arguments of one request, where no
character in it can start another, so nothing is stripped from it: a path in
a notice keeps its slashes.
"""

import pytest

from hypruse import hyprctl

# conftest blocks hyprctl.notify; these tests stub hyprctl._run under it
pytestmark = pytest.mark.usefixtures("real_notify")


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(hyprctl, "_run", lambda *a: calls.append(a) or "ok")
    return calls


def test_notify_keeps_ordinary_text_unchanged(monkeypatch):
    calls = _capture(monkeypatch)
    hyprctl.notify("hypruse opened org.gnome.Calculator", ms=2500, color="rgb(ff5555)")
    assert calls == [("notify", "-1", "2500", "rgb(ff5555)", "hypruse opened org.gnome.Calculator")]


def test_notify_keeps_a_path_whole(monkeypatch):
    calls = _capture(monkeypatch)
    hyprctl.notify("hypruse opened /usr/bin/foot", ms=100)
    assert calls == [("notify", "-1", "100", "0", "hypruse opened /usr/bin/foot")]


def test_a_failed_notice_never_fails_its_caller(monkeypatch):
    def down(*a):
        raise hyprctl.HyprctlError("no compositor")

    monkeypatch.setattr(hyprctl, "_run", down)
    hyprctl.notify("anything")  # best effort
