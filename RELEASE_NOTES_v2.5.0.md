# Windows-LTSC-Repair v2.5.0

**Tag:** `v2.5.0`

## Highlights

- **Read-only diagnostics** — quick system scan (services, disk space, pending restart, recent critical events, blue-screen history) with prioritized findings and suggested repairs. Available in the GUI, CLI and as MCP tools `diagnose_system` / `analyze_crashes`.
- **Exportable health report** — self-contained HTML (English/Arabic, RTL) saved to the Desktop.
- **Print Spooler repair** and **file-sharing (SMB) repair** — GUI, CLI and MCP. Firewall rules and SMB settings are never modified.
- **Command line** — `python cli.py` with `list`, `diagnose`, `crashes`, `report` and `repair` (`--dry-run`, `--restore-point`, `--yes`).
- **Redesigned GUI** — header banner, grouped sections, status bar and a larger log.

## Notes

- The executable is not code-signed; SmartScreen may warn on first launch.
- Verify a download with `Get-FileHash .\Windows-LTSC-Repair.exe -Algorithm SHA256`.
