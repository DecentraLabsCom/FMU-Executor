from types import SimpleNamespace

import pytest

from app.fmi3_clock_scheduler import (
    FMI3_INTERVAL_CHANGED,
    FMI3_INTERVAL_NOT_YET_KNOWN,
    FMI3_INTERVAL_UNCHANGED,
    consume_fmi3_clock_ticks,
    due_fmi3_clock_references,
    read_fmi3_input_clock_schedules,
    refresh_fmi3_clock_schedules,
)


def clock(reference, variability, **attributes):
    return SimpleNamespace(
        type="Clock", causality="input", valueReference=reference,
        intervalVariability=variability, **attributes,
    )


def schedules(fmu, *variables, start=10):
    return read_fmi3_input_clock_schedules(
        fmu, SimpleNamespace(modelVariables=variables), start,
    )


class IntervalSource:
    def __init__(self):
        self.intervals = {}
        self.reads = []
        self.negotiated = {}

    def getIntervalDecimal(self, references, intervals, qualifiers):
        reference = references[0]
        self.reads.append(reference)
        qualifiers[0], intervals[0] = self.intervals[reference]

    def getShiftDecimal(self, references, shifts):
        shifts[0] = 0.25

    def setIntervalDecimal(self, references, intervals):
        self.negotiated[references[0]] = intervals[0]


def test_declared_periodic_clocks_keep_phase_at_nonzero_start():
    source = IntervalSource()
    refs, active = schedules(
        source,
        clock(1, "triggered"),
        clock(2, None, declaredType=SimpleNamespace(
            intervalVariability="constant", intervalDecimal=0.5,
            shiftCounter=1, resolution=4,
        )),
        clock(3, "fixed", intervalDecimal=0.5, shiftDecimal=0.25),
    )

    assert refs == [1, 2, 3]
    assert source.negotiated == {3: 0.5}
    assert due_fmi3_clock_references(active, 10.24) == []
    assert due_fmi3_clock_references(active, 10.25 - 1e-13) == [2, 3]
    consume_fmi3_clock_ticks(active, {2, 3}, 10.25)
    assert due_fmi3_clock_references(active, 10.5) == []
    assert due_fmi3_clock_references(active, 10.75) == [2, 3]


def test_countdown_rebases_unchanged_interval_and_can_become_dormant():
    source = IntervalSource()
    source.intervals[4] = (FMI3_INTERVAL_NOT_YET_KNOWN, 0)
    _, active = schedules(source, clock(4, "countdown"))
    assert due_fmi3_clock_references(active, 11) == []

    source.intervals[4] = (FMI3_INTERVAL_CHANGED, 2)
    refresh_fmi3_clock_schedules(source, active, 11, set())
    source.intervals[4] = (FMI3_INTERVAL_UNCHANGED, 0)
    refresh_fmi3_clock_schedules(source, active, 12, set())
    assert due_fmi3_clock_references(active, 13) == []
    assert due_fmi3_clock_references(active, 14) == [4]

    consume_fmi3_clock_ticks(active, {4}, 14)
    source.intervals[4] = (FMI3_INTERVAL_NOT_YET_KNOWN, 0)
    refresh_fmi3_clock_schedules(source, active, 14, {4})
    assert due_fmi3_clock_references(active, 100) == []


def test_changing_clock_is_only_queried_when_activated():
    source = IntervalSource()
    source.intervals[5] = (FMI3_INTERVAL_CHANGED, 1)
    _, active = schedules(source, clock(5, "changing"))

    refresh_fmi3_clock_schedules(source, active, 10.5, set())
    assert source.reads == [5]

    consume_fmi3_clock_ticks(active, {5}, 11)
    source.intervals[5] = (FMI3_INTERVAL_CHANGED, 0.25)
    refresh_fmi3_clock_schedules(source, active, 11, {5})
    assert due_fmi3_clock_references(active, 11.24) == []
    assert due_fmi3_clock_references(active, 11.25) == [5]


def test_tunable_periodic_clock_updates_after_parameter_event_without_moving_back():
    source = IntervalSource()
    source.intervals[6] = (FMI3_INTERVAL_CHANGED, 2)
    _, active = schedules(source, clock(6, "tunable"))
    assert source.negotiated == {6: 2}

    source.intervals[6] = (FMI3_INTERVAL_CHANGED, 0.5)
    refresh_fmi3_clock_schedules(source, active, 10.1, set(), refresh_tunable_clocks=True)
    assert due_fmi3_clock_references(active, 10.24) == []
    assert due_fmi3_clock_references(active, 10.25) == [6]
    consume_fmi3_clock_ticks(active, {6}, 10.25)

    source.intervals[6] = (FMI3_INTERVAL_CHANGED, 0.1)
    refresh_fmi3_clock_schedules(source, active, 10.5, set(), refresh_tunable_clocks=True)
    assert active[0].next_time == 10.5


class FractionalIntervalSource(IntervalSource):
    def __init__(self, resolution):
        super().__init__()
        self.resolution = resolution

    def getIntervalFraction(self, references, counters, resolutions, qualifiers):
        qualifiers[0] = FMI3_INTERVAL_CHANGED
        counters[0] = 3
        resolutions[0] = self.resolution

    def getShiftFraction(self, references, counters, resolutions):
        counters[0] = 1
        resolutions[0] = 8


def test_fractional_clock_initializes_and_refreshes_through_fmpy_buffers():
    source = FractionalIntervalSource(resolution=8)
    _, active = schedules(source, clock(7, "tunable", supportsFraction=True))
    assert active[0].next_time == 10.125
    assert source.negotiated == {7: 0.375}
    assert source.reads == []

    consume_fmi3_clock_ticks(active, {7}, 10.125)
    source.resolution = 16
    refresh_fmi3_clock_schedules(source, active, 10.2, set(), refresh_tunable_clocks=True)
    assert active[0].next_time == 10.3125

    source.resolution = 0
    with pytest.raises(ValueError, match="invalid fractional interval"):
        refresh_fmi3_clock_schedules(source, active, 10.3, set(), refresh_tunable_clocks=True)
    assert active[0].next_time == 10.3125


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ([clock(1, "constant")], "must declare intervalDecimal"),
        ([clock(1, "constant", intervalDecimal=0)], "no positive interval"),
        ([clock(1, "constant", intervalDecimal=1, shiftDecimal=-1)], "negative shift"),
        ([clock(1, "countdown", intervalDecimal=1)], "obtain its interval from the FMU"),
        ([clock(True, "triggered")], "invalid valueReference"),
        ([clock(1, "triggered"), clock(1, "triggered")], "valueReferences must be unique"),
    ],
)
def test_invalid_clock_metadata_does_not_start_a_schedule(variables, message):
    with pytest.raises(ValueError, match=message):
        schedules(IntervalSource(), *variables)
