from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.fmi3_clock_runtime import Fmi3ClockRuntime
from app.fmi3_clock_scheduler import Fmi3InputClockSchedule


class ClockedModel:
    """FMU double that only exposes clocked values after their parent tick."""

    def __init__(self):
        self.active = set()
        self.calls = []
        self.output_tick = True
        self.clock_reads = []

    def setClock(self, references, values):
        self.calls.append((references, values))
        self.active.update(reference for reference, active in zip(references, values, strict=True) if active)

    def getClock(self, references):
        self.clock_reads.append(references)
        values = []
        for reference in references:
            parent = {20: 1, 30: 20, 40: 2}[reference]
            assert parent in self.active
            active = self.output_tick and reference != 40
            if active:
                self.active.add(reference)
            values.append(active)
        return values

    def getInt64(self, references):
        assert references == [50]
        assert 30 in self.active
        return [2]

    def getFloat64(self, references, *, nValues):
        assert references == [51]
        assert nValues == 2
        assert 30 in self.active
        return [1.5, 2.5]


def variable(name, reference, kind, causality, clocks=(), size=1):
    return SimpleNamespace(
        name=name, valueReference=reference, type=kind,
        causality=causality, clocks=clocks, size=size,
    )


def make_runtime(fmu, *, output_type="Float64"):
    variables = [
        variable("periodic", 1, "Clock", "input"),
        variable("trigger", 2, "Clock", "input"),
        variable("countdown", 3, "Clock", "input"),
        variable("local", 20, "Clock", "local", [1]),
        variable("sampleTick", 30, "Clock", "output", [SimpleNamespace(valueReference=20)]),
        variable("otherTick", 40, "Clock", "output", [False, 2]),
        variable("mode", 50, "Enumeration", "output", [30]),
        variable("value", 51, output_type, "output", [30], 2),
    ]
    return Fmi3ClockRuntime(
        fmu, SimpleNamespace(modelVariables=variables), [1, 2, 3], [
            Fmi3InputClockSchedule(1, "constant", 0.5, 0.25, 2.25, 2.0),
            Fmi3InputClockSchedule(3, "countdown", None, 0.0, None, 2.0),
        ],
        variable_size=lambda item: item.size,
        variable_is_array=lambda item: item.size > 1,
        normalize_value=lambda kind, value: int(value) if kind == "Enumeration" else float(value),
        initial_outputs={"mode": 0, "value": [0.0, 0.0], "undeclared": "not cached"},
    )


def test_clocked_values_are_captured_in_dependency_order_and_retained_between_ticks():
    fmu = ClockedModel()
    runtime = make_runtime(fmu)
    assert runtime.capture_event_outputs(set()) == {}
    assert runtime.next_event_time == 2.25
    assert runtime.due_input_clock_references(2.25) == [1]

    active = runtime.activate_input_clocks({1, 2, 999}, 2.25)
    assert active == {1, 2}
    assert fmu.calls == [([1, 2], [True, True])]
    assert fmu.clock_reads == []
    expected = {"sampleTick": True, "otherTick": False, "mode": 2, "value": [1.5, 2.5]}
    assert runtime.capture_event_outputs(active) == expected
    assert fmu.clock_reads == [[20, 40], [30]]
    assert runtime.next_event_time == 2.75

    # A later inactive read in the same event iteration must not erase the tick.
    fmu.output_tick = False
    fmu.active = {1, 2}
    assert runtime.capture_event_outputs(active) == expected
    assert runtime.take_event_outputs() == expected
    assert runtime.take_event_outputs() == {}
    assert runtime.clocked_output_cache() == {"mode": 2, "value": [1.5, 2.5]}


def test_restored_clock_checkpoint_reinstates_deadlines_and_outputs_without_reemitting_tick():
    fmu = ClockedModel()
    runtime = make_runtime(fmu)
    active = runtime.activate_input_clocks({1}, 2.25)
    runtime.capture_event_outputs(active)
    checkpoint = runtime.snapshot()
    runtime.activate_input_clocks({1}, 2.75)
    assert runtime.next_event_time == 3.25

    runtime.restore_snapshot(checkpoint, 2.25)
    assert runtime.snapshot() == checkpoint
    assert runtime.due_input_clock_references(2.749) == []
    assert runtime.due_input_clock_references(2.75) == [1]
    assert runtime.clocked_output_cache() == {"mode": 2, "value": [1.5, 2.5]}
    assert runtime.take_event_outputs() == {}


@pytest.mark.parametrize(("section", "field", "value", "message"), [
    (0, "valueReference", True, "Clock reference"),
    (1, "valueReference", 1, "Clock reference"),
    (0, "intervalVariability", "tunable", "configuration does not match"),
    (0, "interval", 0, "invalid periodic"),
    (0, "shift", float("nan"), "Clock shift"),
    (1, "interval", -0.1, "invalid aperiodic"),
    (1, "nextTime", 3.0, "invalid aperiodic"),
    (0, "hasTicked", 1, "tick metadata"),
    (0, "nextTime", 1.9, "before the simulation time"),
    (0, "lastTickTime", 2.1, "after the simulation time"),
    ("cache", "value", "invalid", "output array"),
    ("cache", "value", [1.0], "output size"),
    ("cache", "value", [1.0, None], "output value"),
    ("cache", "extra", 0, "missing clocked output values"),
])
def test_invalid_checkpoint_does_not_mutate_the_live_schedule(section, field, value, message):
    runtime = make_runtime(ClockedModel())
    before = runtime.snapshot()
    invalid = deepcopy(before)
    target = invalid["clockedOutputCache"] if section == "cache" else invalid["clockSchedules"][section]
    target[field] = value

    with pytest.raises(ValueError, match=message):
        runtime.restore_snapshot(invalid, 2.0)

    assert runtime.snapshot() == before


def test_malformed_clock_vector_is_not_published(monkeypatch):
    fmu = ClockedModel()
    runtime = make_runtime(fmu)
    active = runtime.activate_input_clocks({1}, 2.25)
    monkeypatch.setattr(fmu, "getClock", lambda _references: [])

    with pytest.raises(RuntimeError, match="invalid number of output Clock values"):
        runtime.capture_event_outputs(active)

    assert runtime.take_event_outputs() == {}
    assert runtime.clocked_output_cache()["value"] == [0.0, 0.0]
