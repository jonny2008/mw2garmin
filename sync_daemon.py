"""mw2garmin: Auto-patch and upload MyWhoosh .FIT files to Garmin Connect.

Watches MyWhoosh's local Data folder for new or overwritten .FIT files,
waits for the file write to stabilize, checks a SHA-256 hash ledger to avoid
duplicate uploads (while still catching overwritten MyNewActivity.fit files),
patches the FIT metadata (defaulting to Zwift spoofing for Garmin Training Load
without Garmin-to-Strava forwarding), and uploads using cached OAuth tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from fit_patcher import (
    DEFAULT_GARMIN_SERIAL,
    EDGE_DEVICES,
    SPOOF_PROFILES,
    patch_fit_file,
)
from garmin_uploader import (
    UPLOAD_MODES,
    DuplicateActivityError,
    GarminAuthError,
    GarminUploadError,
    clear_saved_tokens,
    has_saved_tokens,
    login_interactive,
    upload_fit,
)

DEFAULT_DATA_DIR = Path.home() / ".mw2garmin"
DEFAULT_DELAY_ZWIFT = 3.0
DEFAULT_DELAY_EDGE = 60.0

log = logging.getLogger("mw2garmin")


@dataclass(frozen=True)
class AppPaths:
    """Resolved filesystem paths for tokens, upload state, patched files, and logs."""

    data_dir: Path

    @property
    def token_dir(self) -> Path:
        return self.data_dir / "tokens"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "uploaded_hashes.json"

    @property
    def patched_dir(self) -> Path:
        return self.data_dir / "patched"

    @property
    def log_file(self) -> Path:
        return self.data_dir / "mw2garmin.log"

    @property
    def config_file(self) -> Path:
        return self.data_dir / "config.json"


@dataclass(frozen=True)
class SyncConfig:
    """Runtime options for patching and uploading FIT files."""

    paths: AppPaths
    device: str = "zwift"
    upload_mode: str = "import"
    serial_number: int = DEFAULT_GARMIN_SERIAL
    strip_temperature: bool = True
    is_cn: bool = False
    dry_run: bool = False
    force: bool = False
    stable_secs: float = 2.0
    ready_timeout: float = 20.0


def configure_logging(log_file: Path, verbose: bool = False) -> None:
    """Configure console + rotating file logging (essential for pythonw.exe)."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    root = logging.getLogger("mw2garmin")
    root.setLevel(level)
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    # When launched via pythonw.exe on Windows, sys.stderr can be None.
    if sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)


def load_saved_watch_dir(config_file: Path) -> Path | None:
    """Load a previously saved watch_dir from config.json if it still exists."""
    if not config_file.is_file():
        return None
    try:
        data = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw = data.get("watch_dir") if isinstance(data, dict) else None
    if isinstance(raw, str) and raw:
        candidate = Path(raw).expanduser()
        if candidate.is_dir():
            return candidate
    return None


def save_watch_dir(config_file: Path, watch_dir: Path) -> None:
    """Persist watch_dir to config.json so .bat scripts reuse it automatically."""
    data: dict[str, str] = {}
    if config_file.is_file():
        try:
            existing = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                data = {str(k): str(v) for k, v in existing.items()}
        except (OSError, json.JSONDecodeError):
            pass
    data["watch_dir"] = str(watch_dir)
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps(data, indent=2), encoding="utf-8")


