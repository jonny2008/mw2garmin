"""FIT file patcher for MyWhoosh activities.

Leaves original MyWhoosh .FIT files untouched and writes a cleaned copy that:
- Optionally spoofs a Zwift (manufacturer=260) or Garmin Edge head unit
  (manufacturer=1) on FileIdMessage and the primary DeviceInfoMessage
  (device_index == 0), while preserving trainer/HRM sensor entries.
- Strips bogus MyWhoosh temperature readings from records, laps, and sessions.
- Backfills missing session average/max power, heart rate, and cadence stats
  computed from valid raw RecordMessage entries.
- Preserves all activity timestamps intact so Strava deduplication continues
  to work when Edge spoofing + upload delay (Option 2) is used.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fit_tool.data_message import DataMessage
from fit_tool.fit_file import FitFile
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage

GARMIN_MANUFACTURER_ID = 1
ZWIFT_MANUFACTURER_ID = 260
DEFAULT_GARMIN_SERIAL = 3412345678

# Mapping of CLI device profile -> (manufacturer_id, product_id) or None for no spoofing.
SPOOF_PROFILES: dict[str, tuple[int, int] | None] = {
    "zwift": (ZWIFT_MANUFACTURER_ID, 0),
    "edge_1040": (GARMIN_MANUFACTURER_ID, 3843),
    "edge_840": (GARMIN_MANUFACTURER_ID, 4062),
    "edge_540": (GARMIN_MANUFACTURER_ID, 4061),
    "edge_530": (GARMIN_MANUFACTURER_ID, 3121),
    "none": None,
}

EDGE_DEVICES = frozenset({"edge_1040", "edge_840", "edge_540", "edge_530"})


@dataclass
class PatchStats:
    """Summary of modifications performed on a FIT file."""

    device: str
    records_scanned: int = 0
    temperatures_stripped: int = 0
    file_id_patched: bool = False
    primary_device_info_patched: bool = False
    primary_device_info_injected: bool = False
    backfilled_fields: list[str] = field(default_factory=list)


def _safe_set_field(msg: DataMessage, field_name: str, value: Any) -> None:
    """Set or clear a field on a decoded fit-tool DataMessage safely.

    fit-tool marks omitted fields on decoded messages as non-growable (size=0),
    so direct attribute assignment raises FitEncodingError('Field is not growable').
    Marking the field growable and resetting definition_message allows
    FitFileBuilder(auto_define=True) to emit a valid updated definition.
    """
    fit_field = msg.get_field_by_name(field_name)
    if fit_field is not None:
        if value is None:
            msg.clear_field_by_id(fit_field.field_id)
            msg.definition_message = None
            return
        fit_field.growable = True

    setattr(msg, field_name, value)
    msg.definition_message = None


def _apply_spoof_identity(
    msg: FileIdMessage | DeviceInfoMessage,
    manufacturer_id: int,
    product_id: int,
    serial_number: int,
) -> None:
    """Apply spoofed manufacturer/product (and serial for Garmin) to a message."""
    # Set manufacturer first so fit-tool resolves product sub-fields (e.g. garmin_product).
    _safe_set_field(msg, "manufacturer", manufacturer_id)
    _safe_set_field(msg, "product", product_id)
    if manufacturer_id == GARMIN_MANUFACTURER_ID:
        _safe_set_field(msg, "serial_number", serial_number)


def patch_fit_file(
    input_path: Path,
    output_path: Path,
    device: str = "zwift",
    serial_number: int = DEFAULT_GARMIN_SERIAL,
    strip_temperature: bool = True,
) -> PatchStats:
    """Patch a MyWhoosh FIT file and write the cleaned copy to output_path.

    Args:
        input_path: Path to the original MyWhoosh .fit file (never modified).
        output_path: Destination path for the patched .fit file.
        device: Key in SPOOF_PROFILES (default: "zwift").
        serial_number: Garmin device serial number used for Edge profiles.
        strip_temperature: If True, removes bogus temperature fields.

    Returns:
        PatchStats detailing what was modified.
    """
    if device not in SPOOF_PROFILES:
        valid = ", ".join(SPOOF_PROFILES.keys())
        raise ValueError(f"Unknown device profile '{device}'. Valid profiles: {valid}")

    profile = SPOOF_PROFILES[device]
    fit_file = FitFile.from_file(str(input_path))
    stats = PatchStats(device=device)

    # Pass 1: inspect raw record metrics, timestamps, and existing head-unit info.
    powers: list[int] = []
    heart_rates: list[int] = []
    cadences: list[int] = []
    first_timestamp: int | None = None
    has_primary_device_info = False

    for record in fit_file.records:
        msg = record.message
        if isinstance(msg, RecordMessage):
            stats.records_scanned += 1
            if first_timestamp is None and msg.timestamp is not None:
                first_timestamp = msg.timestamp
            if msg.power is not None and 0 <= msg.power < 3000:
                powers.append(int(msg.power))
            if msg.heart_rate is not None and 30 <= msg.heart_rate <= 230:
                heart_rates.append(int(msg.heart_rate))
            if msg.cadence is not None and 0 < msg.cadence < 200:
                cadences.append(int(msg.cadence))
        elif isinstance(msg, DeviceInfoMessage):
            if msg.device_index in (0, None):
                has_primary_device_info = True
        elif isinstance(msg, FileIdMessage):
            if first_timestamp is None and msg.time_created is not None:
                first_timestamp = msg.time_created

    # Pass 2: rebuild FIT file with patched messages.
    builder = FitFileBuilder(auto_define=True, min_string_size=50)

    for record in fit_file.records:
        msg = record.message
        if not isinstance(msg, DataMessage):
            continue

        if isinstance(msg, FileIdMessage):
            if profile is not None:
                manufacturer_id, product_id = profile
                _apply_spoof_identity(msg, manufacturer_id, product_id, serial_number)
                stats.file_id_patched = True
            builder.add(msg)

            # Some MyWhoosh exports omit a primary DeviceInfoMessage (index 0).
            # Inject one right after FileIdMessage so Garmin recognises the head unit.
            if profile is not None and not has_primary_device_info:
                manufacturer_id, product_id = profile
                head_unit = DeviceInfoMessage()
                head_unit.device_index = 0
                if first_timestamp is not None:
                    head_unit.timestamp = first_timestamp
                elif msg.time_created is not None:
                    head_unit.timestamp = msg.time_created
                head_unit.manufacturer = manufacturer_id
                head_unit.product = product_id
                if manufacturer_id == GARMIN_MANUFACTURER_ID:
                    head_unit.serial_number = serial_number
                builder.add(head_unit)
                has_primary_device_info = True
                stats.primary_device_info_injected = True
            continue

        if isinstance(msg, DeviceInfoMessage):
            # Only spoof the primary head unit (index 0); preserve trainer/HRM sensors.
            if profile is not None and msg.device_index in (0, None):
                manufacturer_id, product_id = profile
                _apply_spoof_identity(msg, manufacturer_id, product_id, serial_number)
                stats.primary_device_info_patched = True

        elif isinstance(msg, RecordMessage):
            if strip_temperature and msg.temperature is not None:
                _safe_set_field(msg, "temperature", None)
                stats.temperatures_stripped += 1

        elif isinstance(msg, LapMessage):
            if strip_temperature:
                if msg.avg_temperature is not None:
                    _safe_set_field(msg, "avg_temperature", None)
                    stats.temperatures_stripped += 1
                if msg.max_temperature is not None:
                    _safe_set_field(msg, "max_temperature", None)
                    stats.temperatures_stripped += 1

        elif isinstance(msg, SessionMessage):
            if strip_temperature:
                if msg.avg_temperature is not None:
                    _safe_set_field(msg, "avg_temperature", None)
                    stats.temperatures_stripped += 1
                if msg.max_temperature is not None:
                    _safe_set_field(msg, "max_temperature", None)
                    stats.temperatures_stripped += 1

            backfills: list[tuple[str, int]] = []
            if not msg.avg_power and powers:
                backfills.append(("avg_power", round(sum(powers) / len(powers))))
            if not msg.max_power and powers:
                backfills.append(("max_power", max(powers)))
            if not msg.avg_heart_rate and heart_rates:
                backfills.append(("avg_heart_rate", round(sum(heart_rates) / len(heart_rates))))
            if not msg.max_heart_rate and heart_rates:
                backfills.append(("max_heart_rate", max(heart_rates)))
            if not msg.avg_cadence and cadences:
                backfills.append(("avg_cadence", round(sum(cadences) / len(cadences))))
            if not msg.max_cadence and cadences:
                backfills.append(("max_cadence", max(cadences)))

            for field_name, computed_value in backfills:
                _safe_set_field(msg, field_name, computed_value)
                stats.backfilled_fields.append(field_name)

        builder.add(msg)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    patched = builder.build()

    # Write atomically so a partial file is never left behind on interruption.
    fd, tmp_name = tempfile.mkstemp(prefix=".mw2garmin_", suffix=".fit", dir=str(output_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        patched.to_file(str(tmp_path))
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return stats
