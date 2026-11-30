"""hyprctl over Hyprland's request socket, against a stand-in for it.

The stand-in listens in the abstract socket namespace, so it needs no
directory and no path-length budget, and it is never the live compositor:
conftest points hyprctl.socket_path at nothing, and these tests point it
at the stand-in. There is no other route: no request ever goes through the
hyprctl binary, whose argv any local user can read.
"""

import socket
import subprocess
import threading
import uuid

import pytest

from hypruse import hyprctl, journal

# bound at import time: conftest stubs the module attributes
from hypruse.hyprctl import batch_query as real_batch_query  # noqa: E402
from hypruse.hyprctl import query as real_query  # noqa: E402

NEVER = object()  # an answer that never comes


class FakeHyprland:
    """Answers each connection with answer(request) and keeps every request.
    It reads until the client ends its side of the connection, as hypruse
    must: Hyprland 0.56 and older read until the client stops writing."""

    def __init__(self, answer):
        self.answer = answer
        self.requests: list[str] = []
        self.address = f"\0hypruse-test-{uuid.uuid4().hex}"
        self._done = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.address)
        self._sock.listen(8)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._done.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
                request = data.decode()
                self.requests.append(request)
                reply = self.answer(request)
                if reply is NEVER:
                    self._done.wait(10)
                    continue
                conn.sendall(reply if isinstance(reply, bytes) else reply.encode())

    def close(self):
        self._done.set()
        self._thread.join(2)
        self._sock.close()


@pytest.fixture
def hypr(monkeypatch):
    """start(answer) runs a stand-in Hyprland and points _run at it."""
    fakes = []

    def start(answer):
        fake = FakeHyprland(answer)
        fakes.append(fake)
        monkeypatch.setattr(hyprctl, "socket_path", lambda: fake.address)
        return fake

    yield start
    for fake in fakes:
        fake.close()


@pytest.fixture
def no_binary(monkeypatch):
    """Starting any process, the hyprctl binary included, fails the test."""

    def fail(argv, *args, **kwargs):
        raise AssertionError(f"a process was started: {argv}")

    monkeypatch.setattr(subprocess, "run", fail)
    monkeypatch.setattr(subprocess, "Popen", fail)


def _all_ok(request):
    return "\n\n\n".join(["ok"] * request.count("dispatch "))


# --- the wire -------------------------------------------------------------------


def test_a_query_is_written_as_hyprctl_writes_it(hypr, no_binary):
    fake = hypr(lambda rq: '[{"address": "0xa"}]')
    assert real_query("clients") == [{"address": "0xa"}]
    assert fake.requests == ["j/clients"]


def test_a_query_with_arguments_keeps_them(hypr, no_binary):
    fake = hypr(lambda rq: '{"int": 1}')
    assert real_query("getoption misc:focus_on_activate") == {"int": 1}
    assert fake.requests == ["j/getoption misc:focus_on_activate"]


def test_a_dispatch_keeps_its_words_after_a_bare_slash(hypr, no_binary):
    fake = hypr(lambda rq: "ok")
    assert hyprctl._run("dispatch", "exec", "foot -e htop") == "ok"
    assert fake.requests == ["/dispatch exec foot -e htop"]


def test_a_batch_is_the_one_request_that_starts_with_the_token(hypr, no_binary):
    fake = hypr(lambda rq: '[{"id": 0}]\n\n\n[]')
    assert real_batch_query(["monitors", "clients"]) == [[{"id": 0}], []]
    assert fake.requests == ["[[BATCH]]j/monitors ; j/clients"]


def test_an_error_reply_fails_as_hyprctls_exit_status_does(hypr, no_binary):
    hypr(lambda rq: "error: no such window\n")
    with pytest.raises(hyprctl.HyprctlError, match="closewindow address:0xa: error: no such"):
        hyprctl._run("dispatch", "closewindow", "address:0xa")


def test_a_batch_returns_every_answer_even_an_error(hypr, no_binary):
    # hyprctl through 0.57.2 exits 0 on any batch; its caller reads each answer
    hypr(lambda rq: "error: gone\n\n\nok")
    assert hyprctl._run("--batch", "dispatch a ; dispatch b") == "error: gone\n\n\nok"


def test_a_title_that_is_not_utf8_does_not_make_the_desktop_unreadable(hypr, no_binary):
    hypr(lambda rq: b'[{"title": "caf\xe9"}]')
    assert real_query("clients") == [{"title": "caf�"}]


# --- no fallback ------------------------------------------------------------------


def test_a_socket_nobody_answers_is_an_error_not_a_fallback(monkeypatch, no_binary):
    monkeypatch.setattr(hyprctl, "socket_path", lambda: f"\0hypruse-test-{uuid.uuid4().hex}")
    with pytest.raises(hyprctl.HyprctlError, match="cannot reach Hyprland"):
        hyprctl._run("dispatch", "workspace", "3")


