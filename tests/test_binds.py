import json
import re
from pathlib import Path

import pytest

from hypruse import hyprctl


@pytest.mark.parametrize(
    "mask,names",
    [
        (0, []),
        (64, ["SUPER"]),
        (5, ["CTRL", "SHIFT"]),
        (65, ["SUPER", "SHIFT"]),
        (72, ["SUPER", "ALT"]),
    ],
)
def test_modmask_decode(mask, names):
    assert hyprctl.modmask_to_names(mask) == names


RAW = [
    {
        "modmask": 64,
        "key": "Q",
        "dispatcher": "exec",
        "arg": "kitty",
        "has_description": True,
        "description": "open terminal",
        "submap": "",
        "mouse": False,
        "keycode": 0,
    },
    {
        "modmask": 64,
        "key": "mouse:272",
        "dispatcher": "movewindow",
        "arg": "",
        "submap": "",
        "mouse": True,
        "keycode": 0,
    },
    {
        "modmask": 65,
        "key": "",
        "dispatcher": "movetoworkspace",
        "arg": "2",
        "submap": "",
        "mouse": False,
        "keycode": 10,
    },
    {
        "modmask": 0,
        "key": "escape",
        "dispatcher": "submap",
        "arg": "reset",
        "submap": "resize",
        "mouse": False,
        "keycode": 0,
    },
]


def test_parse_binds_shapes():
    parsed = hyprctl.parse_binds(RAW)
    combos = [b["combo"] for b in parsed]
    assert combos == ["SUPER+Q", "SUPER+SHIFT+code:10", "escape"]
    assert parsed[0]["description"] == "open terminal"
    assert parsed[0]["action"] == "exec" and parsed[0]["arg"] == "kitty"
    assert "description" not in parsed[1]
    assert parsed[2]["submap"] == "resize"


def test_parse_binds_keeps_the_release_flag_only_when_set():
    raw = [
        {"modmask": 72, "key": "D", "dispatcher": "exec", "arg": "start", "release": False},
        {"modmask": 72, "key": "D", "dispatcher": "exec", "arg": "stop", "release": True},
    ]
    press, release = hyprctl.parse_binds(raw)
    assert "release" not in press and release["release"] is True
    assert press["combo"] == release["combo"] == "SUPER+ALT+D"


def test_parse_binds_drops_mouse_binds():
    parsed = hyprctl.parse_binds(RAW)
    assert not any("mouse" in b["combo"] for b in parsed)


# A Lua config binds Lua values, not named dispatchers: Hyprland 0.56
# reports every one as `__lua` with a registry index, and never sets the
# `mouse` flag.
LUA_RAW = [
    {
        "modmask": 64,
        "key": "Q",
        "dispatcher": "__lua",
        "arg": "37",
        "has_description": True,
        "description": "open terminal",
        "submap": "",
        "mouse": False,
        "keycode": 0,
    },
    {
        "modmask": 64,
        "key": "mouse:272",
        "dispatcher": "__lua",
        "arg": "41",
        "submap": "",
        "mouse": False,  # the Lua manager never sets this
        "keycode": 0,
    },
    {
        "modmask": 0,
        "key": "switch:on:Lid",
        "dispatcher": "__lua",
        "arg": "42",
        "submap": "",
        "mouse": False,
        "keycode": 0,
    },
    {
        "modmask": 64,
        "key": "mouse_down",  # scroll, not a button: still a real bind
        "dispatcher": "__lua",
        "arg": "43",
        "submap": "",
        "mouse": False,
        "keycode": 0,
    },
]


def test_parse_binds_marks_lua_closures_and_drops_their_registry_index():
    parsed = hyprctl.parse_binds(LUA_RAW)
    assert parsed == [
        {"combo": "SUPER+Q", "action": "lua", "description": "open terminal"},
        {"combo": "SUPER+mouse_down", "action": "lua"},
    ]
    # the index is a pointer into the compositor's own Lua state: it means
    # nothing here, and offering it would invite an agent to send it back
    assert "arg" not in parsed[0]


def _lua57(key, handler, arg, **extra):
    return {"modmask": 64, "key": key, "dispatcher": handler, "arg": arg, "submap": "",
            "mouse": False, "keycode": 0, **extra}


# 0.57 reports the bound value as Lua prints it (hyprwm/Hyprland#15722)
LUA57_RAW = [
    _lua57("L", "HL.Dispatcher(close)", "10", description="close window"),
    _lua57("J", "function: 0x558a32c398b0", "7"),
    _lua57("K", "HL.Dispatcher(exec_cmd)", "6"),
    _lua57("P", "function: builtin: 0x7f00aa", "12"),
    _lua57("mouse:272", "HL.Dispatcher(drag)", "13"),
]


def test_parse_binds_reads_hyprland_057_lua_binds():
    assert hyprctl.parse_binds(LUA57_RAW) == [
        {"combo": "SUPER+L", "action": "lua", "dispatcher": "close", "description": "close window"},
        {"combo": "SUPER+J", "action": "lua"},
        {"combo": "SUPER+K", "action": "lua", "dispatcher": "exec_cmd"},
        {"combo": "SUPER+P", "action": "lua"},
    ]


