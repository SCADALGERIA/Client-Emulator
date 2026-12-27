"""Window tests: what the user does in the Tags tab and what the device then sends (no broker).

They need a display and are skipped without one. On a Linux server: xvfb-run -a uv run --group test pytest
"""

from __future__ import annotations

import pytest

import scadalgeria_client_emulator as emu
from test_emulator import make_document, make_session, parse, telemetry_bodies

tk = pytest.importorskip("tkinter")


class Window:
    """The real window on an online session whose packets are captured instead of sent."""

    def __init__(self, root, **changes) -> None:
        self.root = root
        self.app = emu.EmulatorApp(root)
        document = make_document(**changes)
        document["tags"].append({"address": "in.json", "dataType": "Json", "direction": "Input"})
        self.app._apply_config(parse(document), "test", None, connect=False)
        self.session, self.published, _events = make_session(document)
        self.session.ready.set()
        self.app.session = self.session
        root.update()

    def tag(self, address: str) -> emu.Tag:
        return self.app.config.tags_by_address[address]

    def select(self, *addresses: str) -> None:
        self.app.tag_tree.selection_set([self.app.iid_by_address[address] for address in addresses])
        self.root.update()

    def type(self, text: str) -> None:
        """Click into the value field and replace its text, without Enter."""
        field = self.field
        field.focus_force()
        self.root.update()
        start = "1.0" if self.app.value_editor.data_type == "Json" else 0
        field.delete(start, "end")
        field.insert(start, text)
        self.root.update()

    @property
    def field(self):
        return self.app.value_editor.fields[self.app.value_editor.data_type]

    def key(self, name: str) -> None:
        self.field.event_generate(name)
        self.root.update()

    def click(self, widget) -> None:
        """A real mouse click, so focus moves the way it does for a user."""
        self.root.update()
        widget.event_generate("<Enter>")
        widget.event_generate("<ButtonPress-1>", x=5, y=5)
        self.root.update()
        widget.event_generate("<ButtonRelease-1>", x=5, y=5)
        self.root.update()

    def boolean(self, text: str):
        return next(w for w in self.app.value_editor.widgets["Boolean"].winfo_children() if w.cget("text") == text)

    def sent(self) -> list[tuple]:
        """(address, value) of every frame since the last call."""
        frames = [frame for body in telemetry_bodies(self.session, self.published) for frame in body[0]]
        self.published.clear()
        return [(address, number if text is None else text) for address, number, text, _stamp, _quality in frames]


@pytest.fixture
def open_window():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    errors = []
    root.report_callback_exception = lambda *error: errors.append(error)
    yield lambda **changes: Window(root, **changes)
    root.destroy()
    assert errors == []


@pytest.fixture
def window(open_window):
    return open_window()


def test_a_boolean_is_sent_on_every_click(window):
    window.select("in.bool")
    window.click(window.boolean("Toggle"))
    assert window.sent() == [("in.bool", 1.0)] and window.tag("in.bool").value is True
    window.click(window.boolean("Toggle"))
    assert window.sent() == [("in.bool", 0.0)]
    window.click(window.boolean("true"))
    assert window.sent() == [("in.bool", 1.0)]


@pytest.mark.parametrize("address, text, value", [
    ("in.int", "42", 42.0), ("in.float", "-3.5", -3.5), ("in.str", "ready", "ready"),
    ("in.dt", "2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000Z"),
])
def test_enter_sends_the_typed_value_once(window, address, text, value):
    window.select(address)
    window.type(text)
    assert window.sent() == []  # nothing leaves while typing
    window.key("<Return>")
    assert window.sent() == [(address, value)]
    window.click(window.app.selection_label)
    assert window.sent() == []  # leaving the field afterwards does not repeat it


@pytest.mark.parametrize("address, text, value", [
    ("in.int", "7", 7.0), ("in.float", "1.25", 1.25), ("in.json", '{"a": 1}', '{"a": 1}'),
])
def test_clicking_outside_the_field_sends_the_typed_value(window, address, text, value):
    window.select(address)
    window.type(text)
    window.click(window.app.selection_label)
    assert window.sent() == [(address, value)]


def test_leaving_an_unchanged_field_sends_nothing(window):
    window.select("in.float")
    window.field.focus_force()
    window.root.update()
    window.click(window.app.selection_label)
    assert window.sent() == [] and window.tag("in.float").held is False


