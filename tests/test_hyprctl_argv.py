"""Arguments are words of a request, never more requests.

Every request goes to Hyprland's socket as the bytes the hyprctl binary
would write, and the binary is never run: so "/--batch" or a ';' inside an
argument stays text, and no argument sits in a child process's argv. The one
thing refused is a NUL byte, which no request can carry; that refusal is a
RequestRefused, told apart from a failed call.
"""

import pytest

from hypruse import hyprctl

# the shapes a second command could take inside an argument: a dispatcher
# argument, an exec command, a keyword value, and the end of notify text
PAYLOADS = [
    ("dispatch", "tagwindow", "x/--batch;dispatch exec true", "address:0xa"),
    ("dispatch", "exec", "foot /--batch;dispatch exec true"),
    ("keyword", "general:gaps_in", "5/--batch"),
    ("notify", "-1", "100", "0", "/--batch"),
]


@pytest.fixture
def sent(monkeypatch):
    """Every request _run builds is kept, and answered ok, never sent."""
    requests = []

    def record(request, what, batch=False):
        requests.append(request)
        return "ok"

    monkeypatch.setattr(hyprctl, "_request", record)
    return requests


@pytest.mark.parametrize("args", PAYLOADS)
def test_the_batch_token_in_an_argument_stays_text(sent, args):
    assert hyprctl._run(*args) == "ok"
    assert sent == ["/" + " ".join(args)]  # one request, not a [[BATCH]]


@pytest.mark.parametrize(
    "command", ["nvim ~/.config/hypr/hyprpaper.conf", "/usr/bin/hyprsunset -t 4000"]
)
def test_the_other_routing_tokens_are_left_alone(sent, command):
    assert hyprctl._run("dispatch", "exec", command) == "ok"
    assert sent == [f"/dispatch exec {command}"]


def test_the_batch_flag_itself_still_makes_a_batch(sent):
    hyprctl._run("--batch", "j/clients;j/monitors")
    assert sent == ["[[BATCH]]j/clients;j/monitors"]


def test_the_refusal_has_its_own_class_and_is_still_a_hyprctl_error():
    with pytest.raises(hyprctl.RequestRefused) as exc:
        hyprctl.refuse_argument("foot\0rm -rf ~")
    assert isinstance(exc.value, hyprctl.HyprctlError)  # every existing handler still catches it
    assert hyprctl.refuse_argument("foot /--batch;exec true") is None


def test_dispatch_does_not_re_probe_the_config_manager_after_a_refusal(sent):
    # nothing was sent, so a config manager change cannot explain the failure
    with pytest.raises(hyprctl.RequestRefused, match="NUL"):
        hyprctl.dispatch("exec", "foot\0dispatch exec true")
    assert sent == []  # not even `-j status`
    assert hyprctl._provider == hyprctl.HYPRLANG  # the cached probe is kept


def test_a_nul_byte_is_a_refusal_on_both_config_managers(sent):
    # a launch command or a workspace name from the agent can carry one
    with pytest.raises(hyprctl.RequestRefused, match="NUL"):
        hyprctl._run("dispatch", "exec", "foot\0rm -rf ~")
    with pytest.raises(hyprctl.RequestRefused, match="NUL"):
        hyprctl.lua_str("foot\0rm -rf ~")  # the Lua path refuses it before _run
    assert sent == []


def test_a_refused_batch_of_keys_is_a_refusal_not_keys_that_may_have_arrived(sent):
    with pytest.raises(hyprctl.RequestRefused):
        hyprctl.send_shortcuts([("", "x/--batch")], "0xa")
    assert sent == []
