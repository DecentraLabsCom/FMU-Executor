from __future__ import annotations

import math
import platform
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import config, fmi_model_exchange
from app.engine import FmuSession
from app.fmi_model_exchange import FmiModelExchangeIntegrator


def test_event_iteration_accumulates_state_and_nominal_change_flags():
    integrator = FmiModelExchangeIntegrator.__new__(FmiModelExchangeIntegrator)
    integrator._fmi_major = "3"
    integrator._fmu = Mock()
    integrator._fmu.updateDiscreteStates.side_effect = [
        (True, False, True, False, False, 0.0),
        (False, False, False, True, False, 0.0),
    ]

    assert integrator._update_discrete_states(0.0) is False
    assert integrator._event_nominals_changed is True
    assert integrator._event_states_changed is True
    assert integrator._next_event_time_defined is False
    assert integrator._next_event_time is None


def test_model_exchange_integrator_accepts_fmi_default_experiment_tolerance_string(monkeypatch):
    solver_arguments = {}

    def create_solver(**kwargs):
        solver_arguments.update(kwargs)
        return object()

    monkeypatch.setattr(fmi_model_exchange, "CVodeSolver", create_solver)
    fmu = Mock()
    fmu.updateDiscreteStates.return_value = (False, False, False, False, False, 0.0)
    model_description = SimpleNamespace(
        fmiVersion="3.0",
        numberOfContinuousStates=1,
        numberOfEventIndicators=0,
    )

    FmiModelExchangeIntegrator(
        fmu,
        model_description,
        start_time=0.0,
        max_step=0.01,
        relative_tolerance="1e-6",
    )

    assert solver_arguments["relativeTolerance"] == 1e-6


@pytest.mark.skipif(
    sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"},
    reason="The bundled reference FMUs provide Windows/Linux x86-64 binaries",
)
@pytest.mark.parametrize("model_name", ["BouncingBall", "VanDerPol", "SimpleDAE"])
def test_native_model_exchange_checkpoint_restores_and_continues(model_name, tmp_path, monkeypatch):
    reference = Path(__file__).resolve().parents[1] / "examples" / "reference-fmus" / f"{model_name}.fmu"
    fmu_path = tmp_path / reference.name
    shutil.copyfile(reference, fmu_path)
    extraction_root = tmp_path / "extract"
    extraction_root.mkdir()
    monkeypatch.setattr(config, "FMU_ROOT", tmp_path)
    monkeypatch.setattr(config, "TEMP_DIR", extraction_root)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")

    session = FmuSession(f"checkpoint-{model_name}", fmu_path)
    try:
        session.load()
        initialized = session.initialize(
            start_time=0.0, stop_time=0.2, step_size=0.01, execution_interface="ModelExchange",
        )
        assert initialized["executionInterface"] == "ModelExchange"
        for _ in range(5):
            session.step()
        checkpoint_outputs = session.get_outputs()["outputs"]
        snapshot = session.capture_fmu_state()
        for _ in range(5):
            session.step()
        expected_outputs = session.get_outputs()["outputs"]

        session.restore_fmu_state(snapshot)
        restored = session.get_outputs()
        assert restored["time"] == pytest.approx(0.05)
        assert restored["outputs"]
        for name, value in checkpoint_outputs.items():
            assert restored["outputs"][name] == pytest.approx(value, rel=1e-9, abs=1e-8)

        session.resume()
        for _ in range(5):
            session.step()
        replayed = session.get_outputs()
        assert replayed["time"] == pytest.approx(0.1)
        assert replayed["outputs"].keys() == expected_outputs.keys()
        for name, value in expected_outputs.items():
            # A restored solver restarts its numerical history; compare within
            # integration tolerance rather than requiring bit-identical steps.
            assert replayed["outputs"][name] == pytest.approx(value, rel=1e-3, abs=1e-4)
    finally:
        session.terminate()


