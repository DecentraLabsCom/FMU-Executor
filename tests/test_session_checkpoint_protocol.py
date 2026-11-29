from __future__ import annotations

import shutil
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fmpy import platform_tuple, sharedLibraryExtension
from starlette.websockets import WebSocketDisconnect

from app import config, engine, main, process_runner, session_registry


@pytest.fixture
def native_session_client(tmp_path, monkeypatch):
    reference = Path(__file__).resolve().parents[1] / "examples/reference-fmus/Stair.fmu"
    with zipfile.ZipFile(reference) as archive:
        if f"binaries/{platform_tuple}/Stair{sharedLibraryExtension}" not in archive.namelist():
            pytest.skip(f"The bundled Stair FMU does not support {platform_tuple}")
    fmu_root = tmp_path / "fmu"
    fmu_root.mkdir()
    shutil.copyfile(reference, fmu_root / reference.name)
    temp = tmp_path / "runtime"
    temp.mkdir()
    state = tmp_path / "state"
    monkeypatch.setattr(config, "FMU_ROOT", fmu_root)
    monkeypatch.setattr(config, "TEMP_DIR", temp)
    monkeypatch.setattr(config, "STATE_DIR", state)
    monkeypatch.setattr(config, "internal_token", lambda: "websocket-fixture-token")
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    monkeypatch.setattr(main._simulation_store, "database_path", state / "simulations.sqlite3")

    # Keep the real native solver in the test process so this protocol test works on hosts
    # without the worker sandbox. ZIP snapshots, checkpoint storage, and dispatch are real.
    def native_session(*args, resource_policy=None, **kwargs):
        return engine.FmuSession(*args, **kwargs)

    monkeypatch.setattr(process_runner, "RealtimeSession", native_session)
    with TestClient(main.app) as client:
        yield client


def station_context(reservation="checkpoint-owner", **extra):
    return {
        "mode": "station", "accessKey": "Stair.fmu", "labId": "reference-lab",
        "reservationKey": reservation, "claims": {}, **extra,
    }


def connect(client):
    return client.websocket_connect(
        "/internal/fmu/sessions", headers={"X-Internal-Session-Token": "websocket-fixture-token"},
    )


def command(ws, kind, **data):
    ws.send_json({"type": kind, "requestId": kind, **data})
    response = ws.receive_json()
    assert response.get("requestId") == kind, response
    return response


def exchange(ws, operation, **arguments):
    response = command(ws, "sim.modelExchangeCall", operation=operation, arguments=arguments)
    assert response["type"] == "sim.modelExchangeResult", response
    assert response["operation"] == operation
    return response["result"]


