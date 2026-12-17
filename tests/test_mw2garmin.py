"""Automated tests for mw2garmin FIT patching, Garmin uploading, and daemon sync."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fit_tool.fit_file import FitFile
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from watchdog.events import FileModifiedEvent, FileMovedEvent

from fit_patcher import (
    DEFAULT_GARMIN_SERIAL,
    GARMIN_MANUFACTURER_ID,
    ZWIFT_MANUFACTURER_ID,
    patch_fit_file,
)
from garmin_uploader import (
    TOKEN_FILENAME,
    DuplicateActivityError,
    GarminAuthError,
    upload_fit,
)
from sync_daemon import (
    AppPaths,
    DebouncedFitHandler,
    SyncConfig,
    UploadState,
    find_mywhoosh_dir,
    main,
    process_fit_file,
    resolve_delay,
    sha256_file,
)


def _create_sample_mywhoosh_fit(
    dest: Path,
    *,
    include_head_unit: bool = True,
    include_sensor: bool = True,
    include_session_averages: bool = False,
    start_ts_ms: int = 1700000000000,
    powers: list[int] | None = None,
) -> Path:
    """Build a realistic synthetic MyWhoosh FIT file for testing."""
    builder = FitFileBuilder(auto_define=True)

    fid = FileIdMessage()
    fid.type = 4  # activity
    fid.manufacturer = 255  # development / generic
    fid.product = 1
    fid.time_created = start_ts_ms
    builder.add(fid)

    if include_head_unit:
        head = DeviceInfoMessage()
        head.device_index = 0
        head.timestamp = start_ts_ms
        head.manufacturer = 255
        head.product = 1
        builder.add(head)

    if include_sensor:
        trainer = DeviceInfoMessage()
        trainer.device_index = 1
        trainer.timestamp = start_ts_ms
        trainer.manufacturer = 32  # Wahoo
        trainer.product = 42
        builder.add(trainer)

    power_series = powers if powers is not None else [200, 220, 240, 3500]  # 3500 is outlier
    hr_series = [140, 150, 160, 250]  # 250 is outlier
    cad_series = [85, 90, 95, 0]  # 0 is ignored

    for idx, pwr in enumerate(power_series):
        rec = RecordMessage()
        rec.timestamp = start_ts_ms + idx * 1000
        rec.power = pwr
        rec.heart_rate = hr_series[idx % len(hr_series)]
        rec.cadence = cad_series[idx % len(cad_series)]
        rec.temperature = 99  # bogus MyWhoosh temperature (valid sint8 != 0x7F invalid sentinel)
        builder.add(rec)

    lap = LapMessage()
    lap.timestamp = start_ts_ms + len(power_series) * 1000
    lap.start_time = start_ts_ms
    lap.avg_temperature = 99
    lap.max_temperature = 99
    builder.add(lap)

    session = SessionMessage()
    session.timestamp = start_ts_ms + len(power_series) * 1000
    session.start_time = start_ts_ms
    session.avg_temperature = 99
    session.max_temperature = 99
    if include_session_averages:
        session.avg_power = 215
        session.max_power = 255
    builder.add(session)

    builder.build().to_file(str(dest))
    return dest


# ---------------------------------------------------------------------------
# fit_patcher tests
# ---------------------------------------------------------------------------


def test_patch_fit_default_zwift_spoof_and_backfill(tmp_path: Path) -> None:
    src = _create_sample_mywhoosh_fit(tmp_path / "MyNewActivity.fit")
    raw_before = src.read_bytes()
    out = tmp_path / "patched" / "ride_zwift.fit"

    stats = patch_fit_file(src, out, device="zwift")

    # Original file is completely untouched
    assert src.read_bytes() == raw_before
    assert stats.file_id_patched is True
    assert stats.primary_device_info_patched is True
    assert stats.primary_device_info_injected is False
    assert stats.records_scanned == 4
    assert stats.temperatures_stripped == 8  # 4 records + 2 lap + 2 session
    assert set(stats.backfilled_fields) == {
        "avg_power",
        "max_power",
        "avg_heart_rate",
        "max_heart_rate",
        "avg_cadence",
        "max_cadence",
    }

    patched = FitFile.from_file(str(out))
    file_ids = [r.message for r in patched.records if isinstance(r.message, FileIdMessage)]
    dev_infos = [r.message for r in patched.records if isinstance(r.message, DeviceInfoMessage)]
    records = [r.message for r in patched.records if isinstance(r.message, RecordMessage)]
    laps = [r.message for r in patched.records if isinstance(r.message, LapMessage)]
    sessions = [r.message for r in patched.records if isinstance(r.message, SessionMessage)]

    assert len(file_ids) == 1
    assert file_ids[0].manufacturer == ZWIFT_MANUFACTURER_ID
    assert file_ids[0].product == 0
    assert file_ids[0].serial_number is None

    head = next(d for d in dev_infos if d.device_index == 0)
    sensor = next(d for d in dev_infos if d.device_index == 1)
    assert head.manufacturer == ZWIFT_MANUFACTURER_ID
    assert head.product == 0
    # Trainer sensor preserved untouched
    assert sensor.manufacturer == 32
    assert sensor.product == 42

    # All temperatures stripped and timestamps preserved exactly
    assert all(r.temperature is None for r in records)
    assert [r.timestamp for r in records] == [1700000000000 + i * 1000 for i in range(4)]
    assert laps[0].avg_temperature is None
    assert laps[0].max_temperature is None

    sess = sessions[0]
    assert sess.start_time == 1700000000000
    assert sess.avg_temperature is None
    assert sess.max_temperature is None
    assert sess.avg_power == 220
    assert sess.max_power == 240
    assert sess.avg_heart_rate == 150
    assert sess.max_heart_rate == 160
    assert sess.avg_cadence == 90
    assert sess.max_cadence == 95


def test_patch_fit_edge_1040_and_injects_missing_head_unit(tmp_path: Path) -> None:
    src = _create_sample_mywhoosh_fit(
        tmp_path / "no_head_unit.fit",
        include_head_unit=False,
        include_session_averages=True,
    )
    out = tmp_path / "patched_edge.fit"

    stats = patch_fit_file(
        src,
        out,
        device="edge_1040",
        serial_number=DEFAULT_GARMIN_SERIAL,
        strip_temperature=False,
    )

    assert stats.primary_device_info_injected is True
    assert stats.temperatures_stripped == 0
    assert "avg_power" not in stats.backfilled_fields
    assert "max_power" not in stats.backfilled_fields

    patched = FitFile.from_file(str(out))
    fid = next(r.message for r in patched.records if isinstance(r.message, FileIdMessage))
    assert fid.manufacturer == GARMIN_MANUFACTURER_ID
    assert fid.product == 3843
    assert fid.serial_number == DEFAULT_GARMIN_SERIAL

    head = next(
        r.message
        for r in patched.records
        if isinstance(r.message, DeviceInfoMessage) and r.message.device_index == 0
    )
    assert head.manufacturer == GARMIN_MANUFACTURER_ID
    assert head.product == 3843
    assert head.serial_number == DEFAULT_GARMIN_SERIAL

    # Existing valid averages were not overwritten, and temperatures kept
    sess = next(r.message for r in patched.records if isinstance(r.message, SessionMessage))
    assert sess.avg_power == 215
    assert sess.max_power == 255
    assert sess.avg_temperature == 99


def test_patch_fit_invalid_device_raises(tmp_path: Path) -> None:
    src = _create_sample_mywhoosh_fit(tmp_path / "ride.fit")
    with pytest.raises(ValueError, match="Unknown device profile"):
        patch_fit_file(src, tmp_path / "out.fit", device="unknown_watch")


# ---------------------------------------------------------------------------
# garmin_uploader tests
# ---------------------------------------------------------------------------


def test_upload_fit_missing_tokens_raises(tmp_path: Path) -> None:
    fit_file = tmp_path / "ride.fit"
    fit_file.write_bytes(b"dummy")
    with pytest.raises(GarminAuthError, match="No Garmin tokens found"):
        upload_fit(fit_file, tmp_path / "tokens")


def test_upload_fit_import_and_standard_modes(tmp_path: Path) -> None:
    token_dir = tmp_path / "tokens"
    token_dir.mkdir()
    (token_dir / TOKEN_FILENAME).write_text("{}", encoding="utf-8")
    fit_file = tmp_path / "ride.fit"
    fit_file.write_bytes(b"fitdata")

    mock_client = MagicMock()
    mock_client.import_activity.return_value = {"detailedImportResult": {"successes": [{"internalId": 123}]}}
    mock_client.upload_activity.return_value = SimpleNamespace(json=lambda: {"status": "ok"})

    with patch("garmin_uploader.Garmin", return_value=mock_client):
        res_import = upload_fit(fit_file, token_dir, upload_mode="import")
        assert res_import["detailedImportResult"]["successes"][0]["internalId"] == 123
        mock_client.import_activity.assert_called_once_with(str(fit_file))

        res_std = upload_fit(fit_file, token_dir, upload_mode="standard")
        assert res_std == {"status": "ok"}
        mock_client.upload_activity.assert_called_once_with(str(fit_file))


def test_upload_fit_detects_duplicate_from_json_payload(tmp_path: Path) -> None:
    token_dir = tmp_path / "tokens"
    token_dir.mkdir()
    (token_dir / TOKEN_FILENAME).write_text("{}", encoding="utf-8")
    fit_file = tmp_path / "ride.fit"
    fit_file.write_bytes(b"fitdata")

    mock_client = MagicMock()
    mock_client.import_activity.return_value = {
        "detailedImportResult": {
            "failures": [{"messages": [{"code": 202, "content": "Duplicate Activity."}]}]
        }
    }

    with patch("garmin_uploader.Garmin", return_value=mock_client):
        with pytest.raises(DuplicateActivityError):
            upload_fit(fit_file, token_dir, upload_mode="import")


# ---------------------------------------------------------------------------
# sync_daemon tests
# ---------------------------------------------------------------------------


def test_resolve_delay_defaults_and_override() -> None:
    assert resolve_delay("zwift", None) == 3.0
    assert resolve_delay("none", None) == 3.0
    assert resolve_delay("edge_1040", None) == 60.0
    assert resolve_delay("edge_530", None) == 60.0
    assert resolve_delay("edge_1040", 15.0) == 15.0
    with pytest.raises(ValueError):
        resolve_delay("zwift", -1.0)


def test_upload_state_reads_legacy_list_and_persists_atomically(tmp_path: Path) -> None:
    state_file = tmp_path / "uploaded_hashes.json"
    state_file.write_text(json.dumps(["abc123", "def456"]), encoding="utf-8")

    state = UploadState(state_file)
    assert state.seen("abc123")
    assert state.seen("def456")
    assert state.count() == 2

    state.mark_uploaded("new999", filename="MyNewActivity.fit", device="zwift")
    reloaded = UploadState(state_file)
    assert reloaded.seen("new999")
    assert reloaded.count() == 3


def test_process_fit_file_handles_overwritten_filename_and_duplicates(tmp_path: Path) -> None:
    paths = AppPaths(data_dir=tmp_path / "app")
    config = SyncConfig(paths=paths, device="zwift", stable_secs=0.05, ready_timeout=2.0)
    state = UploadState(paths.state_file)
    watch_file = tmp_path / "MyNewActivity.fit"

    # Ride #1
    _create_sample_mywhoosh_fit(watch_file, powers=[200, 210])
    uploads: list[Path] = []

    def fake_uploader(fit_path: Path, **_kwargs) -> dict:
        uploads.append(fit_path)
        return {"ok": True}

    assert process_fit_file(watch_file, state, config, uploader=fake_uploader) == "uploaded"
    assert len(uploads) == 1

    # Same file again -> skipped
    assert process_fit_file(watch_file, state, config, uploader=fake_uploader) == "skipped"
    assert len(uploads) == 1

    # MyWhoosh overwrites the exact same filename with a new ride -> uploaded!
    _create_sample_mywhoosh_fit(watch_file, start_ts_ms=1700009999000, powers=[250, 260])
    assert process_fit_file(watch_file, state, config, uploader=fake_uploader) == "uploaded"
    assert len(uploads) == 2

    # Duplicate 409 response marks hash synced
    ride3 = _create_sample_mywhoosh_fit(tmp_path / "ride3.fit", powers=[180, 190])

    def dup_uploader(**_kwargs) -> dict:
        raise DuplicateActivityError("409")

    assert process_fit_file(ride3, state, config, uploader=dup_uploader) == "duplicate"
    assert state.seen(sha256_file(ride3))


def test_debounced_handler_coalesces_events_and_handles_rename(tmp_path: Path) -> None:
    import threading

    paths = AppPaths(data_dir=tmp_path / "app")
    config = SyncConfig(paths=paths, device="zwift", stable_secs=0.05, ready_timeout=2.0)
    state = UploadState(paths.state_file)
    fit_file = _create_sample_mywhoosh_fit(tmp_path / "MyNewActivity.fit")

    calls: list[Path] = []
    done = threading.Event()

    def fake_uploader(fit_path: Path, **_kwargs) -> dict:
        calls.append(fit_path)
        done.set()
        return {"ok": True}

    handler = DebouncedFitHandler(state, config, debounce_secs=0.15, uploader=fake_uploader)
    try:
        # Rapid burst of modify events + rename event -> should coalesce to 1 upload
        handler.on_modified(FileModifiedEvent(str(fit_file)))
        time.sleep(0.05)
        handler.on_modified(FileModifiedEvent(str(fit_file)))
        handler.on_moved(FileMovedEvent(str(tmp_path / "tmp.part"), str(fit_file)))
        assert done.wait(timeout=3.0), "Debounced upload did not execute in time"
        time.sleep(0.25)  # ensure no duplicate second call fires
    finally:
        handler.cancel_all()

    assert len(calls) == 1


def test_find_mywhoosh_dir_windows_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = (
        tmp_path
        / "Packages"
        / "MyWhooshTechnologyService.MyWhoosh_abc123"
        / "LocalCache"
        / "Local"
        / "MyWhoosh"
        / "Saved"
        / "MyWhoosh"
        / "Data"
    )
    target.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert find_mywhoosh_dir() == target


def test_cli_status_and_once_dry_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    watch_dir = tmp_path / "MyWhooshData"
    watch_dir.mkdir()
    _create_sample_mywhoosh_fit(watch_dir / "MyNewActivity.fit")
    data_dir = tmp_path / "state"

    rc_status = main(["--status", "--watch-dir", str(watch_dir), "--data-dir", str(data_dir)])
    assert rc_status == 0
    out = capsys.readouterr().out
    assert "Device profile : zwift" in out
    assert str(watch_dir) in out

    rc_dry = main(
        [
            "--once",
            "--dry-run",
            "--watch-dir",
            str(watch_dir),
            "--data-dir",
            str(data_dir),
        ]
    )
    assert rc_dry == 0
    patched_files = list((data_dir / "patched").glob("*.fit"))
    assert len(patched_files) == 1


def test_watch_dir_persisted_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    watch_dir = tmp_path / "CustomMyWhooshData"
    watch_dir.mkdir()
    _create_sample_mywhoosh_fit(watch_dir / "MyNewActivity.fit")
    data_dir = tmp_path / "state"

    # First run with --watch-dir saves it to config.json
    assert main(["--status", "--watch-dir", str(watch_dir), "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()

    # Subsequent run without --watch-dir (like double-clicking a .bat) reuses saved folder
    assert main(["--status", "--data-dir", str(data_dir)]) == 0
    out = capsys.readouterr().out
    assert str(watch_dir) in out

    assert main(["--once", "--dry-run", "--data-dir", str(data_dir)]) == 0
    assert len(list((data_dir / "patched").glob("*.fit"))) == 1

