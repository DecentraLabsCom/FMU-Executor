from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.fmi3_clock_scheduler import Fmi3InputClockSchedule
from app.fmi_ls_dae import MAX_EQUATIONS, Fmi3DaeIntegrator, parse_fmi_ls_dae_manifest


NS = "http://fmi-standard.org/fmi-ls-manifest"


def _model_description():
    state = SimpleNamespace(name="x", valueReference=2, type="Float64", causality="local", variability="continuous", initial="exact", shape=None, dimensions=[])
    derivative = SimpleNamespace(name="der_x", valueReference=3, type="Float64", causality="local", variability="continuous", initial="calculated", shape=None, dimensions=[], derivative=state)
    variables = [
        SimpleNamespace(name="time", valueReference=0, type="Float64", causality="independent", variability="continuous", shape=None, dimensions=[]),
        SimpleNamespace(name="enableDAE", valueReference=1, type="Boolean", causality="structuralParameter", variability="tunable", shape=None, dimensions=[]),
        state,
        derivative,
        SimpleNamespace(name="z", valueReference=4, type="Float64", causality="local", variability="continuous", shape=None, dimensions=[]),
        SimpleNamespace(name="u", valueReference=5, type="Float64", causality="input", variability="continuous", shape=None, dimensions=[]),
        SimpleNamespace(name="y", valueReference=6, type="Float64", causality="output", variability="continuous", shape=None, dimensions=[]),
        SimpleNamespace(name="res", valueReference=7, type="Float64", causality="local", variability="continuous", shape=None, dimensions=[]),
        SimpleNamespace(name="z_event", valueReference=8, type="Float64", causality="local", variability="continuous", shape=None, dimensions=[]),
    ]
    return SimpleNamespace(
        fmiVersion="3.0",
        modelExchange=object(),
        modelVariables=variables,
    )


def _manifest(model_structure: str | None = None) -> bytes:
    structure = model_structure or """
      <Output valueReference="6" dependencies="2 4 5" dependenciesKind="dependent dependent dependent"/>
      <ContinuousStateDerivative valueReference="3" dependencies="2 4 5" dependenciesKind="dependent dependent dependent"/>
      <InitialUnknown valueReference="3" dependencies="2 4 5" dependenciesKind="dependent dependent dependent"/>
      <InitialUnknown valueReference="4" dependencies="2 4 5" dependenciesKind="dependent dependent dependent"/>
      <EventIndicator valueReference="8" dependencies="2" dependenciesKind="dependent"/>
      <Residual valueReference="7" dependencies="2 4 5" dependenciesKind="dependent dependent dependent"/>
    """
    return f"""<fmiDAEManifest xmlns:fmi-ls="{NS}"
        fmi-ls:fmi-ls-name="org.fmi-standard.fmi-ls-dae"
        fmi-ls:fmi-ls-version="1.0.0-alpha.1"
        fmi-ls:fmi-ls-description="Layered standard for DAE support in FMI.">
      <EnableDAEParameter valueReference="1"/>
      <AlgebraicVariables><AlgebraicVariable valueReference="4"/></AlgebraicVariables>
      <ModelStructure>{structure}</ModelStructure>
    </fmiDAEManifest>""".encode()


def test_dae_manifest_parses_complete_core_model_structure_and_dependencies():
    definition = parse_fmi_ls_dae_manifest(_manifest(), _model_description())

    assert definition.enable_dae_variable_name == "enableDAE"
    assert definition.algebraic_names == ("z",)
    assert definition.residual_names == ("res",)
    assert definition.derivative_value_references == (3,)
    assert definition.initial_unknown_value_references == (3, 4)
    assert definition.event_indicator_value_references == (8,)
    residual = next(item for item in definition.model_structure if item.kind == "Residual")
    assert residual.dependencies == (2, 4, 5)
    assert residual.dependencies_kind == ("dependent", "dependent", "dependent")


def test_dae_manifest_rejects_unknown_model_structure_elements():
    structure = '<Invariant valueReference="7"/>'
    with pytest.raises(ValueError, match="unsupported ModelStructure element"):
        parse_fmi_ls_dae_manifest(_manifest(structure), _model_description())

    namespaced_structure = '<x:Output xmlns:x="urn:invalid" valueReference="6"/>'
    with pytest.raises(ValueError, match="unsupported ModelStructure element"):
        parse_fmi_ls_dae_manifest(_manifest(namespaced_structure), _model_description())