def test_selecting_another_tag_sends_the_edit_to_the_first_one(window):
    window.select("in.int")
    window.type("9")
    window.select("in.float")
    assert window.sent() == [("in.int", 9.0)]
    assert (window.tag("in.int").value, window.tag("in.float").value) == (9, 0.0)
    assert window.app.value_editor.get() == 0.0


def test_escape_restores_the_value_without_sending(window):
    window.select("in.int")
    window.type("9")
    window.key("<Escape>")
    window.click(window.app.selection_label)
    assert window.sent() == [] and window.app.value_editor.get() == 0


@pytest.mark.parametrize("address, text, expected", [
    ("in.int", "1.5", "whole number"), ("in.float", "42,5", "decimal point"), ("in.float", "", "expects a number"),
    ("in.dt", "tomorrow", "ISO-8601"), ("in.json", "{oops", "valid JSON"),
])
def test_an_invalid_value_is_explained_next_to_the_field_and_not_sent(window, address, text, expected):
    window.select(address)
    before = window.tag(address).value
    window.type(text)
    window.click(window.app.selection_label)
    assert window.sent() == [] and window.tag(address).value == before
    assert expected in window.app.value_editor.hint.cget("text")


def test_several_tags_are_set_together(window):
    document = make_document()
    document["tags"].append({"address": "in.int2", "dataType": "Integer", "direction": "Input"})
    window.app._apply_config(parse(document), "test", None, connect=False)
    window.app.session = window.session
    window.select("in.int", "in.int2")
    window.type("5")
    window.key("<Return>")
    assert window.sent() == [("in.int", 5.0), ("in.int2", 5.0)]


def test_changing_the_quality_sends_the_value_with_it(window):
    window.select("in.bool")
    window.app.quality_var.set("Bad")
    quality = next(w for w in window.app.value_editor.frame.master.winfo_children() if isinstance(w, emu.ttk.Combobox))
    quality.event_generate("<<ComboboxSelected>>")
    window.root.update()
    [body] = telemetry_bodies(window.session, window.published)
    assert body[0] == [["in.bool", 0.0, None, 0, emu.QUALITY_BAD]]


def test_changing_the_quality_of_several_tags_keeps_their_values(window):
    document = make_document()
    document["tags"].append({"address": "in.int2", "dataType": "Integer", "direction": "Input"})
    window.app._apply_config(parse(document), "test", None, connect=False)
    window.app.session = window.session
    window.tag("in.int").value, window.tag("in.int2").value = 1, 2
    window.select("in.int", "in.int2")
    window.app.quality_var.set("Bad")
    window.app._quality_changed()
    assert window.sent() == [("in.int", 1.0), ("in.int2", 2.0)]
    assert window.tag("in.int2").quality == emu.QUALITY_BAD


def test_an_invalid_value_is_still_reported_after_selecting_another_tag(window):
    window.select("in.int")
    window.type("abc")
    window.select("in.float")
    assert window.sent() == [] and window.tag("in.int").value == 0
    assert "Value not used" in window.app.status_text.cget("text")


@pytest.mark.parametrize("address", ["in.json", "out.int"])
def test_every_control_is_visible_in_the_smallest_window(window, address):
    window.select(address)
    window.root.geometry("1040x660")
    window.root.update()
    bottom = window.root.winfo_rooty() + window.root.winfo_height()
    hint = window.app.auto_hint
    assert hint.winfo_ismapped() and hint.winfo_rooty() + hint.winfo_height() <= bottom
    assert window.app.tag_tree.winfo_height() >= 80
    buttons = [w for w in window.app.value_editor.widgets["Json"].winfo_children() if isinstance(w, emu.ttk.Button)]
    boxes = [w for w in hint.master.winfo_children()[0].winfo_children() if isinstance(w, emu.ttk.Checkbutton)]
    for widget in boxes + (buttons if address == "in.json" else []):
        assert widget.winfo_width() >= widget.winfo_reqwidth()
        frame = window.app.value_editor.frame if widget in buttons else hint.master
        assert widget.winfo_rootx() + widget.winfo_width() <= frame.winfo_rootx() + frame.winfo_width()


