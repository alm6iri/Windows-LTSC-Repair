# Windows-LTSC-Repair v2.4.0

**Tag:** `v2.4.0`

## Highlights

- **Dry-run (preview) mode** — GUI checkbox and MCP `dry_run` parameter. Shows every command, service change and rename that would run, without changing the system. Needs no elevation.
- **Restore point first** — optional `Checkpoint-Computer` before a repair (GUI checkbox / MCP `create_restore_point`). The result is verified afterwards; failures are reported with the real cause and never block the repair. Windows allows one restore point per 24 hours.
- **Release workflow** — tagged builds publish `Windows-LTSC-Repair.exe` with `SHA256SUMS.txt`.

## Notes

- The executable is not code-signed; SmartScreen may warn on first launch.
- Verify a download with `Get-FileHash .\Windows-LTSC-Repair.exe -Algorithm SHA256`.
