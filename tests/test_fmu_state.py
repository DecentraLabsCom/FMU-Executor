import base64
from types import SimpleNamespace

import pytest

from app import fmu_state


def test_checkpoint_capture_boundary_is_only_inside_the_last_requested_step():
    assert fmu_state.is_checkpoint_before_final_step(0.01, 0.02, 0.01)
    assert fmu_state.is_checkpoint_before_final_step(0.04, 0.05, 0.01)
    assert fmu_state.is_checkpoint_before_final_step(0.0, 0.01, 0.01)
    assert not fmu_state.is_checkpoint_before_final_step(0.01, 0.05, 0.01)
    assert not fmu_state.is_checkpoint_before_final_step(0.05, 0.05, 0.01)
    assert not fmu_state.is_checkpoint_before_final_step(float("nan"), 0.05, 0.01)


@pytest.fixture
def checkpoint_storage(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=3600.0)
    monkeypatch.setattr(fmu_state, "time", SimpleNamespace(time=lambda: clock.now))
    signing_secret = "test-checkpoint-secret"
    digest = "a" * 64
    first_scope = {"sub": "learner-1", "labId": "lab-7", "reservationKey": "booking-a"}

    def save(serialized, *, scope=first_scope, model=digest):
        clock.now += 1
        snapshot = {"fmuSha256": model, "simulation": {"time": 1.25},
                    "serializedState": base64.b64encode(serialized).decode()}
        return fmu_state.seal_fmu_state_checkpoint(
            snapshot, gateway_context=scope, signing_secret=signing_secret, state_dir=tmp_path,
        )

    def load(token, *, scope=first_scope, model=digest):
        return fmu_state.open_fmu_state_checkpoint(
            token, gateway_context=scope, signing_secret=signing_secret, expected_fmu_sha256=model, state_dir=tmp_path,
        )

    return clock, tmp_path / "fmu-state-checkpoints", first_scope, save, load


def test_checkpoint_eviction_accounts_for_each_reservation_and_total_state_bytes(checkpoint_storage, monkeypatch):
    _clock, directory, first_scope, save, load = checkpoint_storage
    monkeypatch.setattr(fmu_state, "_MAX_CHECKPOINTS_PER_SCOPE", 2)
    monkeypatch.setattr(fmu_state, "_MAX_STORED_FMU_STATE_BYTES", 12)
    second_scope = {**first_scope, "reservationKey": "booking-b"}
    old_first = save(b"old")
    old_second = save(b"other", scope=second_scope)
    first = save(b"one")
    second = save(b"two")

    assert not (directory / f"{old_first['checkpointId']}.bin").exists()
    assert base64.b64decode(load(old_second, scope=second_scope)["serializedState"]) == b"other"
    assert base64.b64decode(load(first)["serializedState"]) == b"one"
    new_other = save(b"new-one", scope=second_scope)
    with pytest.raises(ValueError, match="no longer available"):
        load(old_second, scope=second_scope)
    assert sorted(int(path.stat().st_size) for path in directory.glob("*.bin")) == [3, 7]
    assert base64.b64decode(load(second)["serializedState"]) == b"two"
    assert base64.b64decode(load(new_other, scope=second_scope)["serializedState"]) == b"new-one"


def test_saving_purges_expired_and_incomplete_checkpoint_pairs(checkpoint_storage):
    clock, directory, _scope, save, load = checkpoint_storage
    expired = save(b"expired")
    incomplete = save(b"truncated")
    (directory / f"{incomplete['checkpointId']}.bin").write_bytes(b"t")
    (directory / "orphan.bin").write_bytes(b"half-written")
    (directory / "malformed.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid or incompatible"):
        load(incomplete)
    clock.now = expired["expiresAt"]
    with pytest.raises(ValueError, match="expired"):
        load(expired)

    current = save(b"usable")

    assert {path.name for path in directory.iterdir()} == {
        f"{current['checkpointId']}.bin", f"{current['checkpointId']}.json",
    }
    assert "serializedState" not in current
    assert base64.b64decode(load(current)["serializedState"]) == b"usable"


def test_checkpoint_validates_the_opaque_token_and_the_model_binding(checkpoint_storage):
    _clock, _directory, scope, save, load = checkpoint_storage
    token = save(b"original-state")
    assert load(token, scope={"claims": scope})["simulation"] == {"time": 1.25}
    changed = [
        {**token, "checkpointId": "invalid"},
        {**token, "signature": "0" * 64},
        {**token, "format": "unrecognized-format"},
        {**token, "extra": True},
        {**token, "expiresAt": "invalid"},
    ]
    for invalid in changed:
        with pytest.raises(ValueError, match="invalid or incompatible"):
            load(invalid)
    with pytest.raises(ValueError, match="another reservation"):
        load(token, scope={**scope, "reservationKey": "other"})
    with pytest.raises(ValueError, match="invalid or incompatible"):
        load(token, model="b" * 64)