@pytest.mark.parametrize("handler,kind", [
    ("__lua", (True, "")),
    ("HL.Dispatcher(close)", (True, "close")),
    ("HL.Dispatcher(INVALID)", (True, "")),
    ("function: 0x55d0", (True, "")),
    ("exec", (False, "")),
    ("function", (False, "")),
    ("HL.Dispatcher", (False, "")),
])
def test_lua_bind_kind(handler, kind):
    assert hyprctl.lua_bind_kind(handler) == kind


class FakeSocket:
    """hyprctl._run as the compositor answers it: a batch gets the eval's
    `ok` and then the binds JSON, an eval gets `ok` or raises as _request
    does on an `error:` reply."""

    def __init__(self, raw, eval_reply="ok", batch_reply="ok"):
        self.raw, self.eval_reply, self.batch_reply = raw, eval_reply, batch_reply
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "--batch":
            return f"{self.batch_reply}\n\n\n" + json.dumps(self.raw, indent=4)
        assert args[0] == "eval"
        if args[1].endswith(" = nil"):  # dropping the probe after a refusal
            return "ok"
        if self.eval_reply.startswith("error:"):
            raise hyprctl.HyprctlError(f"hyprctl {' '.join(args)}: {self.eval_reply}")
        return self.eval_reply


def _probe(batch_spec):
    m = re.fullmatch(r"eval (__hypruse_bind_probe_[0-9a-f]{16}) = true ; j/binds", batch_spec)
    assert m, batch_spec
    return m.group(1)