def find_mywhoosh_dir() -> Path | None:
    """Auto-locate the MyWhoosh FIT export folder on Windows (or macOS/Linux)."""
    candidates: list[Path] = []

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        local_root = Path(local_app_data)
        packages_dir = local_root / "Packages"
        if packages_dir.exists():
            for pkg in sorted(packages_dir.glob("*MyWhoosh*")):
                candidates.extend(
                    [
                        pkg / "LocalCache" / "Local" / "MyWhoosh" / "Saved" / "MyWhoosh" / "Data",
                        pkg / "LocalState" / "MyWhoosh" / "Saved" / "MyWhoosh" / "Data",
                        pkg / "LocalCache" / "Local" / "MyWhoosh" / "Data",
                        pkg / "LocalState" / "Data",
                    ]
                )
        # Non-Store / standalone Windows installs & AppData\LocalLow
        candidates.append(local_root / "MyWhoosh" / "Saved" / "MyWhoosh" / "Data")
        candidates.append(local_root.parent / "LocalLow" / "MyWhoosh" / "Saved" / "MyWhoosh" / "Data")

    # Documents fallback
    candidates.append(Path.home() / "Documents" / "MyWhoosh" / "Data")

    # macOS container fallback
    mac_containers = Path.home() / "Library" / "Containers"
    if mac_containers.exists():
        for container in sorted(mac_containers.glob("*MyWhoosh*")):
            candidates.append(
                container / "Data" / "Library" / "Application Support" / "MyWhoosh" / "Saved" / "MyWhoosh" / "Data"
            )

    for path in candidates:
        if path.is_dir():
            return path

    # Last-resort bounded search inside *MyWhoosh* Store packages for MyNewActivity.fit
    if local_app_data:
        packages_dir = Path(local_app_data) / "Packages"
        if packages_dir.exists():
            for pkg in sorted(packages_dir.glob("*MyWhoosh*")):
                for fit_path in pkg.rglob("MyNewActivity.fit"):
                    if fit_path.is_file():
                        return fit_path.parent

    return None


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def wait_for_file_ready(
    path: Path,
    stable_secs: float = 2.0,
    timeout: float = 20.0,
    poll_interval: float = 0.5,
) -> bool:
    """Wait until a FIT file exists, is non-empty, and stops changing size."""
    effective_poll = min(poll_interval, max(0.02, stable_secs / 2.0))
    deadline = time.monotonic() + timeout
    last_size = -1
    stable_since: float | None = None

    while time.monotonic() < deadline:
        if not path.is_file():
            return False
        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(effective_poll)
            continue

        if size > 0 and size == last_size:
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= stable_secs:
                return True
        else:
            last_size = size
            stable_since = None

        time.sleep(effective_poll)

    return False