def test_an_output_edit_is_only_sent_by_its_button(window):
    window.select("out.int")
    window.type("80")
    window.key("<Return>")
    window.click(window.app.selection_label)
    assert window.sent() == []
    window.click(window.app.report_btn)
    assert window.sent() == [("out.int", 80.0)]

    window.type("90")
    window.click(window.app.override_btn)
    assert window.sent() == []
    assert (window.tag("out.int").value, window.tag("out.int").override) == (80, 90)


def test_offline_edits_are_kept_but_not_sent(window):
    window.session.ready.clear()
    window.select("in.int")
    window.type("3")
    window.key("<Return>")
    assert window.sent() == [] and window.tag("in.int").value == 3
    window.session.ready.set()
    window.click(window.app.publish_btn)
    assert window.sent() == [("in.int", 3.0)]


def test_publish_all_includes_an_unfinished_edit(window):
    window.select("in.int")
    window.type("12")
    window.app._publish_all_inputs()
    assert window.sent()[-6:].count(("in.int", 12.0)) == 1


@pytest.mark.parametrize("address", ["in.int", "out.int"])
def test_a_value_held_back_by_the_policy_is_sent_when_it_allows(window, address):
    window.session.bucket.tokens = 0.0
    window.session.bucket.rate = 0.01
    window.tag(address).value = 5
    window.app._publish([window.tag(address)])
    window.app._heartbeat_tick()
    assert window.sent() == []
    window.tag(address).value = 6
    window.session.bucket.tokens = 1.0
    window.app._heartbeat_tick()
    assert window.sent() == [(address, 6.0)]  # once, with the latest value
    window.session.bucket.tokens = 1.0
    window.app._heartbeat_tick()
    assert (address, 6.0) not in window.sent()


def test_publish_all_over_the_policy_sends_every_value_once(window):
    # 6 inputs, 2 per batch = 3 batches, and the policy allows one batch at a time.
    window.session.bucket.tokens = 1.0
    window.session.bucket.rate = 0.01
    window.app._publish_all_inputs()
    first = window.sent()
    assert len(first) == 2
    window.tag("in.json").value = '{"a": 1}'  # changes while it waits
    rest = []
    for _ in range(2):
        window.session.bucket.tokens = 1.0
        window.app._heartbeat_tick()
        rest += window.sent()
    assert sorted(address for address, _value in first + rest) == sorted(tag.address for tag in window.app.inputs)
    assert ("in.json", '{"a": 1}') in rest
    window.session.bucket.tokens = 1.0
    window.app._heartbeat_tick()
    assert window.sent() == []


def test_a_value_lost_with_the_connection_is_sent_again(window):
    window.tag("in.int").value = 4
    window.app._publish([window.tag("in.int")])
    assert window.sent() == [("in.int", 4.0)]
    window.tag("in.int").value = 5
    window.app.events.put((window.session, "unconfirmed", (["in.int"],)))
    window.app._drain_events()
    window.app._heartbeat_tick()
    assert window.sent() == [("in.int", 5.0)]  # once, with the latest value
    window.app._heartbeat_tick()
    assert window.sent() == []


# ---------------------------------------------------------------------------
# Auto-publish
# ---------------------------------------------------------------------------

def tick(window) -> dict:
    """One auto-publish, without waiting for the timer."""
    window.root.after_cancel(window.app.auto_job)
    window.app._auto_tick()
    window.root.update()
    return dict(window.sent())


@pytest.fixture
def auto(open_window):
    window = open_window(telemetryPolicy__maxOrdinaryFramesPerBatch=50, telemetryPolicy__burstCapacity=1000)
    window.app.auto_var.set(True)
    window.app._toggle_auto()
    window.sent()
    return window


def test_auto_publish_repeats_after_the_period(auto):
    auto.app.period_var.set("0.2")
    done = tk.BooleanVar(auto.root)
    auto.root.after(700, lambda: done.set(True))
    auto.root.wait_variable(done)
    assert len(telemetry_bodies(auto.session, auto.published)) >= 2


def test_simulated_values_change_and_the_editor_follows(auto):
    auto.select("in.bool")
    first, second = tick(auto), tick(auto)
    assert first["in.bool"] != second["in.bool"] and second["in.int"] == first["in.int"] + 1
    assert auto.app.value_editor.get() is bool(second["in.bool"])
    auto.click(auto.boolean("Toggle"))
    assert dict(auto.sent())["in.bool"] != second["in.bool"]