def test_native_checkpoint_replays_the_same_fmi_event_in_a_new_session(native_session_client):
    options = {
        "startTime": 0, "stopTime": 10, "stepSize": 0.5, "executionInterface": "ModelExchange",
        "externalSolver": True, "deferInitializationExit": True, "timeMode": "external",
    }
    context = station_context()
    with connect(native_session_client) as ws:
        created = command(ws, "session.create", gatewayContext=context)
        assert created["type"] == "session.created", created
        assert command(ws, "sim.modelExchangeCall", operation="setTime", arguments={"time": 0})["code"] == (
            "MODEL_EXCHANGE_EXTERNAL_SOLVER_NOT_ACTIVE"
        )
        initialized = command(ws, "sim.initialize", options=options)
        assert initialized.get("_restoredModelExchangeMode") == "initialization", initialized
        assert command(ws, "sim.start")["code"] == "EXTERNAL_STEP_MODE"
        assert command(ws, "sim.modelExchangeCall", operation="getContinuousStates", arguments={"size": 0})["code"] == (
            "INVALID_MODEL_EXCHANGE_ARGUMENTS"
        )
        assert command(ws, "sim.modelExchangeCall", operation="readLog", arguments={})["code"] == (
            "UNSUPPORTED_MODEL_EXCHANGE_OPERATION"
        )
        assert command(ws, "sim.modelExchangeCall", operation="completedIntegratorStep")["code"] == (
            "MODEL_EXCHANGE_CALL_FAILED"
        )
        exchange(ws, "exitInitializationMode")
        scheduled = exchange(ws, "updateDiscreteStates")
        assert scheduled["nextEventTimeDefined"] is True
        event_time = scheduled["nextEventTime"]
        exchange(ws, "enterContinuousTimeMode")
        initial = command(ws, "sim.getOutputs", variables=["counter"])["values"]["counter"]
        captured = command(ws, "sim.captureFMUState")
        assert captured["type"] == "sim.fmuState" and captured["simTime"] == 0
        checkpoint = captured["checkpoint"]

        exchange(ws, "setTime", time=event_time)
        exchange(ws, "enterEventMode")
        next_event = exchange(ws, "updateDiscreteStates")
        expected = command(ws, "sim.getOutputs", variables=["counter"])["values"]["counter"]
        assert expected == initial + 1
        assert command(ws, "session.terminate")["type"] == "session.closed"

    with connect(native_session_client) as ws:
        other = command(ws, "session.create", gatewayContext=station_context("someone-else"))
        assert other["type"] == "session.created", other
        assert command(ws, "sim.initialize", options=options, checkpoint=checkpoint)["code"] == (
            "INVALID_FMU_STATE_CHECKPOINT"
        )

    with connect(native_session_client) as ws:
        new_session = command(ws, "session.create", gatewayContext=context)
        assert new_session["sessionId"] != created["sessionId"]
        recovered = command(ws, "sim.initialize", options=options, checkpoint=checkpoint)
        assert recovered["_restoredModelExchangeMode"] == "continuous", recovered
        assert (recovered["executionInterface"], recovered["externalSolver"]) == ("ModelExchange", True)
        assert recovered["simTime"] == pytest.approx(0)
        assert command(ws, "sim.restoreFMUState", checkpoint=checkpoint, variables=["counter", "counter"])["code"] == (
            "INVALID_FMU_STATE_OPTIONS"
        )
        assert command(ws, "sim.restoreFMUState", checkpoint=checkpoint, variables=["time"])["code"] == (
            "UNKNOWN_OUTPUT_VARIABLE"
        )
        restored = command(ws, "sim.restoreFMUState", checkpoint=checkpoint, variables=["counter"])
        assert restored["type"] == "sim.state", restored
        assert restored["outputs"] == {"counter": initial}
        assert restored["_restoredModelExchangeMode"] == "continuous"
        exchange(ws, "setTime", time=event_time)
        exchange(ws, "enterEventMode")
        assert exchange(ws, "updateDiscreteStates") == next_event
        assert command(ws, "sim.getOutputs", variables=["counter"])["values"] == {"counter": expected}


def test_realtime_session_sends_final_progress_and_remains_queryable(native_session_client):
    with connect(native_session_client) as ws:
        opened = command(ws, "session.create", gatewayContext=station_context())
        initialized = command(ws, "sim.initialize", options={
            "startTime": 0, "stopTime": 0.04, "stepSize": 0.02, "timeMode": "realtime",
            "executionInterface": "ModelExchange",
        })
        assert initialized.get("state") == "initialized", initialized
        assert command(ws, "sim.start")["state"] == "running"
        message = ws.receive_json()
        while message["type"] == "sim.progress" and message["simTime"] < 0.04:
            message = ws.receive_json()
        assert message["type"] == "sim.progress" and message["simTime"] == pytest.approx(0.04)
        assert message["sessionId"] == opened["sessionId"]
        stopped = ws.receive_json()
        assert (stopped["type"], stopped["state"], stopped["simTime"]) == ("sim.state", "stopped", 0.04)
        assert command(ws, "sim.getOutputs", variables=["counter"])["simTime"] == pytest.approx(0.04)


def test_reservation_end_closes_the_socket_before_the_token_expires(native_session_client):
    now = time.time()
    context = station_context(claims={"exp": now + 30, "reservationEndsAt": now + 1})
    with connect(native_session_client) as ws:
        created = command(ws, "session.create", gatewayContext=context)
        assert created["type"] == "session.created", created
        ended = ws.receive_json()
        assert ended == {"type": "session.closed", "sessionId": created["sessionId"], "reason": "reservation_ended"}
        with pytest.raises(WebSocketDisconnect) as disconnect:
            ws.receive_json()
        assert disconnect.value.code == 4003
        assert disconnect.value.reason == "RESERVATION_ENDED"
    assert session_registry.get_attachable_session(created["sessionId"]) is None
