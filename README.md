# mw2garmin

Lightweight local Python daemon that watches MyWhoosh's local `.FIT` export folder, patches the `.FIT` metadata, and automatically uploads new rides to Garmin Connect using cached OAuth tokens (no stored plaintext password).

## What It Does

1. **Auto-discovers & watches MyWhoosh's `Data` folder** (`watchdog`) — handles file creation, modification, and atomic renames (including MyWhoosh overwriting `MyNewActivity.fit`).
2. **Debounces & SHA-256 hashes raw `.FIT` files** — waits until the file size stabilizes, uploads overwritten rides with new content, and skips already-synced files or Garmin HTTP 409 duplicates.
3. **Patches `.FIT` metadata safely** (`fit-tool`) — leaves the original MyWhoosh `.FIT` untouched and writes a cleaned copy to `~/.mw2garmin/patched/`:
   - **Default (Option 1 — `--device zwift`)**: Spoofs Zwift (`manufacturer=260, product=0`) on `FileIdMessage` and the primary `DeviceInfoMessage` (`device_index == 0`) while keeping trainer/HRM sensors intact. Gives **Garmin Training Load / Status via Physio TrueUp** with **no Garmin → Strava push**.
   - **Option 2 (`--device edge_1040` / `edge_840` / `edge_540` / `edge_530`)**: Spoofs a Garmin Edge head unit and automatically defaults `--delay` to `60` seconds so MyWhoosh pushes to Strava first and Strava deduplicates Garmin's copy (all timestamps are preserved intact).
   - **Cleans MyWhoosh quirks**: Strips bogus temperature readings from records/laps/sessions and backfills missing `avg_power`, `max_power`, `avg_heart_rate`, `max_heart_rate`, `avg_cadence`, and `max_cadence` on `SessionMessage`.
4. **Modern Garmin Connect auth & import-style uploads** (`garminconnect>=0.3.22`) — uses `curl_cffi` TLS impersonation to work with Garmin's 2026 SSO/WAF & MFA flow, caches refreshable tokens in `~/.mw2garmin/tokens/garmin_tokens.json`, and defaults to `--upload-mode import` (`Garmin.import_activity()`) as an extra safeguard against Garmin → Strava re-export.

## Requirements

- **Python 3.12+** (required by `garminconnect>=0.3.22`)
- A Garmin watch or Edge that supports **Unified Training Status / Physio TrueUp** (required by Garmin to compute Training Load from uploaded files)

## Quick Start (Windows)

1. **Install dependencies:**
   Double-click `windows\setup.bat` (or run from PowerShell/cmd):
   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **One-time Garmin Connect login (supports MFA):**
   Double-click `windows\login.bat` (or run):
   ```powershell
   .venv\Scripts\python.exe sync_daemon.py --login
   ```

3. **Check detected paths & status:**
   ```powershell
   .venv\Scripts\python.exe sync_daemon.py --status
   ```

4. **Test on your latest local MyWhoosh ride:**
   - Preview patching without uploading first:
     ```powershell
     .venv\Scripts\python.exe sync_daemon.py --once --dry-run
     ```
   - Upload existing ride(s) with default Zwift spoofing (Option 1):
     ```powershell
     .venv\Scripts\python.exe sync_daemon.py --once
     ```
   *(If MyWhoosh isn't auto-detected, check `%LOCALAPPDATA%\Packages\` for the folder containing `MyNewActivity.fit` and pass `--watch-dir "C:\path\to\Data"`.)*

5. **Run silently on Windows login:**
   Double-click `windows\install_startup.bat`. It creates a shortcut in `shell:startup` launching `windows\start_hidden.vbs` via `pythonw.exe` (zero console window) and starts the daemon immediately.
   - To install with Option 2 (Edge 1040 + 60s delay + standard upload):
     ```powershell
     windows\install_startup.bat --device edge_1040 --delay 60 --upload-mode standard
     ```
   - To remove auto-start later, run `windows\uninstall_startup.bat`.

## CLI Reference

```text
python sync_daemon.py [options]

  --login                 Interactive Garmin login (supports MFA), saves tokens
  --logout                Delete cached Garmin tokens
  --status                Show detected folder, token status, and synced count
  --once                  Process existing .FIT files once and exit
  --dry-run               Patch files locally without uploading
  --force                 Re-process files even if already in uploaded_hashes.json
  --watch-dir PATH        Override MyWhoosh Data folder
  --device PROFILE        zwift (default), edge_1040, edge_840, edge_540, edge_530, none
  --delay SECONDS         Wait after write (default: 3s for zwift/none, 60s for Edge)
  --upload-mode MODE      import (default, no Strava push) or standard
  --serial-number INT     Garmin serial number for Edge profiles (default: 3412345678)
  --keep-temperature      Preserve original FIT temperature fields
  --cn                    Use Garmin Connect China (garmin.cn)
  --data-dir PATH         Override ~/.mw2garmin state/token/log directory
  --verbose               Enable debug logging
```

## Important Notes for Garmin Training Load

- **Sync your Garmin device twice** after a ride uploads:
  1. First sync pulls the uploaded ride onto your watch/Edge so it calculates Exercise Load, Training Status, and Recovery Time.
  2. Second sync pushes those computed metrics back to Garmin Connect.
- Metrics computed live during recording (such as Intensity Minutes without a Garmin HR source, or full Aerobic/Anaerobic Training Effect) may remain blank unless recorded directly on Garmin hardware.
- Logs are written to `%USERPROFILE%\.mw2garmin\mw2garmin.log` (rotated automatically at 2 MB).

## Running Tests

```bash
pip install -r requirements-dev.txt
pytest -v
```

## Inspiration & Credits

`mw2garmin` combines the best ideas from two great open-source community tools into a single lightweight daemon:

- **[`mhsilvav/mwgc-sync`](https://github.com/mhsilvav/mwgc-sync)** — automatic local MyWhoosh `.FIT` folder watching and background uploading.
- **[`jdelrue/mywoosh2garmin`](https://github.com/jdelrue/mywoosh2garmin)** — `.FIT` metadata cleanup (removing bogus temperatures, backfilling missing session stats) and head-unit device spoofing for Garmin Training Load / VO2 Max.

Built on top of [`garminconnect`](https://github.com/cyberjunky/python-garminconnect), [`fit-tool`](https://pypi.org/project/fit-tool/), and [`watchdog`](https://github.com/gorakhargosh/watchdog).

## Disclaimer

This is an independent, unofficial open-source utility and is **not** affiliated with, endorsed by, or supported by MyWhoosh, Garmin, Zwift, or Strava. Because Garmin does not offer a public personal upload API, this tool relies on Garmin Connect's unofficial API via `garminconnect`, which may change at any time. Use at your own risk.

## License

Released under the [MIT License](LICENSE).

