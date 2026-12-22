# Windows-LTSC-Repair v2.5.1

**Tag:** `v2.5.1`

## Changes

- The quick system scan now logs a summary of what it actually checked (services, drives, System-log errors from the last 7 days, crash records) and how long it took.
- A pending restart caused only by queued file renames is now low severity (it is routine after installs); the Arabic finding now lists the reason.
- Fixes from the v2.5.0 review (read-only guard hardening, safer Print Spooler cleanup, CLI exit codes, Windows CI tests).

## Notes

- The scan is fast by design: it reads the registry and Service Control Manager directly and runs a few bounded `wevtutil` queries.
- The executable is not code-signed; SmartScreen may warn on first launch.
- Verify a download with `Get-FileHash .\Windows-LTSC-Repair.exe -Algorithm SHA256`.