@pytest.mark.skipif(
    sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"},
    reason="The bundled SimpleDAE fixture provides Windows/Linux x86-64 binaries",
)
def test_native_reconfiguration_changes_solver_without_resetting_time(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "examples/reference-fmus/SimpleDAE.fmu"
    path = tmp_path / source.name
    shutil.copyfile(source, path)
    extraction_root = tmp_path / "extract"
    extraction_root.mkdir()
    monkeypatch.setattr(config, "FMU_ROOT", tmp_path)
    monkeypatch.setattr(config, "TEMP_DIR", extraction_root)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")

    session = FmuSession("solver-transition", path)
    try:
        session.load()
        session.initialize(
            stop_time=0.2, step_size=0.01, tolerance=1e-7,
            execution_interface="ModelExchange", parameters={"u1": 0.3, "u2": 0.2},
        )
        for _ in range(5):
            session.step()
        before = session.get_outputs()
        assert before["time"] == pytest.approx(0.05)

        session.reconfigure_structural_parameters({"ODE_DAE_Switch": True})
        switched = session.capture_fmu_state()["simulation"]
        assert switched["executionMode"] == "fmiLsDae"
        assert switched["time"] == pytest.approx(before["time"])
        for _ in range(5):
            session.step()

        session.set_inputs({"u1": 0.1, "u2": 0.4})
        for _ in range(5):
            session.step()
        dae = session.get_outputs()
        assert dae["time"] == pytest.approx(0.15)
        assert all(math.isfinite(value) for value in dae["outputs"].values())
        # In DAE mode y2 includes the nonzero algebraic contribution.
        assert abs(dae["outputs"]["y2"] - math.sin(0.1 * 0.4)) > 0.01

        session.reconfigure_structural_parameters({"ODE_DAE_Switch": False})
        assert session.capture_fmu_state()["simulation"]["executionMode"] == "modelExchange"
        for _ in range(5):
            session.step()
        ode = session.get_outputs()
        assert ode["time"] == pytest.approx(0.2)
        assert ode["outputs"]["y1"] == pytest.approx(math.sin(0.4))
        assert ode["outputs"]["y2"] == pytest.approx(math.sin(0.1 * 0.4))
    finally:
        session.terminate()


@pytest.mark.skipif(
    sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"},
    reason="The bundled reference FMUs provide Windows/Linux x86-64 binaries",
)
@pytest.mark.parametrize(("model", "derivatives", "discrete"), [
    ("BouncingBall", "getDerivatives", "newDiscreteStates"),
    ("VanDerPol", "getContinuousStateDerivatives", "updateDiscreteStates"),
])
def test_external_integrator_advances_real_model_and_enforces_fmi_modes(
    model, derivatives, discrete, tmp_path, monkeypatch,
):
    source = Path(__file__).resolve().parents[1] / "examples" / "reference-fmus" / f"{model}.fmu"
    path = tmp_path / source.name
    shutil.copyfile(source, path)
    extraction_root = tmp_path / "extract"
    extraction_root.mkdir()
    monkeypatch.setattr(config, "FMU_ROOT", tmp_path)
    monkeypatch.setattr(config, "TEMP_DIR", extraction_root)

    session = FmuSession(f"external-{model}", path)

    def call(operation, **arguments):
        return session.model_exchange_call(operation, arguments)

    try:
        session.load()
        session.initialize(
            start_time=0.0, stop_time=0.1, step_size=0.01, execution_interface="ModelExchange",
            external_solver=True, defer_initialization_exit=True,
        )
        assert call("getNumberOfContinuousStates") == {"value": 2}
        with pytest.raises(RuntimeError, match="requires continuous mode"):
            call("completedIntegratorStep")
        assert call("exitInitializationMode") == {"mode": "event"}
        for _ in range(10):
            if not call(discrete)["discreteStatesNeedUpdate"]:
                break
        else:
            pytest.fail("The FMU did not converge in initialization event mode")
        assert call("enterContinuousTimeMode") == {"mode": "continuous"}
        initial = call("getContinuousStates")["values"]
        slope = call(derivatives)["values"]
        assert len(slope) == 2 and any(slope)
        assert len(call("getEventIndicators")["values"]) == call("getNumberOfEventIndicators")["value"]
        assert all(nominal > 0 for nominal in call("getNominalsOfContinuousStates")["values"])

        with pytest.raises(ValueError, match="unexpected size"):
            call("setContinuousStates", values=[0])
        assert call("getContinuousStates")["values"] == initial
        step = 0.01
        advanced = [value + step * derivative for value, derivative in zip(initial, slope, strict=True)]
        call("setTime", time=step)
        call("setContinuousStates", values=advanced)
        assert call("completedIntegratorStep", noSetFMUStatePriorToCurrentPoint=False) == {
            "enterEventMode": False, "terminateSimulation": False,
        }
        assert call("getContinuousStates")["values"] == pytest.approx(advanced)
        assert session.get_outputs()["time"] == pytest.approx(step)

        assert call("enterEventMode") == {"mode": "event"}
        assert call(discrete)["terminateSimulation"] is False
        call("enterContinuousTimeMode")
        with pytest.raises(ValueError, match="rollback boundary"):
            call("setTime", time=0.0)
        with pytest.raises(ValueError, match="defined stop time"):
            call("setTime", time=0.2)
        assert session.get_outputs()["time"] == pytest.approx(step)
    finally:
        session.terminate()


@pytest.fixture
def external_solver_call(request, tmp_path, monkeypatch):
    if sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"}:
        pytest.skip("The bundled reference FMUs provide Windows/Linux x86-64 binaries")
    source = Path(__file__).resolve().parents[1] / "examples/reference-fmus" / f"{request.param}.fmu"
    path = tmp_path / source.name
    shutil.copyfile(source, path)
    extraction_root = tmp_path / "extract"
    extraction_root.mkdir()
    monkeypatch.setattr(config, "FMU_ROOT", tmp_path)
    monkeypatch.setattr(config, "TEMP_DIR", extraction_root)

    session = FmuSession(f"external-values-{request.param}", path)

    def call(operation, arguments=None):
        return session.model_exchange_call(operation, {} if arguments is None else arguments)

    try:
        session.load()
        session.initialize(
            start_time=0.0, stop_time=1.0, step_size=0.1, execution_interface="ModelExchange",
            external_solver=True, defer_initialization_exit=True,
        )
        yield call
    finally:
        session.terminate()


@pytest.mark.parametrize("external_solver_call", ["Feedthrough"], indirect=True)
def test_fmi2_external_solver_reads_typed_feedthrough_values_and_rejects_mixed_writes(external_solver_call):
    call = external_solver_call
    assert call("setValues", {"valueType": "Float64", "valueReferences": [5, 7], "values": [3, 4]}) == {
        "values": [3, 4],
    }
    call("setValues", {"valueType": "Boolean", "valueReferences": [27], "values": [True]})
    call("setValues", {"valueType": "String", "valueReferences": [29], "values": ["test-tag"]})
    call("exitInitializationMode")
    assert call("newDiscreteStates")["discreteStatesNeedUpdate"] is False
    call("enterContinuousTimeMode")
    call("setTime", {"time": 0.5})

    assert call("getValues", {"valueType": "Float64", "valueReferences": [0, 5, 8]}) == {"values": [0.5, 3, 4]}
    assert call("getValues", {"valueType": "Boolean", "valueReferences": [28]}) == {"values": [True]}
    assert call("getValues", {"valueType": "String", "valueReferences": [30]}) == {"values": ["test-tag"]}
    with pytest.raises(ValueError, match="cannot be modified during runtime"):
        call("setValues", {"valueType": "Real", "valueReferences": [7, 5], "values": [12, 13]})
    with pytest.raises(ValueError, match="unknown or differently typed variable"):
        call("getValues", {"valueType": "Boolean", "valueReferences": [28, 8]})
    with pytest.raises(ValueError, match="references are invalid"):
        call("getValues", {"valueType": "Real", "valueReferences": [True]})
    assert call("getValues", {"valueType": "Real", "valueReferences": [5, 8]}) == {"values": [3, 4]}


@pytest.mark.parametrize("external_solver_call", ["StateSpace"], indirect=True)
def test_fmi3_external_solver_flattens_arrays_and_uses_updated_state_and_input(external_solver_call):
    call = external_solver_call
    call("setValues", {"valueType": "Real", "valueReferences": [8, 9], "values": [2, 3, 4, 0, 1, 2]})
    assert call("getValues", {"valueType": "Float64", "valueReferences": [8, 0, 9]}) == {
        "values": [2, 3, 4, 0, 0, 1, 2],
    }
    call("exitInitializationMode")
    assert call("updateDiscreteStates")["discreteStatesNeedUpdate"] is False
    call("enterContinuousTimeMode")
    assert call("getValues", {"valueType": "Float64", "valueReferences": [10]}) == {"values": [0, 1, 2]}

    call("setTime", {"time": 0.25})
    call("setValues", {"valueType": "Float64", "valueReferences": [11, 9], "values": [9, 8, 7, 1, 2, 3]})
    assert call("getContinuousStates") == {"values": [9, 8, 7]}
    assert call("getContinuousStateDerivatives") == {"values": [10, 10, 10]}
    with pytest.raises(ValueError, match="unexpected value count"):
        call("setValues", {"valueType": "Float64", "valueReferences": [11, 9], "values": [1, 2, 3, 4]})
    assert call("getValues", {"valueType": "Float64", "valueReferences": [0, 10]}) == {
        "values": [0.25, 10, 10, 10],
    }