def test_dae_manifest_rejects_invalid_dependency_references_and_kinds():
    bad_reference = '<Residual valueReference="7" dependencies="999"/>'
    with pytest.raises(ValueError, match="unknown dependency valueReference"):
        parse_fmi_ls_dae_manifest(_manifest(bad_reference), _model_description())

    bad_kind_count = '<Residual valueReference="7" dependencies="2 4" dependenciesKind="dependent"/>'
    with pytest.raises(ValueError, match="dependenciesKind count"):
        parse_fmi_ls_dae_manifest(_manifest(bad_kind_count), _model_description())

    output_dependency = '<Output valueReference="6" dependencies="6"/>'
    with pytest.raises(ValueError, match="dependencies must reference known"):
        parse_fmi_ls_dae_manifest(_manifest(output_dependency), _model_description())


def test_dae_manifest_rejects_invalid_model_structure_order():
    structure = '<Residual valueReference="7"/><Output valueReference="6"/>'
    with pytest.raises(ValueError, match="invalid ModelStructure order"):
        parse_fmi_ls_dae_manifest(_manifest(structure), _model_description())


def test_dae_manifest_validates_output_and_initial_unknown_roles():
    invalid_output = '<Output valueReference="4"/>'
    with pytest.raises(ValueError, match="Output must reference an output"):
        parse_fmi_ls_dae_manifest(_manifest(invalid_output), _model_description())

    event_indicator_as_initial_unknown = '<InitialUnknown valueReference="8"/>'
    with pytest.raises(ValueError, match="does not reference an initialization unknown"):
        parse_fmi_ls_dae_manifest(_manifest(event_indicator_as_initial_unknown), _model_description())


def test_dae_manifest_restricts_initial_unknown_dependency_kinds():
    structure = '<InitialUnknown valueReference="3" dependencies="2" dependenciesKind="tunable"/>'
    with pytest.raises(ValueError, match="unsupported dependenciesKind"):
        parse_fmi_ls_dae_manifest(_manifest(structure), _model_description())


def test_dae_manifest_requires_layered_standard_description():
    xml = _manifest().replace(
        b' fmi-ls:fmi-ls-description="Layered standard for DAE support in FMI."',
        b"",
    )
    with pytest.raises(ValueError, match="description is missing or unsupported"):
        parse_fmi_ls_dae_manifest(xml, _model_description())


def test_dae_manifest_event_indicator_count_must_match_model_description():
    model_description = _model_description()
    model_description.numberOfEventIndicators = 0
    with pytest.raises(ValueError, match="EventIndicator declarations do not match"):
        parse_fmi_ls_dae_manifest(_manifest(), model_description)


def test_dae_manifest_matches_residual_arrays_to_resolved_structural_dimensions():
    model = _model_description()
    channels = SimpleNamespace(name="channels", valueReference=9, type="UInt64", causality="structuralParameter", start=2)
    model.modelVariables.append(channels)
    variables = {item.name: item for item in model.modelVariables}
    variables["z"].dimensions = [
        SimpleNamespace(start=2),
        SimpleNamespace(variable=SimpleNamespace(start=3)),
        SimpleNamespace(valueReference=9),
    ]
    variables["res"].shape = (3, 4)
    definition = parse_fmi_ls_dae_manifest(_manifest(), model)
    assert definition.algebraic_value_references == (4,)
    assert definition.residual_value_references == (7,)

    channels.start = 3
    with pytest.raises(ValueError, match="must contain the same number of values"):
        parse_fmi_ls_dae_manifest(_manifest(), model)


@pytest.mark.parametrize(("dimension", "message"), [
    (SimpleNamespace(valueReference=99), "unresolved dimension"),
    (SimpleNamespace(start=True), "invalid dimension"),
    (SimpleNamespace(start=2.5), "invalid dimension"),
    (SimpleNamespace(start=MAX_EQUATIONS + 1), "equation count exceeds"),
])
def test_dae_manifest_refuses_unusable_algebraic_dimensions(dimension, message):
    model = _model_description()
    algebraic = next(variable for variable in model.modelVariables if variable.name == "z")
    algebraic.dimensions = [dimension]
    with pytest.raises(ValueError, match=message):
        parse_fmi_ls_dae_manifest(_manifest(), model)