class UploadState:
    """Thread-safe, crash-safe SHA-256 ledger of synced FIT files."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.lock = threading.Lock()
        self.records: dict[str, dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not parse %s (%s); starting with empty ledger.", self.state_file, exc)
            return

        if isinstance(raw, list):
            # Backwards-compatible with simple list-of-hashes format.
            for item in raw:
                if isinstance(item, str):
                    self.records[item] = {"synced_at": "legacy"}
        elif isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, dict):
                    self.records[key] = {str(k): str(v) for k, v in value.items()}

    def seen(self, file_hash: str) -> bool:
        with self.lock:
            return file_hash in self.records

    def count(self) -> int:
        with self.lock:
            return len(self.records)

    def mark_uploaded(
        self,
        file_hash: str,
        filename: str = "",
        device: str = "",
        status: str = "uploaded",
    ) -> None:
        with self.lock:
            self.records[file_hash] = {
                "filename": filename,
                "device": device,
                "status": status,
                "synced_at": datetime.now(timezone.utc).isoformat(),
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.records, indent=2, sort_keys=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".state_", suffix=".json", dir=str(self.state_file.parent)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, self.state_file)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise


def process_fit_file(
    path: Path,
    state: UploadState,
    config: SyncConfig,
    uploader: Callable[..., dict] = upload_fit,
) -> str:
    """Validate, patch, and upload a single MyWhoosh FIT file.

    Returns a short status string:
        "ignored", "timeout", "skipped", "dry_run", "uploaded", "duplicate",
        "patch_error", "auth_error", or "upload_error".
    """
    if path.suffix.lower() != ".fit":
        return "ignored"

    if not wait_for_file_ready(
        path, stable_secs=config.stable_secs, timeout=config.ready_timeout
    ):
        log.warning("Timed out waiting for %s to finish writing.", path.name)
        return "timeout"

    raw_hash = sha256_file(path)
    if not config.force and state.seen(raw_hash):
        log.info("Skipping already-synced ride (%s, hash %s).", path.name, raw_hash[:8])
        return "skipped"

    patched_path = config.paths.patched_dir / f"{path.stem}_{raw_hash[:8]}.fit"
    log.info(
        "Patching %s -> %s (device=%s, strip_temp=%s)",
        path.name,
        patched_path.name,
        config.device,
        config.strip_temperature,
    )

    try:
        stats = patch_fit_file(
            input_path=path,
            output_path=patched_path,
            device=config.device,
            serial_number=config.serial_number,
            strip_temperature=config.strip_temperature,
        )
        log.info(
            "Patched %s: records=%d, temps_stripped=%d, backfilled=%s",
            patched_path.name,
            stats.records_scanned,
            stats.temperatures_stripped,
            ",".join(stats.backfilled_fields) or "none",
        )
    except Exception:
        log.exception("Failed to patch %s; aborting upload.", path.name)
        return "patch_error"

    if config.dry_run:
        log.info("Dry run enabled; saved patched file to %s without uploading.", patched_path)
        return "dry_run"

    try:
        uploader(
            fit_path=patched_path,
            token_dir=config.paths.token_dir,
            upload_mode=config.upload_mode,
            is_cn=config.is_cn,
        )
        state.mark_uploaded(raw_hash, filename=path.name, device=config.device, status="uploaded")
        log.info(
            "Uploaded %s to Garmin Connect (device=%s, mode=%s).",
            patched_path.name,
            config.device,
            config.upload_mode,
        )
        return "uploaded"
    except DuplicateActivityError:
        log.info("Garmin reports duplicate activity (409) for %s; marking as synced.", path.name)
        state.mark_uploaded(raw_hash, filename=path.name, device=config.device, status="duplicate")
        return "duplicate"
    except GarminAuthError as exc:
        log.error("Garmin authentication error while uploading %s: %s", patched_path.name, exc)
        return "auth_error"
    except GarminUploadError as exc:
        log.error("Garmin upload failed for %s: %s", patched_path.name, exc)
        return "upload_error"
    except Exception:
        log.exception("Unexpected error uploading %s.", patched_path.name)
        return "upload_error"


class DebouncedFitHandler(FileSystemEventHandler):
    """Watchdog event handler that debounces FIT writes and serializes per-file work."""

    def __init__(
        self,
        state: UploadState,
        config: SyncConfig,
        debounce_secs: float = DEFAULT_DELAY_ZWIFT,
        uploader: Callable[..., dict] = upload_fit,
    ):
        super().__init__()
        self.state = state
        self.config = config
        self.debounce_secs = debounce_secs
        self.uploader = uploader
        self.timers: dict[Path, threading.Timer] = {}
        self.path_locks: dict[Path, threading.Lock] = {}
        self.lock = threading.Lock()

    def _run_serialized(self, path: Path) -> None:
        with self.lock:
            self.timers.pop(path, None)
            file_lock = self.path_locks.setdefault(path, threading.Lock())
        with file_lock:
            process_fit_file(path, self.state, self.config, uploader=self.uploader)

    def _schedule(self, src_path: str | bytes) -> None:
        path = Path(os.fsdecode(src_path))
        if path.suffix.lower() != ".fit":
            return

        with self.lock:
            existing = self.timers.pop(path, None)
            if existing is not None:
                existing.cancel()
            timer = threading.Timer(self.debounce_secs, self._run_serialized, args=(path,))
            timer.daemon = True
            self.timers[path] = timer
            timer.start()
            log.debug("Scheduled processing for %s in %.1fs.", path.name, self.debounce_secs)

    def cancel_all(self) -> None:
        """Cancel any pending debounce timers during shutdown."""
        with self.lock:
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and getattr(event, "dest_path", None):
            self._schedule(event.dest_path)


def resolve_delay(device: str, explicit_delay: float | None) -> float:
    """Resolve debounce delay: 3s for Zwift/none, 60s for Edge devices unless overridden."""
    if explicit_delay is not None:
        if explicit_delay < 0:
            raise ValueError("--delay must be >= 0")
        return explicit_delay
    return DEFAULT_DELAY_EDGE if device in EDGE_DEVICES else DEFAULT_DELAY_ZWIFT


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mw2garmin",
        description=(
            "Watch MyWhoosh's local .FIT folder, clean & spoof device metadata, "
            "and auto-upload rides to Garmin Connect."
        ),
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Authenticate interactively with Garmin Connect (supports MFA) and save OAuth tokens.",
    )
    parser.add_argument(
        "--logout",
        action="store_true",
        help="Delete locally cached Garmin Connect tokens.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show detected MyWhoosh directory, saved token status, and synced ride count.",
    )
    parser.add_argument(
        "--watch-dir",
        type=Path,
        help="Override auto-detected MyWhoosh FIT directory.",
    )
    parser.add_argument(
        "--device",
        choices=list(SPOOF_PROFILES.keys()),
        default="zwift",
        help=(
            "Device profile to spoof (default: zwift -> Garmin Training Load via Physio TrueUp, "
            "no Garmin->Strava push). Use edge_1040/840/540/530 for Option 2 Edge spoofing."
        ),
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help=(
            "Seconds to wait after a FIT write before uploading. Defaults to 3s for zwift/none, "
            "or 60s for Edge devices so MyWhoosh finishes uploading to Strava first."
        ),
    )
    parser.add_argument(
        "--upload-mode",
        choices=list(UPLOAD_MODES),
        default="import",
        help=(
            "Garmin upload endpoint style (default: import -> treated as import, not forwarded "
            "to Strava; standard -> normal device-style upload)."
        ),
    )
    parser.add_argument(
        "--serial-number",
        type=int,
        default=DEFAULT_GARMIN_SERIAL,
        help=f"Garmin device serial number for Edge spoofing (default: {DEFAULT_GARMIN_SERIAL}).",
    )
    parser.add_argument(
        "--keep-temperature",
        action="store_true",
        help="Keep original temperature readings instead of stripping bogus MyWhoosh temperatures.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process existing .FIT files in the watch folder once and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Patch FIT files into ~/.mw2garmin/patched without uploading to Garmin Connect.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-process FIT files even if their SHA-256 hash is already recorded as uploaded.",
    )
    parser.add_argument(
        "--cn",
        action="store_true",
        help="Use Garmin Connect China (garmin.cn).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help=f"Directory for tokens, upload state, patched files, and logs (default: {DEFAULT_DATA_DIR}).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    paths = AppPaths(data_dir=args.data_dir.expanduser())
    configure_logging(paths.log_file, verbose=args.verbose)

    if args.logout:
        removed = clear_saved_tokens(paths.token_dir)
        print("Cleared saved Garmin tokens." if removed else "No saved Garmin tokens found.")
        return 0

    if args.login:
        try:
            display = login_interactive(paths.token_dir, is_cn=args.cn)
            print(f"Successfully logged in as {display}. Tokens saved to {paths.token_dir}")
            return 0
        except GarminAuthError as exc:
            log.error("%s", exc)
            print(f"Login failed: {exc}", file=sys.stderr)
            return 1

    if args.watch_dir:
        watch_dir = args.watch_dir.expanduser()
        if watch_dir.is_dir():
            save_watch_dir(paths.config_file, watch_dir)
    else:
        watch_dir = load_saved_watch_dir(paths.config_file) or find_mywhoosh_dir()
    state = UploadState(paths.state_file)
    delay = resolve_delay(args.device, args.delay)

    if args.status:
        print(f"Data directory : {paths.data_dir}")
        print(f"Garmin tokens  : {'present' if has_saved_tokens(paths.token_dir) else 'MISSING (run --login)'}")
        print(f"Watch folder   : {watch_dir if watch_dir else 'NOT FOUND (pass --watch-dir)'}")
        print(f"Device profile : {args.device} (upload mode: {args.upload_mode}, delay: {delay:.1f}s)")
        print(f"Synced rides   : {state.count()}")
        print(f"Log file       : {paths.log_file}")
        return 0

    if not args.dry_run and not has_saved_tokens(paths.token_dir):
        log.error("No Garmin tokens found in %s. Run `python sync_daemon.py --login` first.", paths.token_dir)
        raise SystemExit(
            f"No Garmin tokens found in {paths.token_dir}. Run `python sync_daemon.py --login` first."
        )

    if not watch_dir or not watch_dir.is_dir():
        msg = (
            "Could not auto-detect MyWhoosh Data folder. "
            "Pass it explicitly with --watch-dir \"C:\\path\\to\\Data\"."
        )
        log.error(msg)
        raise SystemExit(msg)

    config = SyncConfig(
        paths=paths,
        device=args.device,
        upload_mode=args.upload_mode,
        serial_number=args.serial_number,
        strip_temperature=not args.keep_temperature,
        is_cn=args.cn,
        dry_run=args.dry_run,
        force=args.force,
    )

    if args.once:
        fit_files = sorted(
            p for p in watch_dir.iterdir() if p.is_file() and p.suffix.lower() == ".fit"
        )
        if not fit_files:
            log.info("No .FIT files found in %s.", watch_dir)
            return 0
        had_error = False
        for fit in fit_files:
            outcome = process_fit_file(fit, state, config)
            if outcome in ("patch_error", "auth_error", "upload_error"):
                had_error = True
        return 1 if had_error else 0

    log.info(
        "Watching %s (device=%s, upload_mode=%s, delay=%.1fs, dry_run=%s)...",
        watch_dir,
        config.device,
        config.upload_mode,
        delay,
        config.dry_run,
    )
    handler = DebouncedFitHandler(state, config, debounce_secs=delay)
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=False)
    observer.start()

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        log.info("Shutting down watcher...")
    finally:
        handler.cancel_all()
        observer.stop()
        observer.join()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