def test_a_request_that_timed_out_is_not_sent_again(hypr, no_binary, monkeypatch):
    # a dispatch that timed out may still have run, and a second copy could act twice
    monkeypatch.setattr(hyprctl, "_TIMEOUT_S", 0.2)
    fake = hypr(lambda rq: NEVER)
    with pytest.raises(hyprctl.HyprctlError, match="timed out"):
        hyprctl._run("dispatch", "workspace", "3")
    assert fake.requests == ["/dispatch workspace 3"]


# --- refused before sending ------------------------------------------------------


def test_a_nul_byte_is_refused_before_anything_is_sent(hypr, no_binary):
    # Hyprland 0.56 reads a request as a C string and would cut it there
    fake = hypr(lambda rq: "ok")
    with pytest.raises(hyprctl.RequestRefused, match="NUL"):
        hyprctl._run("dispatch", "exec", "true\0rm -rf ~")
    assert fake.requests == []


def test_only_hypruses_own_command_words_are_sent(hypr, no_binary):
    # Hyprland 0.56 and older batch a request whose command starts with [[BATCH]]
    fake = hypr(lambda rq: "ok")
    with pytest.raises(hyprctl.HyprctlError, match="not a hyprctl command"):
        hyprctl._run("[[BATCH]]dispatch", "exec", "true")
    assert fake.requests == []


@pytest.mark.parametrize("bad", [";", "[", "]", "\\"])
def test_a_batched_command_cannot_hold_what_splits_a_batch(hypr, no_binary, bad):
    # the key grammar refuses it first, and the batch spec would too
    fake = hypr(lambda rq: "ok")
    with pytest.raises(hyprctl.RequestRefused, match="keysym name"):
        hyprctl.send_shortcuts([("", f"a{bad}b")], "0xa")
    assert fake.requests == []
    with pytest.raises(hyprctl.HyprctlError, match="batched"):
        hyprctl._batch_spec([f"dispatch a{bad}b"])


@pytest.mark.parametrize("key", ["a,b", "code:", "code:1a", "address:0xb", "q address:0xb"])
def test_every_chord_is_held_to_the_key_grammar_before_the_first_batch(hypr, no_binary, key):
    # a refused chord deep in the text must not leave the batches before it typed
    fake = hypr(_all_ok)
    chords = [("", "q")] * (hyprctl.KEYS_PER_BATCH + 6) + [("", key)]
    with pytest.raises(hyprctl.RequestRefused, match="keysym name"):
        hyprctl.send_shortcuts(chords, "0xa")
    assert fake.requests == []


@pytest.mark.parametrize("mods,address", [("CTRL,", "0xa"), ("HYPER", "0xa"), ("", "active"),
                                          ("", "0xa, title:x")])
def test_the_modifiers_and_the_window_are_held_to_the_grammar_too(hypr, no_binary, mods,
                                                                  address):
    fake = hypr(_all_ok)
    with pytest.raises(hyprctl.RequestRefused):
        hyprctl.send_shortcuts([(mods, "q")], address)
    assert fake.requests == []


def test_a_key_may_go_by_its_keycode(hypr, no_binary, monkeypatch):
    # keymap names a key by number where Hyprland would find another key under its name
    fake = hypr(_all_ok)
    hyprctl.send_shortcuts([("SHIFT", "code:18")], "0xa")
    assert fake.requests == ["[[BATCH]]dispatch sendshortcut SHIFT, code:18, address:0xa"]
    monkeypatch.setattr(hyprctl, "_provider", hyprctl.LUA)
    hyprctl.send_shortcut("", "code:18", "0xa")
    assert fake.requests[-1] == (
        '/dispatch hl.dsp.send_shortcut({ mods = "", key = "code:18", '
        'window = "address:0xa" })')


def test_one_key_needs_a_window(hypr, no_binary, monkeypatch):
    # only the batched sender on a Lua session sends to the keyboard focus
    monkeypatch.setattr(hyprctl, "_provider", hyprctl.LUA)
    fake = hypr(_all_ok)
    with pytest.raises(hyprctl.RequestRefused, match="window address"):
        hyprctl.send_shortcut("", "q", "")
    assert fake.requests == []


# --- background keys --------------------------------------------------------------


def test_keys_go_as_one_batch_request_per_keys_per_batch(hypr, no_binary):
    per = hyprctl.KEYS_PER_BATCH
    fake = hypr(_all_ok)
    hyprctl.send_shortcuts([("SHIFT", "a")] * (2 * per + 2), "0xa")
    assert [rq.count("dispatch ") for rq in fake.requests] == [per, per, 2]
    one = "dispatch sendshortcut SHIFT, a, address:0xa"
    assert fake.requests[2] == f"[[BATCH]]{one} ; {one}"


def test_keys_in_a_lua_session_are_lua_dispatches(hypr, no_binary, monkeypatch):
    monkeypatch.setattr(hyprctl, "_provider", hyprctl.LUA)
    fake = hypr(_all_ok)
    hyprctl.send_shortcuts([("CTRL", "s")], "0xa")
    assert fake.requests == [
        '[[BATCH]]dispatch hl.dsp.send_shortcut({ mods = "CTRL", key = "s", '
        'window = "address:0xa" })'
    ]