def test_a_value_set_by_hand_stays_during_auto_publish(auto):
    auto.select("in.bool")
    auto.click(auto.boolean("true"))
    auto.select("in.float")
    auto.type("42.5")
    auto.key("<Return>")
    auto.sent()
    for _ in range(3):
        values = tick(auto)
        assert (values["in.bool"], values["in.float"]) == (1.0, 42.5)

    simulate = auto.app.simulate_var
    simulate.set(False)
    auto.app._toggle_simulate()
    simulate.set(True)
    auto.app._toggle_simulate()
    assert tick(auto)["in.bool"] == 0.0


def test_publish_again_does_not_stop_the_simulation(auto):
    auto.select("in.int")
    auto.click(auto.app.publish_btn)
    [(address, value)] = auto.sent()
    assert address == "in.int" and tick(auto)["in.int"] == value + 1


def test_auto_publish_never_replaces_or_sends_text_being_typed(auto):
    auto.select("in.int")
    auto.type("12")
    assert tick(auto)["in.int"] != 12.0
    assert auto.field.get() == "12"
    auto.key("<Return>")
    assert auto.sent() == [("in.int", 12.0)]
    assert tick(auto)["in.int"] == 12.0


def test_auto_publish_continues_while_the_quality_list_is_open(auto):
    auto.select("in.int")
    quality = next(w for w in auto.app.value_editor.frame.master.winfo_children() if isinstance(w, emu.ttk.Combobox))
    auto.root.tk.call("ttk::combobox::Post", quality)
    auto.root.update()
    assert tick(auto)
    auto.root.tk.call("ttk::combobox::Unpost", quality)


def test_the_next_round_carries_an_output_report_held_back_by_the_policy(auto):
    auto.session.bucket.tokens = 0.0
    auto.session.bucket.rate = 0.01
    auto.tag("out.int").value = 8
    auto.app._publish([auto.tag("out.int")])
    assert auto.sent() == []
    auto.session.bucket.tokens = 1.0
    values = tick(auto)
    assert values["out.int"] == 8.0 and "in.int" in values
    auto.session.bucket.tokens = 1.0
    assert "out.int" not in tick(auto)


def test_auto_publish_over_the_policy_takes_turns(open_window):
    window = open_window()  # 6 inputs, 2 per batch
    window.session.bucket.tokens = 0.0
    window.session.bucket.rate = 0.01
    window.app.auto_var.set(True)
    window.app._toggle_auto()
    assert window.sent() == []
    turns = []
    for _ in range(3):
        window.session.bucket.tokens = 1.0
        turns.append(tick(window))
    assert [len(turn) for turn in turns] == [2, 2, 2]
    assert {address for turn in turns for address in turn} == {tag.address for tag in window.app.inputs}


def test_a_new_period_applies_at_once(auto):
    auto.app.period_var.set("3600")
    waiting = auto.app.auto_job
    auto.app.period_var.set("")
    assert auto.app.auto_job == waiting  # nothing valid typed yet
    auto.app.period_var.set("0.2")
    assert auto.app.auto_job != waiting


@pytest.mark.parametrize("text, expected", [
    ("1", 1.0), ("0.2", 0.2), ("3600", 3600.0), ("", None), ("0", None), ("-1", None), ("nan", None), ("inf", None),
    ("1,5", None),
])
def test_parse_period(text, expected):
    assert emu.parse_period(text) == expected


def test_a_period_faster_than_the_policy_is_explained(open_window):
    # 6 inputs, 2 per batch = 3 batches; 0.5 batch/s allows one round every 6 s.
    window = open_window(telemetryPolicy__sustainedBatchesPerSecond=0.5)
    assert "use 6 s or more" in window.app.auto_hint.cget("text")
    window.app.period_var.set("6")
    assert "Too fast" not in window.app.auto_hint.cget("text")
    window.app.period_var.set("x")
    assert "Enter a period" in window.app.auto_hint.cget("text")


def test_short_messages_give_way_to_the_current_state(window):
    window.app._flash("first")
    window.app._flash("second")
    done = tk.BooleanVar(window.root)
    window.root.after(1700, lambda: done.set(True))
    window.root.wait_variable(done)
    assert window.app.status_text.cget("text") == window.app.state_detail