@pytest.fixture
def clocked_dae():
    output_clock = SimpleNamespace(name="resultTick", valueReference=10, type="Clock", causality="output")
    local_clock = SimpleNamespace(name="solverTick", valueReference=11, type="Clock", causality="local")
    input_clock = SimpleNamespace(name="request", valueReference=20, type="Clock", causality="input")
    levels = SimpleNamespace(name="levels", valueReference=12, clocks=[output_clock], type="Float64", shape=(2,))
    status = SimpleNamespace(name="status", valueReference=13, clocks=[input_clock], type="Enumeration")
    label = SimpleNamespace(name="label", valueReference=14, clocks=[local_clock], type="String")
    history = SimpleNamespace(name="history", valueReference=15, clocks=[local_clock], type="Float32")
    variables = [output_clock, local_clock, input_clock, levels, status, label, history]
    slave = Mock(spec=["getClock", "getFloat64", "getInt64", "getString"])

    def make_integrator():
        # Exercise the FMI event layer independently of IDAS's numeric solver.
        dae = Fmi3DaeIntegrator.__new__(Fmi3DaeIntegrator)
        dae._fmu = slave
        dae._model_description = SimpleNamespace(modelVariables=variables)
        dae._variables_by_reference = {variable.valueReference: variable for variable in variables}
        dae._clock_schedules = [
            Fmi3InputClockSchedule(20, "fixed", 0.5, 0.0, 1.5, 1.0, has_ticked=True),
            Fmi3InputClockSchedule(30, "countdown", None, 0.0, None, 0.0),
        ]
        dae._output_clock_variables = [output_clock]
        dae._clocked_output_variables = [levels, status, label]
        dae._clocked_state_variables = [history]
        dae._next_event_time_defined = True
        dae._next_event_time = 2.0
        dae._clocked_output_cache = {}
        dae._pending_event_outputs = {}
        return dae

    return make_integrator, slave


def test_dae_bound_values_follow_both_local_and_output_clocks_and_survive_solver_restart(clocked_dae):
    make_integrator, slave = clocked_dae
    dae = make_integrator()
    active = {10: True, 11: True}
    slave.getClock.side_effect = lambda references: [active[reference] for reference in references]
    slave.getFloat64.return_value = [0.25, 3.5]
    slave.getInt64.return_value = [2]
    slave.getString.return_value = ["ready"]

    dae._capture_event_outputs({20})

    slave.getFloat64.assert_called_once_with([12], nValues=2)
    slave.getInt64.assert_called_once_with([13])
    slave.getString.assert_called_once_with([14])
    assert dae.take_event_outputs() == {"resultTick": True, "levels": [0.25, 3.5], "status": 2, "label": "ready"}
    active.update({10: False, 11: False})
    dae._capture_event_outputs(set())
    assert dae.take_event_outputs() == {"resultTick": False}
    assert dae.clocked_output_cache() == {"levels": [0.25, 3.5], "status": 2, "label": "ready"}
    assert slave.getFloat64.call_count == slave.getString.call_count == 1

    recovered = make_integrator()
    recovered._clock_schedules[0].next_time = 2.5
    recovered.restore_event_schedule(dae.snapshot_event_schedule(), current_time=1.0)
    assert recovered.snapshot_event_schedule() == dae.snapshot_event_schedule()
    assert recovered._next_time_event() == 1.5
    assert recovered.take_event_outputs() == {}


@pytest.mark.parametrize(("path", "value", "message"), [
    (("nextEventTimeDefined",), 1, "invalid DAE event metadata"),
    (("nextEventTime",), "later", "invalid DAE event time"),
    (("nextEventTime",), 0.99, "DAE event before"),
    (("clockSchedules",), [], "invalid DAE clock metadata"),
    (("clockSchedules", 0), None, "invalid DAE clock metadata"),
    (("clockSchedules", 0, "valueReference"), True, "invalid DAE clock reference"),
    (("clockSchedules", 0, "valueReference"), 300, "invalid DAE clock reference"),
    (("clockSchedules", 0, "intervalVariability"), "changing", "configuration does not match"),
    (("clockSchedules", 0, "interval"), "0.5", "invalid DAE clock interval"),
    (("clockSchedules", 0, "shift"), float("inf"), "invalid DAE clock shift"),
    (("clockSchedules", 0, "hasTicked"), 1, "invalid DAE clock tick"),
    (("clockSchedules", 0, "nextTime"), 0.5, "DAE clock before"),
    (("clockSchedules", 0, "lastTickTime"), 1.25, "DAE clock tick after"),
    (("clockedOutputCache",), [], "invalid DAE clocked output metadata"),
    (("clockedOutputCache",), {"missing": 42}, "unknown DAE clocked output"),
    (("clockedOutputCache",), {"levels": 42}, "invalid DAE clocked output array"),
    (("clockedOutputCache",), {"levels": [42]}, "invalid DAE clocked output size"),
    (("clockedOutputCache",), {"status": "invalid"}, "invalid DAE clocked output value"),
])
def test_dae_checkpoint_rejects_inconsistent_event_and_clock_state(clocked_dae, path, value, message):
    make_integrator, _slave = clocked_dae
    dae = make_integrator()
    valid = dae.snapshot_event_schedule()
    invalid = deepcopy(valid)
    parent = invalid
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value

    with pytest.raises(ValueError, match=message):
        dae.restore_event_schedule(invalid, current_time=1.0)
    assert dae.snapshot_event_schedule() == valid