def test_keys_with_no_window_go_to_the_keyboard_focus_on_lua(hypr, no_binary, monkeypatch):
    # no window named, Hyprland's Actions::pass moves no focus and hands
    # the key to whatever surface has the keyboard, past the bind manager
    monkeypatch.setattr(hyprctl, "_provider", hyprctl.LUA)
    fake = hypr(_all_ok)
    hyprctl.send_shortcuts([("CTRL", "l")], "")
    assert fake.requests == ['[[BATCH]]dispatch hl.dsp.send_shortcut({ mods = "CTRL", key = "l" })']


def test_a_hyprland_conf_key_with_no_window_is_never_sent(hypr, no_binary):
    # Hyprland 0.56 splits `CTRL, l,` with CVarList2(args, 3), which keeps
    # no empty argument after the last comma, and refuses the two it gets
    # ("sendshortcut: invalid args"); the caller names the focused window
    fake = hypr(_all_ok)
    with pytest.raises(ValueError, match="window"):
        hyprctl.send_shortcuts([("CTRL", "l")], "")
    assert fake.requests == []


def test_a_refused_key_stops_the_count_where_hyprland_stopped(hypr, no_binary):
    per = hyprctl.KEYS_PER_BATCH
    answers = iter([
        _all_ok,  # the whole first batch
        lambda rq: "ok\n\n\nok\n\n\n" + "\n\n\n".join(["error: window not found"] * 4),
    ])
    fake = hypr(lambda rq: next(answers)(rq))
    with pytest.raises(hyprctl.KeysUnconfirmed) as err:
        hyprctl.send_shortcuts([("", "F13")] * (per + 6), "0xa")
    assert (err.value.confirmed, err.value.unsure) == (per + 2, 0)
    assert len(fake.requests) == 2  # nothing sent after the refusal
    assert "F13" not in str(err.value)  # keys spell out typed text


def test_an_ok_after_a_refusal_leaves_the_rest_unsure(hypr, no_binary):
    hypr(lambda rq: "ok\n\n\nerror: busy\n\n\nok")
    with pytest.raises(hyprctl.KeysUnconfirmed) as err:
        hyprctl.send_shortcuts([("", "q")] * 3, "0xa")
    assert (err.value.confirmed, err.value.unsure) == (1, 2)


def test_a_short_answer_leaves_the_rest_of_the_batch_unsure(hypr, no_binary):
    hypr(lambda rq: "ok")  # one answer for three keys: the connection ended early
    with pytest.raises(hyprctl.KeysUnconfirmed) as err:
        hyprctl.send_shortcuts([("", "q")] * 3, "0xa")
    assert (err.value.confirmed, err.value.unsure) == (1, 2)


def test_keys_that_timed_out_may_all_have_landed(hypr, no_binary, monkeypatch):
    monkeypatch.setattr(hyprctl, "_TIMEOUT_S", 0.2)
    fake = hypr(lambda rq: NEVER)
    with pytest.raises(hyprctl.KeysUnconfirmed) as err:
        hyprctl.send_shortcuts([("", "F13")] * 3, "0xa")
    assert (err.value.confirmed, err.value.unsure) == (0, 3)
    assert "F13" not in str(err.value)  # the timeout message held the request
    assert len(fake.requests) == 1


def test_keys_switch_language_once_when_the_session_changed_manager(hypr, no_binary):
    def answer(rq):
        if rq == "j/status":
            return '{"configProvider": "lua"}'
        if "sendshortcut" in rq:  # the legacy string, on a Lua compositor
            return "\n\n\n".join(["error: syntax"] * rq.count("dispatch "))
        return _all_ok(rq)

    fake = hypr(answer)
    hyprctl.send_shortcuts([("", "q"), ("", "w")], "0xa")
    assert fake.requests[1] == "j/status"
    assert len(fake.requests) == 3 and "hl.dsp.send_shortcut" in fake.requests[2]
    assert hyprctl.provider() == hyprctl.LUA


def test_a_dry_run_sends_no_keys(hypr, no_binary, monkeypatch):
    monkeypatch.setenv("HYPRUSE_DRYRUN", "1")
    fake = hypr(_all_ok)
    with pytest.raises(journal.DryRunError):
        hyprctl.send_shortcuts([("", "q")], "0xa")
    assert fake.requests == []


def test_both_senders_say_an_xwayland_target_must_be_the_focused_window():
    # keyboard sends to a focused XWayland window through send_shortcuts,
    # so neither sender may tell its caller to refuse every XWayland target
    for sender in (hyprctl.send_shortcut, hyprctl.send_shortcuts):
        doc = " ".join((sender.__doc__ or "").split())
        assert "refuse an XWayland target" not in doc, sender.__name__
        assert "XWayland window that is itself focused" in doc, sender.__name__
