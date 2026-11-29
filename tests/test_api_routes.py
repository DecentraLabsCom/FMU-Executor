from __future__ import annotations

import base64
import hashlib
import json
import shutil
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from fmpy import platform_tuple, sharedLibraryExtension

from app import config, engine, fmu_state, fmu_storage, main, process_runner, session_registry
from tests.fmu_fixture import write_test_fmu


class FakeSlot:
    session_id = "route-session"
    _time = 0.0
    _finished_reason = None

    def __init__(self):
        self.calls = []

    def load(self): self.calls.append(("load",))
    def initialize(self, **kwargs): self.calls.append(("initialize", kwargs))
    def run_until(self, target, step_size=None): return {"time": target}
    def get_outputs(self): return {"outputs": {"result": 12}}
    def run_until_streaming(self, target, step_size=None, input_schedule=None):
        self._time = target
        return iter([{"type": "sim.outputs", "simTime": 0.5}])
    def terminate(self): self.calls.append(("terminate",))


@pytest.fixture
def route_client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "internal_token", lambda: "route-test-token")
    monkeypatch.setattr(config, "FMU_ROOT", tmp_path / "fmus")
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(fmu_storage, "_quarantine_cache", {})
    monkeypatch.setattr(main._simulation_store, "database_path", tmp_path / "state" / "simulations.sqlite3")
    config.FMU_ROOT.mkdir()
    config.TEMP_DIR.mkdir()
    return TestClient(main.app), {"X-Internal-Session-Token": "route-test-token"}


def install_fake_fmu(monkeypatch, tmp_path):
    path = tmp_path / "demo.fmu"
    write_test_fmu(path)
    monkeypatch.setattr(fmu_storage, "fmu_exists", lambda key: key == "demo.fmu")
    monkeypatch.setattr(fmu_storage, "get_fmu_path", lambda key: path)
    monkeypatch.setattr(
        fmu_storage, "inspect_fmu",
        lambda key, **kwargs: fmu_storage.inspect_fmu_path(path, access_key=key, include_hash=kwargs.get("include_hash", True)),
    )
    return path


def test_native_fmi3_scheduled_array_and_initial_binary_reach_http_result(route_client, monkeypatch):
    client, headers = route_client
    source = Path(__file__).resolve().parents[1] / "examples/reference-fmus/BinaryClockTest.fmu"
    member = f"binaries/{platform_tuple}/BinaryClockTest{sharedLibraryExtension}"
    with zipfile.ZipFile(source) as archive:
        if member not in archive.namelist():
            pytest.skip(f"Bundled BinaryClockTest has no native binary for {platform_tuple}")
    shutil.copyfile(source, config.FMU_ROOT / source.name)
    monkeypatch.setattr(config, "execution_mode", lambda: "in-process")

    response = client.post("/internal/fmu/simulations/run", headers=headers, json={
        "accessKey": source.name,
        "parameters": {"samplesIn": [0.0, 0.0], "dataIn": "AP8="},
        "options": {
            "startTime": 0.0, "stopTime": 0.12, "stepSize": 0.01,
            "outputVariables": ["samplesOut", "dataOut", "stepCount"],
        },
        "inputSchedule": [
            {"time": 0.05, "values": {"samplesIn": [1.0, -2.0]}},
        ],
    })

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["time"] == pytest.approx(0.12)
    assert result["outputs"] == {"samplesOut": [2.0, -4.0], "dataOut": "AgD/", "stepCount": 12}


def test_companion_asset_requires_the_internal_token_and_access_key(route_client):
    client, headers = route_client

    unauthorized = client.get(
        "/internal/fmu/companion-asset",
        headers={"X-FMU-Access-Key": "demo.fmu"},
    )
    missing_key = client.get("/internal/fmu/companion-asset", headers=headers)

    assert unauthorized.status_code == 401
    assert missing_key.status_code == 422


