# Windows LTSC Repair

[![CI](https://github.com/alm6iri/Windows-LTSC-Repair/actions/workflows/ci.yml/badge.svg)](https://github.com/alm6iri/Windows-LTSC-Repair/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform: Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%2F11-0078d4)

**English** | [العربية](wiki/Operations.ar.md)

Windows LTSC Repair is a Windows maintenance utility with a CustomTkinter desktop
interface, a platform-independent repair core, and an optional MCP server for
agent-driven operations. The project is designed for explicit, observable
repair workflows rather than opaque automation.

The bilingual (EN/AR) project portal is live at
<https://alm6iri.github.io/Windows-LTSC-Repair/> (source:
[`docs/index.html`](docs/index.html), also usable offline). Select **EN / AR** in
the page to switch language; Arabic content uses right-to-left layout.

> **License update:** this repository is now governed by the Personal and
> Internal Use License in [`LICENSE`](LICENSE) for material the maintainer has
> authority to license under these terms. Internal business use is permitted;
> commercial redistribution, resale, sublicensing, and third-party service
> delivery require separate written permission. Previous MIT grants remain
> valid for copies received under MIT. Third-party and contributor-owned
> material retains its applicable rights and notices. This is source-available,
> not an OSI-approved open-source license. Consult counsel about relicensing.

## Requirements

- Windows 10 or 11 (including LTSC/IoT LTSC); the repair modules run only on Windows.
- Python 3.11 or newer (3.11, 3.12 and 3.13 are tested).
- An elevated (Administrator) session for repair operations.

## Features

- Windows 10/11 maintenance, including LTSC-oriented platform handling.
- Repair modules for network, Windows Update, time synchronization, system
  integrity, disk health, the Print Spooler, and file sharing (SMB).
- **Read-only diagnostics:** a quick scan of key services, disk space, pending
  restarts, recent critical/error events and blue-screen history, with
  prioritized findings and suggested repairs (GUI button, CLI, or MCP).
- **Exportable health report:** a self-contained, printable HTML report in
  English or Arabic (use the browser's *Print → Save as PDF* for a PDF copy).
- **Command line / silent mode:** `cli.py` runs scans, reports and repairs
  from a terminal or a scheduled task (see [Command line](#command-line)).
- Structured logging and Arabic/English application strings.
- MCP server (`mcp_server.py`) uses MCP SDK v1.28+ `FastMCP` and exposes eleven tools (seven repair/system tools and four read-only or guarded helpers) with structured responses, platform/elevation checks, and a reboot gate.
- **Preview mode (dry run):** the GUI checkbox or the MCP `dry_run: true` argument lists every command, service change and folder archive a repair *would* perform without changing anything (read-only inspection still runs; no elevation needed for MCP previews).
- **Optional restore point:** "Create a restore point first" (GUI) or `create_restore_point: true` (MCP) takes a best-effort System Restore point before the repair. It never enables System Restore itself; if it is disabled or throttled (Windows allows one per 24 hours) a warning is logged and the repair continues.
- 98 unit tests in `tests/test_core.py`, plus focused MCP and diagnostics suites, that mock Windows-specific behavior; Windows-only skips are reported separately.

## Repair modules

| Module | What it does |
| --- | --- |
| Network | Resets Winsock, TCP/IP, DNS cache and adapters |
| Windows Update | Resets update services, caches and components |
| Time | Registers and resynchronizes Windows Time, then verifies sync status |
| System integrity | Runs SFC and DISM |
| Disk | Runs SMART checks and CHKDSK |
| Print Spooler | Stops the spooler, clears stuck `.SPL`/`.SHD` job files, restarts it |
| File sharing (SMB) | Restores stock Workstation/Server/NetBIOS service modes and purges name caches (firewall and SMB settings are never changed) |

Executables are resolved from the Windows `System32` directory, so a binary
planted in the working directory or `PATH` is never run with elevation.

## Safety

This software invokes privileged Windows operations. Review the code and terms,
run only on systems you are authorized to administer, and ensure backups and
recovery options are available. Repair operations may interrupt connectivity or
run for an extended period. A successful tool response means its implementation
returned successfully; verify the original system symptom separately.

The MCP server checks platform and elevation for repair operations. It permits
only one repair at a time per server process. `reboot_system` requires
`confirm: true`; obtain explicit user approval before requesting a restart.

## Run from source

```bash
python -m pip install -r requirements.txt
python FixTool.py
```

Run `FixTool.py` on Windows. The GUI may request administrator elevation.

## MCP server

Install the MCP dependency from `requirements.txt` (`mcp>=1.28,<2`). The server uses the Python MCP SDK v1.28+ `FastMCP` implementation at `mcp.server.fastmcp` and registers eleven tools (the five original repairs plus `run_spooler_repair`, `run_smb_repair`, read-only `diagnose_system` and `analyze_crashes`, `detect_platform`, and the gated `reboot_system`):

```json
{
  "mcpServers": {
    "windows-ltsc-repair": {
      "command": "python",
      "args": ["/absolute/path/to/mcp_server.py"]
    }
  }
}
```

The server supports the stdio transport only. Use an elevated host only on an authorized Windows system. The service checks
platform/elevation and returns structured results. It does not replace human
approval for a reboot.

## Command line

`cli.py` exposes the same engine for scripts and scheduled tasks. Scans and
`--dry-run` never change the system; a real repair needs an elevated console
and an explicit `--yes`.

```bash
python cli.py list
python cli.py diagnose [--json] [--no-events]
python cli.py crashes [--json]
python cli.py report [--output report.html]
python cli.py --lang AR report
python cli.py repair network --dry-run
python cli.py repair time spooler --restore-point --yes
```

Exit codes: `0` success, `1` failure, `2` usage error, `3` administrator
required, `4` confirmation (`--yes`) missing, `5` unsupported platform.

## Build

The Windows executable is built on Windows; PyInstaller does not cross-compile.
Run `packaging\build_windows.bat` to install build requirements, run tests, and
produce `dist\Windows-LTSC-Repair.exe`.

### Releases

Pushing a version tag that matches `repair_core.__version__` (for example
`v2.5.1`) runs the **Release** workflow on a Windows runner: it runs the tests,
builds `Windows-LTSC-Repair.exe`, and publishes it with `SHA256SUMS.txt` to
GitHub Releases. Verify a download with
`Get-FileHash .\Windows-LTSC-Repair.exe -Algorithm SHA256`. The executable is
not code-signed, so SmartScreen may warn on first launch.

## Verify

```bash
python -m compileall -q .
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
```

CI runs the unit suite on Windows and Ubuntu with Python 3.11, 3.12, and 3.13,
and checks Ruff lint/format on Ubuntu with Python 3.12.

## Documentation

- [Project portal, EN/AR](docs/index.html)
- [Wiki: Welcome](wiki/Welcome.md)
- [Operations and safety](wiki/Operations.md)
- [Architecture and development](wiki/Development.md)
- [License](LICENSE)
- [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md)