def test_run_lua_bind_reads_the_index_with_a_token_and_checks_it(monkeypatch):
    fake = FakeSocket(LUA57_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    assert hyprctl.run_lua_bind("super + l") == ("HL.Dispatcher(close)", "")
    (batch, spec), (verb, code) = fake.calls
    probe = _probe(spec)
    # the token is checked before anything runs, then cleared
    assert code.startswith(f"if {probe} ~= true then error(")
    assert f"{probe} = nil" in code
    assert "local f = debug.getregistry()[10]" in code
    assert "local ok, r = pcall(hl.dispatch, f) if not ok then error(tostring(r), 0) end" in code
    # a function's own { ok = false } is a failure, as a key press reads it
    assert 'rawget(r, "ok") == false' in code
    # a dispatcher's function prints as no address `binds` showed: type only
    assert "tostring(f)" not in code
    assert ";" not in spec.split(" ; ")[0]  # a batch splits on it


def test_run_lua_bind_checks_a_function_by_its_address(monkeypatch):
    fake = FakeSocket(LUA57_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    hyprctl.run_lua_bind("SUPER+J")
    code = fake.calls[1][1]
    assert "debug.getregistry()[7]" in code
    assert 'tostring(f) ~= "function: 0x558a32c398b0"' in code


def test_run_lua_bind_on_hyprland_056(monkeypatch):
    fake = FakeSocket(LUA_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    hyprctl.run_lua_bind("SUPER+Q")
    assert "debug.getregistry()[37]" in fake.calls[1][1]


@pytest.mark.parametrize("raw,combo,match", [
    (LUA57_RAW, "SUPER+X", "the bind is gone"),
    ([_lua57("L", "killactive", "")], "SUPER+L", "not a Lua bind"),
    ([_lua57("L", "HL.Dispatcher(close)", "10; os.exit()")], "SUPER+L", "not a Lua bind"),
])
def test_run_lua_bind_refuses_what_it_cannot_resolve(monkeypatch, raw, combo, match):
    fake = FakeSocket(raw)
    monkeypatch.setattr(hyprctl, "_run", fake)
    with pytest.raises(hyprctl.HyprctlError, match=match):
        hyprctl.run_lua_bind(combo)
    # nothing ran: the one eval after the read only drops this call's probe
    assert fake.calls[1:] == [("eval", f"{_probe(fake.calls[0][1])} = nil")]


def test_run_lua_bind_on_a_hyprlang_session(monkeypatch):
    fake = FakeSocket(LUA57_RAW, batch_reply="eval is only supported with the lua config manager")
    monkeypatch.setattr(hyprctl, "_run", fake)
    with pytest.raises(hyprctl.HyprctlError, match="only supported with the lua"):
        hyprctl.run_lua_bind("SUPER+L")
    assert len(fake.calls) == 1


def test_run_lua_bind_reports_the_compositor_s_words_not_the_snippet(monkeypatch):
    fake = FakeSocket(LUA57_RAW, eval_reply="error: hl.dispatch: boom")
    monkeypatch.setattr(hyprctl, "_run", fake)
    with pytest.raises(hyprctl.HyprctlError) as exc:
        hyprctl.run_lua_bind("SUPER+J")
    assert str(exc.value) == "use_bind SUPER+J: hl.dispatch: boom"


@pytest.mark.parametrize("reply,moved", [
    ("error: hypruse: the Lua config was reloaded while use_bind ran", True),
    ("error: hypruse: the bind changed while use_bind ran", True),
    # a failing bind's message names its chunk by source, which can hold
    # the guard's text: only a reply that STARTS with it is the guard
    ('error: hl.dispatch: [string "if x then error(\"hypruse: the bind changed"]:1: boom', False),
])
def test_run_lua_bind_tells_a_moved_bind_from_a_failing_one(monkeypatch, reply, moved):
    monkeypatch.setattr(hyprctl, "_run", FakeSocket(LUA57_RAW, eval_reply=reply))
    with pytest.raises(hyprctl.HyprctlError) as exc:
        hyprctl.run_lua_bind("SUPER+J")
    assert isinstance(exc.value, hyprctl.LuaBindMoved) is moved


def test_two_callers_never_share_a_probe(monkeypatch):
    fake = FakeSocket(LUA57_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    hyprctl.run_lua_bind("SUPER+L")
    hyprctl.run_lua_bind("SUPER+L")
    assert _probe(fake.calls[0][1]) != _probe(fake.calls[2][1])


def test_a_bind_of_another_kind_on_the_combo_refuses(monkeypatch):
    # binds() read close; a reload since then put a function bind there
    fake = FakeSocket(LUA57_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    with pytest.raises(hyprctl.LuaBindMoved):
        hyprctl.run_lua_bind("SUPER+L", expect="exec_cmd")
    probe = _probe(fake.calls[0][1])
    assert fake.calls[1:] == [("eval", f"{probe} = nil")]  # nothing ran; probe dropped
    assert hyprctl.run_lua_bind("SUPER+J", expect="")[0].startswith("function: ")


def test_a_warning_from_the_bind_s_dispatcher_is_not_a_failure(monkeypatch):
    # eval answers `ok` only with no issue at all; a dispatcher that warned
    # (a window not found) still ran, and a retry would run the bind again
    fake = FakeSocket(LUA57_RAW, eval_reply="warning: =[C]:-1: hl.focus: window not found")
    monkeypatch.setattr(hyprctl, "_run", fake)
    assert hyprctl.run_lua_bind("SUPER+J") == (
        "function: 0x558a32c398b0", "warning: hl.focus: window not found")
    fake.eval_reply = "warning: a\nsomething else"
    with pytest.raises(hyprctl.HyprctlError, match="something else"):
        hyprctl.run_lua_bind("SUPER+J")


def test_run_lua_bind_is_a_dry_run_barrier(monkeypatch):
    fake = FakeSocket(LUA57_RAW)
    monkeypatch.setattr(hyprctl, "_run", fake)
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    with pytest.raises(Exception, match="dry"):
        hyprctl.run_lua_bind("SUPER+L")
    assert fake.calls == []


def test_parse_binds_drops_pointer_and_switch_binds_a_lua_config_did_not_flag():
    combos = [b["combo"] for b in hyprctl.parse_binds(LUA_RAW)]
    assert "SUPER+mouse:272" not in combos and "switch:on:Lid" not in combos


def test_parse_binds_keeps_scroll_binds():
    # mouse_up/mouse_down are scroll, not buttons: on a hyprlang config they
    # carry a real dispatcher and use_bind runs them, so dropping them by a
    # bare "mouse" prefix would take a working bind away
    scroll = [
        {"modmask": 64, "key": "mouse_down", "dispatcher": "workspace", "arg": "e+1",
         "submap": "", "mouse": False, "keycode": 0}
    ]
    assert hyprctl.parse_binds(scroll) == [
        {"combo": "SUPER+mouse_down", "action": "workspace", "arg": "e+1"}
    ]


BINDS_0571 = json.loads(
    (Path(__file__).parent / "fixtures" / "hyprctl-binds-0.57.1.json").read_text()
)


def test_parse_binds_reads_hyprland_0_57_lua_binds():
    # a dispatcher bind names its hl.dsp dispatcher, a function bind does not;
    # use_bind runs either (run_lua_bind)
    parsed = hyprctl.parse_binds(BINDS_0571)
    assert parsed == [
        {"combo": "SUPER+Q", "action": "lua", "dispatcher": "close",
         "description": "[Window Management] close focused window"},
        {"combo": "SUPER+SHIFT+F", "action": "lua",
         "description": "[Window Management] toggle pin on focused window"},
        {"combo": "SUPER+SHIFT+1", "action": "lua", "dispatcher": "move",
         "description": "[Workspaces|Move window to workspace] move to workspace 1"},
    ]
    # the args are registry indexes into the compositor's Lua state
    assert all("arg" not in b for b in parsed)


@pytest.mark.parametrize(
    "dispatcher",
    ["exec", "workspace", "movetoworkspacesilent", "HL.Dispatcher", "function", "hl.dsp.focus"],
)
def test_parse_binds_keeps_legacy_dispatchers_runnable(dispatcher):
    raw = [{"modmask": 64, "key": "T", "dispatcher": dispatcher, "arg": "kitty",
            "submap": "", "mouse": False, "keycode": 0}]
    assert hyprctl.parse_binds(raw) == [{"combo": "SUPER+T", "action": dispatcher, "arg": "kitty"}]
