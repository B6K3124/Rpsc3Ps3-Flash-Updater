# PSN Update Manager for RPCS3

A companion app for RPCS3 that connects to Sony's public PS3 title-update service and:

- shows each game's **installed version** next to the **latest patch available on PSN**,
- **downloads** the official update PKGs (SHA-1 verified),
- **installs** them into RPCS3 automatically (`rpcs3.exe --headless --installpkg`),
- keeps a local cache so the list also works offline.

No PSN account, login or RPCN is required — this is the same public update feed a real PS3, rusty-psn and PySN use.

## Quick start

1. Double-click **`PSN Update Manager.cmd`**.
2. The app connects to PSN automatically on launch (or press **Connect / Refresh**).
3. Check the list:
   - **Game / Serial / Installed / Latest (PSN) / Status / Update size / Downloaded**
   - Orange = update available, green = up to date, grey = no updates / not listed on PSN, red = PSN error.
   - Select a row to see per-package details below the list (version, size, minimum firmware, whether downloaded/installed).
4. Select games (or press **Select all with updates**) → **Download selected**. Progress is shown at the bottom; files go to `pkgs\<SERIAL>\`.
5. **Install downloaded** → confirm. RPCS3 must be closed. The app runs RPCS3 headless once per package, in ascending version order, then verifies `APP_VER` in `dev_hdd0\game\<SERIAL>\PARAM.SFO`. The list updates to the new installed version.

A **Stop** button cancels a download between chunks (partial `.part` files are kept and resumed) and stops an install run between packages.

## Good to know

- **Where updates go:** `dev_hdd0\game\<SERIAL>\` inside your RPCS3 folder. Saves (`dev_hdd0\savedata`, home data) are not touched.
- **Incremental updates:** some titles list several packages (here only BLES02014: 01.01 → 01.02 → 01.03). All offered versions must be installed in ascending order; the app does this automatically.
- **Installed version:** read from `APP_VER` in `dev_hdd0\game\<SERIAL>\PARAM.SFO`. No `APP_VER` means the base version `01.00`.
- **Status meanings**
  - *Update available* — PSN offers a newer version than installed.
  - *Up to date* — installed update equals the latest on PSN.
  - *No updates* — serial is known to PSN but has no update entries.
  - *Not listed on PSN* — serial has no entry in the update database (here: BCUS98127, BLES00952).
  - *PSN error* — network/SSL problem for that serial; press Connect / Refresh to retry.
- **SHA-1 note:** Sony's XML stores the SHA-1 of a PS3 PKG with its trailing 32-byte footer excluded. The app verifies size and that hash, then RPCS3 validates the PKG itself during install.
- **Library source:** serials come from `config\games.yml` (including entries whose ISO path is currently missing). Set `include_unlisted_hdd0_games` to `true` in `config.json` if you also want serials found only in `dev_hdd0\game` (currently BLES00229, BLES00887, BLES02072, BLUS30778).
- **Offline cache:** last successful PSN answers are in `cache\psn\<SERIAL>.json`; `status` / GUI show them when offline. A failed connection never overwrites a good cache entry.
- **Logs:** `psn_update_manager.log` next to the script.

## Command line (optional)

```
python psn_update_manager.py                 # GUI (same as gui)
python psn_update_manager.py gui
python psn_update_manager.py check           # connect to PSN, refresh and print table
python psn_update_manager.py status          # offline table from cache + installed SFOs
python psn_update_manager.py download --all
python psn_update_manager.py download BLES01951 BLES01699
python psn_update_manager.py install BLES01951
python psn_update_manager.py install --all --yes
```

`check`, `download` and `install` exit non-zero on failure. `install` asks for confirmation unless `--yes` is given.

## config.json

| Key | Default | Meaning |
| --- | --- | --- |
| `rpcs3_dir` | `C:\Users\B6k\Desktop\Spil\Rpsc3` | RPCS3 folder (contains `rpcs3.exe`, `config\games.yml`, `dev_hdd0`) |
| `downloads_dir` | `pkgs` | PKG storage (relative to app folder, or absolute) |
| `auto_connect_on_start` | `true` | Query PSN as soon as the GUI opens |
| `include_unlisted_hdd0_games` | `false` | Also list serials that only exist in `dev_hdd0\game` |
| `psn_timeout_seconds` | `20` | Timeout per PSN request |
| `max_parallel_checks` | `8` | Parallel PSN queries while connecting |
| `verify_tls` | `false` | Sony's update host needs certificate verification disabled |

## Files

- `psn_update_manager.py` — app (GUI + CLI), Python 3 standard library only.
- `PSN Update Manager.cmd` — console-less launcher.
- `config.json` — settings (created/kept automatically).
- `pkgs\<SERIAL>\*.pkg` — downloaded update packages.
- `cache\psn\<SERIAL>.json` — cached PSN metadata.
- `psn_update_manager.log` — activity log.

## Notes

- Only official PSN title updates are handled. Community patches (RPCS3 *Manage → Game Patches*) and online play (RPCN) are separate.
- Tested with RPCS3 v0.0.44-20798: headless PKG install exits cleanly and `PARAM.SFO` gets `APP_VER` updated. If a future RPCS3 version aborts on exit after a successful install, verification by `PARAM.SFO` still treats that install as successful.
- Updates for games with existing data folders (e.g. BLES00158, BLES02014) overlay correctly; existing files such as icons/background music are kept.