def test_companion_asset_returns_the_sibling_glb(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "provider" / "ExampleCell.fmu"
    write_test_fmu(fmu_path)
    scene_path = fmu_path.with_suffix(".glb")
    scene_path.write_bytes(b"glTF demo scene")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=glb",
        headers={**headers, "X-FMU-Access-Key": "provider/ExampleCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"glTF demo scene"
    assert response.headers["content-type"] == "model/gltf-binary"
    assert response.headers["cache-control"] == "private, no-store"


def test_companion_asset_returns_the_sibling_threejs_app(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "SmartWarehouseCell.fmu"
    write_test_fmu(fmu_path)
    app_path = fmu_path.with_suffix(".webapp.zip")
    app_path.write_bytes(b"static app archive")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=threejs-app",
        headers={**headers, "X-FMU-Access-Key": "SmartWarehouseCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"static app archive"
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "private, no-store"


def test_companion_app_serves_authorized_nested_resources(route_client):
    client, headers = route_client
    model = write_test_fmu(config.FMU_ROOT / "provider" / "Twin.fmu")
    with zipfile.ZipFile(model.with_suffix(".webapp.zip"), "w") as archive:
        archive.writestr("index.html", '<script type="module" src="./js/lab.js"></script>')
        archive.writestr("js/lab.js", "export const loadTwin = () => null;")
        archive.writestr("assets/lab.glb", b"glTF fixture")
        archive.writestr("notes.md", "not a supported web asset")
    headers["X-FMU-Access-Key"] = "provider/Twin.fmu"

    index = client.get("/internal/fmu/companion-app/index.html", headers=headers)
    assert index.status_code == 200 and './js/lab.js' in index.text
    script = client.get("/internal/fmu/companion-app/js/lab.js", headers=headers)
    assert script.status_code == 200 and script.text == "export const loadTwin = () => null;"
    assert "javascript" in script.headers["content-type"]
    mesh = client.get("/internal/fmu/companion-app/assets/lab.glb", headers=headers)
    assert mesh.status_code == 200 and mesh.content == b"glTF fixture"
    assert mesh.headers["content-type"] == "model/gltf-binary"
    assert mesh.headers["cache-control"] == "private, no-store"
    assert mesh.headers["x-content-type-options"] == "nosniff"
    for invalid in ("notes.md", "js/LAB.js", "js%2F..%2Findex.html", "assets%5Clab.glb"):
        response = client.get(f"/internal/fmu/companion-app/{invalid}", headers=headers)
        assert response.status_code == 404, invalid
        assert response.json()["detail"] == "COMPANION_APP_ASSET_NOT_FOUND"


@pytest.mark.parametrize(("fixture", "status", "error"), [
    ("missing", 404, "COMPANION_APP_NOT_FOUND"),
    ("broken", 400, "COMPANION_APP_ARCHIVE_INVALID"),
    ("duplicate", 404, "COMPANION_APP_ASSET_NOT_FOUND"),
    ("nonregular", 404, "COMPANION_APP_ASSET_NOT_FOUND"),
    ("many", 413, "COMPANION_APP_HAS_TOO_MANY_FILES"),
    ("expands", 413, "COMPANION_APP_ASSET_TOO_LARGE"),
    ("large", 413, "COMPANION_APP_TOO_LARGE"),
])
def test_companion_app_only_reads_unique_regular_files_within_archive_limits(
    route_client, monkeypatch, fixture, status, error,
):
    client, headers = route_client
    model = write_test_fmu(config.FMU_ROOT / "sample.fmu")
    app = model.with_suffix(".webapp.zip")
    if fixture == "broken":
        app.write_bytes(b"not a ZIP")
    elif fixture == "large":
        app.write_bytes(b"0" * 10)
        monkeypatch.setattr(main, "MAX_COMPANION_ASSET_BYTES", 9)
    elif fixture != "missing":
        with zipfile.ZipFile(app, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            if fixture == "nonregular":
                entry = zipfile.ZipInfo("index.html")
                entry.create_system = 3
                entry.external_attr = 0o120777 << 16
                archive.writestr(entry, "placeholder")
            else:
                archive.writestr("index.html", "x" * (2048 if fixture == "expands" else 4))
            if fixture == "duplicate":
                archive.writestr("INDEX.html", "ambiguous on a case-insensitive filesystem")
            elif fixture == "many":
                archive.writestr("app.js", "export {}")
        if fixture == "many":
            monkeypatch.setattr(main, "MAX_COMPANION_APP_FILES", 1)
        if fixture == "expands":
            monkeypatch.setattr(main, "MAX_COMPANION_ASSET_BYTES", 1024)

    response = client.get("/internal/fmu/companion-app/index.html", headers={**headers, "X-FMU-Access-Key": "sample.fmu"})
    assert response.status_code == status
    assert response.json()["detail"] == error


def _write_fmu_with_ref_assets(path, related_files, *, role="other", additional_members=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    root_attrs = (
        'xmlns:fmi-ls="http://fmi-standard.org/fmi-ls-manifest" '
        'fmi-ls:fmi-ls-name="org.fmi-standard.fmi-ls-ref" '
        'fmi-ls:fmi-ls-version="1.0.0-beta.1"'
    )
    related_xml = "".join(
        f'<Related type="{media_type}" source="{source}" role="{role}" />'
        for media_type, source in related_files
    )
    manifest = f"<fmiReferences {root_attrs}>{related_xml}</fmiReferences>".encode()
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "extra/org.fmi-standard.fmi-ls-ref/fmi-ls-manifest.xml",
            manifest,
        )
        archive.writestr("modelDescription.xml", b"<fmiModelDescription />")
        archive.writestr("visualizations/cell.glb", b"ref-glb")
        archive.writestr("visualizations/cell.webapp.zip", b"ref-app")
        for name, content in (additional_members or {}).items():
            archive.writestr(name, content)


def test_ref_presets_skip_invalid_and_missing_sets_without_losing_valid_neighbors(route_client):
    client, headers = route_client
    path = config.FMU_ROOT / "presets.fmu"
    media = "application/x-ssp-parameter-set"
    valid = b"""
    <ParameterSet version="2.0" name="Operating point">
        <Parameters>
            <Parameter name="speed"><Float64 unit="rad/s" value="12.5"/></Parameter>
            <Parameter name="gains"><Dimension start="2"/><Float64><Value>2</Value><Value>3</Value></Float64></Parameter>
            <Parameter name="enabled"><Boolean value="1"/></Parameter>
            <Parameter name="iterations"><Int32 value="10"/></Parameter>
            <Parameter name="mode"><Enumeration value="Automatic"/></Parameter>
            <Parameter name="note"><String value="Low load"/></Parameter>
        </Parameters>
    </ParameterSet>
    """
    invalid = valid.replace(b'value="12.5"', b'value="NaN"')
    duplicate = valid.replace(b'name="iterations"', b'name="speed"')
    _write_fmu_with_ref_assets(path, [
        (media, "../../resources/invalid.ssv"),
        (media, "../../resources/missing.ssv"),
        (media, "../../resources/duplicate.ssv"),
        (media.upper() + "; charset=utf-8", "../../resources/valid.ssv"),
        (media, "https://example.test/remote.ssv"),
    ], role="parameter", additional_members={
        "resources/invalid.ssv": invalid,
        "resources/duplicate.ssv": duplicate,
        "resources/valid.ssv": valid,
    })
    request_headers = {**headers, "X-FMU-Access-Key": path.name}

    presets = client.get("/internal/fmu/parameter-sets", headers=request_headers)
    assert presets.status_code == 200
    assert presets.json()["fmiLsParameterPresets"] == [{
        "id": "preset-1", "name": "Operating point", "description": "",
        "parameters": {
            "speed": 12.5, "gains": [2.0, 3.0], "enabled": True,
            "iterations": 10, "mode": "Automatic", "note": "Low load",
        },
        "parameterUnits": {"speed": "rad/s"},
    }]
    resources = client.get("/internal/fmu/related-resources", headers=request_headers)
    assert resources.status_code == 200
    assert [(item["source"], item["availableInFmu"]) for item in resources.json()["resources"]] == [
        ("../../resources/invalid.ssv", True),
        ("../../resources/missing.ssv", False),
        ("../../resources/duplicate.ssv", True),
        ("../../resources/valid.ssv", True),
    ]


def test_companion_asset_auto_prefers_ref_webapp_over_ref_glb_and_legacy_files(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "provider" / "ExampleCell.fmu"
    _write_fmu_with_ref_assets(
        fmu_path,
        [
            ("model/gltf-binary", "../../visualizations/cell.glb"),
            ("application/zip", "../../visualizations/cell.webapp.zip"),
        ],
    )
    fmu_path.with_suffix(".glb").write_bytes(b"legacy-glb")
    fmu_path.with_suffix(".webapp.zip").write_bytes(b"legacy-app")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=auto",
        headers={**headers, "X-FMU-Access-Key": "provider/ExampleCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"ref-app"
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["x-digital-twin-asset-type"] == "threejs-app"
    assert response.headers["x-digital-twin-asset-source"] == "fmi-ls-ref"


def test_companion_asset_auto_uses_legacy_app_then_glb_when_ref_is_absent(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "ExampleCell.fmu"
    with zipfile.ZipFile(fmu_path, "w") as archive:
        archive.writestr("modelDescription.xml", b"<fmiModelDescription />")
    fmu_path.with_suffix(".glb").write_bytes(b"legacy-glb")
    fmu_path.with_suffix(".webapp.zip").write_bytes(b"legacy-app")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=auto",
        headers={**headers, "X-FMU-Access-Key": "ExampleCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"legacy-app"
    assert response.headers["x-digital-twin-asset-type"] == "threejs-app"
    assert response.headers["x-digital-twin-asset-source"] == "legacy-sibling"


def test_companion_asset_auto_falls_back_to_legacy_glb(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "ExampleCell.fmu"
    _write_fmu_with_ref_assets(
        fmu_path,
        [("application/zip", "https://example.test/app.webapp.zip")],
    )
    fmu_path.with_suffix(".glb").write_bytes(b"legacy-glb")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=auto",
        headers={**headers, "X-FMU-Access-Key": "ExampleCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"legacy-glb"
    assert response.headers["x-digital-twin-asset-type"] == "glb"
    assert response.headers["x-digital-twin-asset-source"] == "legacy-sibling"


def test_companion_asset_auto_prefers_sibling_webapp_to_ref_glb(route_client):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "ExampleCell.fmu"
    _write_fmu_with_ref_assets(
        fmu_path,
        [("model/gltf-binary", "../../visualizations/cell.glb")],
    )
    app_path = fmu_path.with_suffix(".webapp.zip")
    app_path.write_bytes(b"legacy-app")

    response = client.get(
        "/internal/fmu/companion-asset?assetType=auto",
        headers={**headers, "X-FMU-Access-Key": "ExampleCell.fmu"},
    )

    assert response.status_code == 200
    assert response.content == b"legacy-app"
    assert response.headers["x-digital-twin-asset-type"] == "threejs-app"
    assert response.headers["x-digital-twin-asset-source"] == "legacy-sibling"


def test_companion_asset_returns_not_found_when_fmu_or_asset_is_missing(route_client):
    client, headers = route_client
    request_headers = {**headers, "X-FMU-Access-Key": "ExampleCell.fmu"}

    assert client.get("/internal/fmu/companion-asset?assetType=glb", headers=request_headers).status_code == 404

    write_test_fmu(config.FMU_ROOT / "ExampleCell.fmu")
    assert client.get("/internal/fmu/companion-asset?assetType=glb", headers=request_headers).status_code == 404


def test_companion_asset_rejects_unsafe_keys_and_paths_outside_fmu_root(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    invalid_key = client.get(
        "/internal/fmu/companion-asset?assetType=glb",
        headers={**headers, "X-FMU-Access-Key": "../outside.fmu"},
    )
    outside_fmu = write_test_fmu(tmp_path / "outside.fmu")
    outside_fmu.with_suffix(".glb").write_bytes(b"outside scene")
    monkeypatch.setattr(fmu_storage, "get_fmu_path", lambda _key: outside_fmu)
    outside_path = client.get(
        "/internal/fmu/companion-asset?assetType=glb",
        headers={**headers, "X-FMU-Access-Key": "demo.fmu"},
    )

    assert invalid_key.status_code == 400
    assert outside_path.status_code == 404


def test_companion_asset_enforces_the_response_size_limit(route_client, monkeypatch):
    client, headers = route_client
    fmu_path = config.FMU_ROOT / "ExampleCell.fmu"
    write_test_fmu(fmu_path)
    fmu_path.with_suffix(".glb").write_bytes(b"scene-too-large")
    monkeypatch.setattr(main, "MAX_COMPANION_ASSET_BYTES", 8)

    response = client.get(
        "/internal/fmu/companion-asset?assetType=glb",
        headers={**headers, "X-FMU-Access-Key": "ExampleCell.fmu"},
    )

    assert response.status_code == 413


@pytest.mark.parametrize(("backend", "status"), [("unknown", 400), ("omsimulator", 501)])
def test_simulation_routes_reject_unavailable_backends_before_allocating(route_client, monkeypatch, tmp_path, backend, status):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    create = Mock(side_effect=AssertionError("session should not be allocated"))
    monkeypatch.setattr(session_registry, "create_session", create)

    response = client.post(
        "/internal/fmu/simulations/run",
        headers=headers,
        json={"accessKey": "demo.fmu", "options": {"backend": backend}},
    )

    assert response.status_code == status
    create.assert_not_called()


def test_run_route_returns_process_result_and_releases_capacity(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    fmu_path = install_fake_fmu(monkeypatch, tmp_path)
    capacity = object()
    released = Mock()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    monkeypatch.setattr(session_registry, "release_capacity", released)
    process_run = Mock(return_value={"type": "sim.result", "time": 1.5, "outputs": {"x": 2}})
    monkeypatch.setattr(process_runner, "run", process_run)
    monkeypatch.setattr(config, "execution_mode", lambda: "process")

    response = client.post(
        "/internal/fmu/simulations/run",
        headers=headers,
        json={"accessKey": "demo.fmu", "parameters": {"x": 2}, "options": {"stopTime": 1.5}},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "sim.result" and payload["time"] == 1.5
    assert payload["evidence"]["options"]["stopTime"] == 1.5
    process_run.assert_called_once()
    assert process_run.call_args.args[0].is_file()
    assert process_run.call_args.args[0] != fmu_path
    assert process_run.call_args.kwargs["parameters"] == {"x": 2}
    assert process_run.call_args.kwargs["resource_policy"]["maxSteps"] > 0
    released.assert_called_once_with(capacity)


@pytest.mark.parametrize(("error", "expected_status"), [(process_runner.ProcessExecutionError("failed"), 500), (process_runner.ProcessExecutionError("timed out", code="FMU_EXECUTION_TIMEOUT", retryable=True), 504)])
def test_run_route_maps_worker_errors_and_still_releases_capacity(route_client, monkeypatch, tmp_path, error, expected_status):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    capacity = object()
    released = Mock()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    monkeypatch.setattr(session_registry, "release_capacity", released)
    monkeypatch.setattr(process_runner, "run", Mock(side_effect=error))
    monkeypatch.setattr(config, "execution_mode", lambda: "process")

    response = client.post("/internal/fmu/simulations/run", headers=headers, json={"accessKey": "demo.fmu"})

    assert response.status_code == expected_status
    released.assert_called_once_with(capacity)


def test_run_route_rejects_exhausted_capacity(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    monkeypatch.setattr(session_registry, "reserve_capacity", Mock(side_effect=session_registry.CapacityExceededError("full")))

    response = client.post("/internal/fmu/simulations/run", headers=headers, json={"accessKey": "demo.fmu"})

    assert response.status_code == 429
    assert response.json()["detail"] == "STATION_CAPACITY_EXHAUSTED"


def test_run_route_executes_in_process_mode(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    slot = FakeSlot()
    monkeypatch.setattr(engine, "FmuSession", lambda *_args, **_kwargs: slot)
    capacity = object()
    released = Mock()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    monkeypatch.setattr(session_registry, "release_capacity", released)
    monkeypatch.setattr(config, "execution_mode", lambda: "in-process")

    response = client.post(
        "/internal/fmu/simulations/run",
        headers=headers,
        json={"accessKey": "demo.fmu", "parameters": {"input": 4}, "options": {"startTime": 0.2, "stopTime": 2, "stepSize": 0.1}},
    )

    assert response.status_code == 200
    assert response.json()["type"] == "sim.result"
    assert response.json()["outputs"] == {"result": 12}
    assert response.json()["evidence"]["options"]["earlyReturnAllowed"] is False
    assert slot.calls[:2] == [
        ("load",),
        ("initialize", {
            "start_time": 0.2,
            "stop_time": 2.0,
            "step_size": 0.1,
            "tolerance": None,
            "parameters": {"input": 4},
            "early_return_allowed": False,
        }),
    ]
    assert slot.calls[-1] == ("terminate",)
    released.assert_called_once_with(capacity)


def test_batch_http_cancellation_preserves_completed_cases_and_hides_the_job_from_other_reservations(route_client, monkeypatch):
    client, headers = route_client
    write_test_fmu(config.FMU_ROOT / "demo.fmu")
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    context = {"labId": "lab-a", "reservationKey": "booking-a", "accessKey": "demo.fmu", "claims": {"exp": time.time() + 60}}

    def scoped_headers(gateway_context):
        encoded = base64.urlsafe_b64encode(json.dumps(gateway_context).encode()).decode().rstrip("=")
        return {**headers, "X-Gateway-Context": encoded}

    owner = scoped_headers(context)
    unrelated = scoped_headers({**context, "reservationKey": "booking-b"})
    second_case_started = threading.Event()
    calls = []

    def worker(path, *, parameters, options, cancel_event, **_):
        calls.append((path, parameters, options))
        if parameters["x"] == 1:
            return {"type": "sim.result", "time": options["stopTime"], "outputs": {"y": 10}}
        second_case_started.set()
        if cancel_event.wait(10):
            raise process_runner.ProcessExecutionError("job cancelled", code="FMU_EXECUTION_CANCELLED")
        raise AssertionError("The second scenario was not cancelled")

    monkeypatch.setattr(process_runner, "run", worker)
    with client:
        submitted = client.post("/internal/fmu/simulations/batches", headers=headers, json={
            "accessKey": "demo.fmu", "gatewayContext": context, "batchId": "two-scenarios",
            "options": {"startTime": 0, "stopTime": 1, "stepSize": 0.25},
            "scenarios": [
                {"label": "baseline", "parameters": {"x": 1}},
                {"label": "variant", "parameters": {"x": 2}, "options": {"stopTime": 2}},
            ],
        })
        assert submitted.status_code == 202, submitted.json()
        batch = submitted.json()
        assert batch["status"] == "queued" and batch["totalCases"] == 2
        assert second_case_started.wait(5)
        status_url, result_url = batch["statusUrl"], batch["resultUrl"]
        running = client.get(status_url, headers=owner).json()
        assert (running["status"], running["completedCases"]) == ("running", 1)
        result = client.get(result_url, headers=owner)
        assert result.status_code == 409 and result.json()["detail"] == {"code": "SIMULATION_NOT_FINISHED", "status": "running"}
        cancel_url = f"{status_url}/cancel"
        for response in (client.get(status_url, headers=unrelated), client.get(result_url, headers=unrelated),
                         client.post(cancel_url, headers=unrelated)):
            assert response.status_code == 404 and response.json()["detail"] == "SIMULATION_NOT_FOUND"
        assert client.post(cancel_url, headers=owner).status_code == 200
        deadline = time.monotonic() + 5
        while (terminal := client.get(result_url, headers=owner)).status_code == 409 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert terminal.status_code == 200, terminal.json()
        result = terminal.json()
        assert (result["status"], result["completedCases"]) == ("cancelled", 1)
        assert result["result"]["partial"] is True
        [case] = result["result"]["cases"]
        assert case["label"] == "baseline" and case["outputs"] == {"y": 10}
        assert case["evidence"]["fmuSha256"] == batch["fmuSha256"]
        history = client.get("/internal/fmu/simulations/history?limit=1", headers=owner).json()
        assert [item["id"] for item in history["simulations"]] == [batch["id"]]
        assert client.get("/internal/fmu/simulations/history", headers=unrelated).json()["total"] == 0
        assert client.post(cancel_url, headers=owner).json()["status"] == "cancelled"
    assert [options["stopTime"] for _, _, options in calls] == [1, 2]
    assert calls[0][0] == calls[1][0]


def test_job_http_rejects_invalid_scope_and_unsupported_scheduled_input_before_execution(route_client, monkeypatch):
    client, headers = route_client
    worker = Mock()
    monkeypatch.setattr(process_runner, "run", worker)
    jobs = "/internal/fmu/simulations/jobs"
    response = client.post(jobs, headers=headers, json={"accessKey": "demo.fmu"})
    assert response.status_code == 403 and response.json()["detail"] == "RESERVATION_SCOPE_REQUIRED"
    response = client.post(jobs, headers=headers, json={
        "accessKey": "demo.fmu", "inputSchedule": [{"time": 0.5, "values": {"x": 1}}],
    })
    assert response.status_code == 422 and response.json()["detail"] == "INPUT_SCHEDULE_NOT_SUPPORTED_FOR_ASYNC_JOBS"
    for invalid, status in (("malformed", 403), ("W10", 403), ("x" * 12001, 400)):
        response = client.get("/internal/fmu/simulations/history", headers={**headers, "X-Gateway-Context": invalid})
        assert response.status_code == status
    worker.assert_not_called()


def test_job_http_applies_the_daily_budget_per_reservation_and_model(route_client, monkeypatch):
    client, headers = route_client
    for name in ("first.fmu", "second.fmu"):
        write_test_fmu(config.FMU_ROOT / name)
    with zipfile.ZipFile(config.FMU_ROOT / "second.fmu", "a") as archive:
        archive.writestr("resources/model-note.txt", "Different archive identity")
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    worker = Mock(return_value={"type": "sim.result", "time": 1, "outputs": {"y": 5}})
    monkeypatch.setattr(process_runner, "run", worker)
    context = {
        "labId": "lab-a", "reservationKey": "limited-booking", "accessKey": "first.fmu",
        "claims": {"exp": time.time() + 60, "fmuExecutionPolicy": {"maxDailyScenarios": 1}},
    }

    def submit(model, identifier):
        return client.post("/internal/fmu/simulations/jobs", headers=headers, json={
            "accessKey": model, "simId": identifier, "gatewayContext": {**context, "accessKey": model},
            "options": {"startTime": 0, "stopTime": 1, "stepSize": 0.25},
        })

    with client:
        first = submit("first.fmu", "initial")
        rejected = submit("first.fmu", "over-budget")
        second = submit("second.fmu", "another-model")

        assert first.status_code == second.status_code == 202
        assert first.json()["fmuSha256"] != second.json()["fmuSha256"]
        assert rejected.status_code == 429
        assert rejected.json()["detail"] == {"code": "RESERVATION_DAILY_SCENARIO_LIMIT", "remaining": 0}


def test_stream_route_yields_ndjson_and_releases_capacity(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    capacity = object()
    released = Mock()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    monkeypatch.setattr(session_registry, "release_capacity", released)
    monkeypatch.setattr(process_runner, "stream", lambda *args, **kwargs: iter([{"type": "sim.outputs", "simTime": 0.5}, {"type": "sim.done", "time": 1}]))
    monkeypatch.setattr(config, "execution_mode", lambda: "process")

    response = client.post("/internal/fmu/simulations/stream", headers=headers, json={"accessKey": "demo.fmu"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    payloads = [json.loads(line) for line in response.text.splitlines()]
    assert payloads[0] == {"type": "sim.outputs", "simTime": 0.5}
    assert payloads[1]["type"] == "sim.done"
    assert payloads[1]["evidence"]["fmuSha256"] == payloads[1]["fmuSha256"]
    released.assert_called_once_with(capacity)


def test_stream_checks_signed_checkpoint_before_allocating_and_returns_evidence_for_resumed_run(
    route_client, monkeypatch,
):
    client, headers = route_client
    packaged = Path(__file__).resolve().parents[1] / "examples/reference-fmus/Feedthrough.fmu"
    if not fmu_storage.inspect_fmu_path(packaged, access_key=packaged.name)["stationCompatible"]:
        pytest.skip(f"The bundled Feedthrough model does not support {platform_tuple}")
    path = config.FMU_ROOT / packaged.name
    shutil.copyfile(packaged, path)
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    context = {"labId": "lab-a", "reservationKey": "circuit-a", "accessKey": path.name, "claims": {"exp": time.time() + 60}}
    snapshot = {
        "fmuSha256": digest, "simulation": {"time": 0.5},
        "serializedState": base64.b64encode(b"worker checkpoint fixture").decode(),
    }
    checkpoint = fmu_state.seal_fmu_state_checkpoint(
        snapshot, gateway_context=context, signing_secret=config.internal_token(), state_dir=config.STATE_DIR,
    )
    worker = Mock(return_value=iter([{"type": "sim.step", "time": 0.75, "outputs": {}}, {"type": "sim.done", "time": 1}]))
    monkeypatch.setattr(process_runner, "stream", worker)
    reserve = Mock(wraps=session_registry.reserve_capacity)
    release = Mock(wraps=session_registry.release_capacity)
    monkeypatch.setattr(session_registry, "reserve_capacity", reserve)
    monkeypatch.setattr(session_registry, "release_capacity", release)
    body = {
        "accessKey": path.name, "options": {"startTime": 0.5, "stopTime": 1, "stepSize": 0.25},
        "checkpoint": checkpoint, "captureFmuState": True,
    }
    url = "/internal/fmu/simulations/stream"
    with client:
        no_scope = client.post(url, headers=headers, json=body)
        assert no_scope.status_code == 403 and no_scope.json()["detail"] == "RESERVATION_SCOPE_REQUIRED"
        other_context = {**context, "reservationKey": "circuit-b"}
        other = client.post(url, headers=headers, json={**body, "gatewayContext": other_context})
        assert other.status_code == 400 and other.json()["detail"] == "INVALID_FMU_STATE_CHECKPOINT"
        reserve.assert_not_called()
        worker.assert_not_called()

        accepted = client.post(url, headers=headers, json={**body, "gatewayContext": context})
        assert accepted.status_code == 200, accepted.text
        sample, final = accepted.text.splitlines()
        assert json.loads(sample)["time"] == 0.75
        final = json.loads(final)
        assert final["type"] == "sim.done" and final["fmuSha256"] == digest
        assert final["evidence"]["resultSha256"] == hashlib.sha256(f"{sample}\n".encode()).hexdigest()
        worker.assert_called_once()
        assert worker.call_args.kwargs["checkpoint_snapshot"] == snapshot
        assert worker.call_args.kwargs["capture_fmu_state"] is True
        reserve.assert_called_once()
        release.assert_called_once()


def test_stream_returns_capacity_after_authorization_rejects_the_scenario(route_client, monkeypatch):
    client, headers = route_client
    path = write_test_fmu(config.FMU_ROOT / "unscoped.fmu")
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    worker = Mock()
    monkeypatch.setattr(process_runner, "stream", worker)
    capacity = object()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    release = Mock()
    monkeypatch.setattr(session_registry, "release_capacity", release)
    context = {"accessKey": path.name, "claims": {"exp": time.time() + 60}}

    response = client.post("/internal/fmu/simulations/stream", headers=headers, json={
        "accessKey": path.name, "gatewayContext": context, "options": {"stopTime": 1},
    })

    assert response.status_code == 403 and response.json()["detail"] == "RESERVATION_SCOPE_REQUIRED"
    release.assert_called_once_with(capacity)
    worker.assert_not_called()


def test_stream_route_reports_capacity_as_ndjson(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    monkeypatch.setattr(session_registry, "reserve_capacity", Mock(side_effect=session_registry.CapacityExceededError("full")))

    response = client.post("/internal/fmu/simulations/stream", headers=headers, json={"accessKey": "demo.fmu"})

    assert response.status_code == 429
    assert response.json()["detail"] == "STATION_CAPACITY_EXHAUSTED"


def test_stream_route_in_process_and_exception_paths_are_closed(route_client, monkeypatch, tmp_path):
    client, headers = route_client
    install_fake_fmu(monkeypatch, tmp_path)
    slot = FakeSlot()
    capacity = object()
    released = Mock()
    monkeypatch.setattr(session_registry, "reserve_capacity", lambda: capacity)
    monkeypatch.setattr(engine, "FmuSession", lambda *_args, **_kwargs: slot)
    monkeypatch.setattr(session_registry, "release_capacity", released)
    monkeypatch.setattr(config, "execution_mode", lambda: "in-process")

    response = client.post("/internal/fmu/simulations/stream", headers=headers, json={"accessKey": "demo.fmu", "options": {"stopTime": 2}})

    payloads = [json.loads(line) for line in response.text.splitlines()]
    assert payloads[0] == {"type": "sim.outputs", "simTime": 0.5}
    assert payloads[1]["type"] == "sim.done" and payloads[1]["time"] == 2.0
    released.assert_called_once_with(capacity)

    released.reset_mock()
    monkeypatch.setattr(config, "execution_mode", lambda: "process")
    monkeypatch.setattr(process_runner, "stream", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("secret detail")))
    response = client.post("/internal/fmu/simulations/stream", headers=headers, json={"accessKey": "demo.fmu"})
    assert json.loads(response.text) == {"type": "error", "message": "FMU simulation failed"}
    released.assert_called_once_with(capacity)


def test_quarantine_endpoints_validate_and_delegate(route_client, monkeypatch):
    client, headers = route_client
    inspect = Mock(return_value={
        "accessKey": "demo.fmu", "archiveValid": False,
        "modelDescriptionValid": False, "stationCompatible": False,
        "issues": ["FMU is not a readable ZIP archive"],
    })
    quarantine = Mock()
    unquarantine = Mock(return_value=True)
    monkeypatch.setattr(fmu_storage, "inspect_fmu", inspect)
    monkeypatch.setattr(fmu_storage, "quarantine", quarantine)
    monkeypatch.setattr(fmu_storage, "unquarantine", unquarantine)
    monkeypatch.setattr(fmu_storage, "list_quarantined", lambda: [{"accessKey": "demo.fmu"}])

    response = client.post("/internal/fmu/validate/demo.fmu?auto_quarantine=true", headers=headers)
    assert response.status_code == 200 and response.json()["valid"] is False
    quarantine.assert_called_once_with("demo.fmu", "FMU is not a readable ZIP archive")

    response = client.post("/internal/fmu/quarantine/demo.fmu?reason=operator", headers=headers)
    assert response.status_code == 200 and response.json()["quarantined"] is True
    quarantine.assert_called_with("demo.fmu", "operator")

    response = client.delete("/internal/fmu/quarantine/demo.fmu", headers=headers)
    assert response.status_code == 200 and response.json()["restored"] is True
    response = client.get("/internal/fmu/quarantine", headers=headers)
    assert response.json() == {"quarantined": [{"accessKey": "demo.fmu"}]}
    assert client.post("/internal/fmu/validate/%2E%2E%2Foutside.fmu", headers=headers).status_code == 400


def write_smoke_validation_fmu(experiments, *, resources=None):
    path = write_test_fmu(config.FMU_ROOT / "smoke.fmu")
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("extra/org.fmi-standard.fmi-ls-ref/fmi-ls-manifest.xml", """
            <fmiReferences xmlns:ls="http://fmi-standard.org/fmi-ls-manifest"
                           ls:fmi-ls-name="org.fmi-standard.fmi-ls-ref" ls:fmi-ls-version="1.0">
                <Related role="experiment/smoke-test" type="application/x-ma-hs-experiments"
                         source="../../resources/smoke.exp"/>
            </fmiReferences>
        """)
        archive.writestr("resources/smoke.exp", f'<Experiments name="Acceptance">{experiments}</Experiments>')
        for name, content in (resources or {}).items():
            archive.writestr(f"resources/{name}", content)
    return path


def test_fmu_validation_probes_provider_stimuli_and_reports_exhausted_run_budget(route_client, monkeypatch):
    client, headers = route_client
    cases = "".join(
        f'<TransientExperiment name="Case {index}" startTime="0" stopTime="2" stepSize="0.25">'
        '<Stimuli source="input.csv" type="text/csv"/></TransientExperiment>'
        for index in range(10)
    )
    write_smoke_validation_fmu(cases, resources={"input.csv": "time,x\n0,0\n0.5,3\n"})
    worker = Mock()
    monkeypatch.setattr(process_runner, "run", worker)

    response = client.post("/internal/fmu/validate/smoke.fmu?probe=true", headers=headers)

    assert response.status_code == 200
    report = response.json()
    assert report["valid"] and report["executionChecked"] and report["dependenciesChecked"]
    assert report["probeResult"] == "passed"
    smoke = report["fmiLsExperiments"]
    assert [smoke[key] for key in ("status", "executed", "passed", "failed", "skipped")] == ["partial", 8, 8, 0, 2]
    [resource] = smoke["resourceSets"]
    assert resource["status"] == "partial"
    assert [(case["name"], case["reason"]) for case in resource["experiments"][-2:]] == [
        ("Case 8", "smoke_probe_run_limit_exceeded"),
        ("Case 9", "smoke_probe_run_limit_exceeded"),
    ]
    probe, *simulations = worker.call_args_list
    assert probe.kwargs["probe_only"] is True
    assert len(simulations) == 8
    for run in simulations:
        assert run.args == probe.args
        assert run.kwargs["options"] == {
            **probe.kwargs["options"], "startTime": 0, "stopTime": 2, "stepSize": 0.25,
            "earlyReturnAllowed": False, "outputVariables": [],
        }
        assert run.kwargs["input_schedule"] == [
            {"time": 0, "values": {"x": 0}}, {"time": 0.5, "values": {"x": 3}},
        ]


def test_fmu_validation_runs_eligible_experiment_when_other_provider_cases_are_skipped(route_client, monkeypatch):
    client, headers = route_client
    path = write_smoke_validation_fmu("""
        <Experiment name="Nominal" startTime="0" stopTime="1" stepSize="0.25"/>
        <Experiment name="Needs reference results"><References source="reference.csv"/></Experiment>
        <Experiment name="Needs unit conversion"><Parameters source="voltage.ssv"/></Experiment>
        <Experiment name="Exceeds compute budget" startTime="0" stopTime="1" stepSize="0.000001"/>
    """, resources={"voltage.ssv": """
        <ParameterSet version="2.0" name="Voltage">
            <Parameters><Parameter name="x"><Real unit="V" value="7"/></Parameter></Parameters>
        </ParameterSet>
    """})
    worker = Mock()
    monkeypatch.setattr(process_runner, "run", worker)

    response = client.post("/internal/fmu/validate/smoke.fmu?probe=true&auto_quarantine=true", headers=headers)

    assert response.status_code == 200
    report = response.json()
    assert report["valid"] and path.exists()
    assert fmu_storage.list_quarantined() == []
    smoke = report["fmiLsExperiments"]
    assert [smoke[key] for key in ("status", "executed", "passed", "failed", "skipped")] == ["partial", 1, 1, 0, 3]
    [resource] = smoke["resourceSets"]
    assert [(item["status"], item["reason"]) for item in resource["experiments"]] == [
        ("passed", ""),
        ("skipped", "reference_results_not_supported"),
        ("skipped", "parameter_unit_conversion_not_supported"),
        ("skipped", "executor_limit_or_capability"),
    ]
    _, run = worker.call_args_list
    assert run.kwargs["parameters"] == {}


def test_fmu_validation_rejects_invalid_provider_options_before_launching_experiment(route_client, monkeypatch):
    client, headers = route_client
    path = write_smoke_validation_fmu("""
        <Experiment name="Invalid interval" startTime="2" stopTime="1" stepSize="0.25"/>
        <Experiment name="Invalid tolerance" startTime="0" stopTime="1" tolerance="0"/>
    """)
    worker = Mock()
    monkeypatch.setattr(process_runner, "run", worker)

    response = client.post("/internal/fmu/validate/smoke.fmu?probe=true", headers=headers)

    assert response.status_code == 200
    report = response.json()
    assert report["valid"] is False and path.exists()
    assert report["executionChecked"] and report["probeResult"] == "failed"
    smoke = report["fmiLsExperiments"]
    assert [smoke[key] for key in ("status", "executed", "passed", "failed", "skipped")] == ["failed", 0, 0, 2, 0]
    [resource] = smoke["resourceSets"]
    assert [(item["status"], item["reason"]) for item in resource["experiments"]] == [
        ("failed", "invalid_experiment_options_or_parameters"),
        ("failed", "invalid_experiment_tolerance"),
    ]
    [probe] = worker.call_args_list
    assert probe.kwargs["probe_only"] is True


@pytest.mark.parametrize(("worker_code", "status", "reason", "valid", "quarantined"), [
    ("FMU_WORKER_START_FAILED", "unavailable", "executor_worker_unavailable", True, False),
    ("FMU_EXECUTION_FAILED", "failed", "experiment_execution_failed", False, True),
])
def test_fmu_validation_quarantines_execution_failure_but_preserves_archive_if_worker_unavailable(
    route_client, monkeypatch, worker_code, status, reason, valid, quarantined,
):
    client, headers = route_client
    path = write_smoke_validation_fmu(
        '<TransientExperiment name="Nominal" startTime="0" stopTime="1" stepSize="0.25"/>'
    )
    worker = Mock(side_effect=[None, process_runner.ProcessExecutionError("probe failure", code=worker_code)])
    monkeypatch.setattr(process_runner, "run", worker)

    response = client.post("/internal/fmu/validate/smoke.fmu?probe=true&auto_quarantine=true", headers=headers)

    assert response.status_code == 200
    report = response.json()
    assert (report["valid"], report["quarantined"]) == (valid, quarantined)
    assert report["executionChecked"] and report["dependenciesChecked"]
    smoke = report["fmiLsExperiments"]
    assert smoke["status"] == status and smoke["executed"] == 1
    [resource] = smoke["resourceSets"]
    [case] = resource["experiments"]
    assert (resource["status"], case["status"], case["reason"]) == (status, status, reason)
    assert path.exists() is not quarantined
    assert bool(fmu_storage.list_quarantined()) is quarantined
    assert worker.call_count == 2
    if not quarantined:
        assert report["quarantineSkippedReason"] == "FMU_PROBE_INFRASTRUCTURE_UNAVAILABLE"


@pytest.mark.parametrize(("worker_error", "attempted"), [
    ("FMU_WORKER_ISOLATION_UNAVAILABLE", False),
    ("FMU_EXECUTION_FAILED", True),
])
def test_instantiation_failure_stops_before_provider_experiments_and_reports_health(
    route_client, monkeypatch, worker_error, attempted,
):
    client, headers = route_client
    path = write_smoke_validation_fmu('<Experiment name="Should never run" stopTime="1"/>')
    worker = Mock(side_effect=process_runner.ProcessExecutionError("instantiation failed", code=worker_error))
    monkeypatch.setattr(process_runner, "run", worker)

    response = client.post("/internal/fmu/validate/smoke.fmu?probe=true&auto_quarantine=true", headers=headers)

    assert response.status_code == 200
    result = response.json()
    assert result["archiveValid"] and result["stationCompatible"]
    assert result["valid"] is False and result["probeResult"] == "failed"
    assert result["executionChecked"] is result["dependenciesChecked"] is attempted
    assert result["quarantined"] is attempted
    assert path.exists() is not attempted
    assert "fmiLsExperiments" not in result
    assert any(worker_error in issue for issue in result["issues"])
    worker.assert_called_once()
    assert worker.call_args.kwargs["probe_only"] is True


def test_backend_and_startup_shutdown_routes_cover_lifecycle(route_client, monkeypatch):
    client, headers = route_client
    monkeypatch.setattr(config, "execution_mode", lambda: "in-process")
    monkeypatch.setattr(config, "MAX_CONCURRENT_SESSIONS", 3)
    backend = client.get("/internal/fmu/backends", headers=headers)
    assert backend.status_code == 200 and backend.json()["executionMode"] == "in-process"
    assert backend.json()["backends"]["fmpy"]["available"] is True
    monkeypatch.setattr(config, "log_level", lambda: "not-a-log-level")
    cleanup = Mock()
    terminate = Mock()
    monkeypatch.setattr(session_registry, "cleanup_expired_sessions", cleanup)
    monkeypatch.setattr(session_registry, "terminate_all", terminate)

    with TestClient(main.app):
        pass

    assert cleanup.call_count >= 1
    terminate.assert_called_once_with()
