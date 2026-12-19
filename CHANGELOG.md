# Release notes

## R51.2 — December 2026

We added a way to inspect a recorded test before connecting the chamber. Open **Example Plot** from the Start menu. The graph shows the same 3,570 samples as the drying example CSV.

- After a clean **Stop & Save**, a background worker writes `trend.png` alongside the run. It leaves existing images untouched. A failed image export leaves the recording available.
- **Copy plot** copies the full image. **Save plot** saves a separate PNG. The cursor shows missing observations across gaps. Raw recordings can show changes in the requested targets.
- **Monitoring** identifies an idle control pair during Hold. The details panel keeps the controller’s original message.
- If Stop interrupts Apply, restoration and the next session’s verification use the last committed profile. A pending edit stays in the log for diagnosis.
- Setup now includes the two-page software guide and the full product manual. The controller algorithm, USB protocol and output-disable order remain the R51 versions.

## R51 USB update 1 — December 2026

Kept the chosen baud rate and device address for automatic retry after an unsuccessful search. Added the compact CSV, historical plots, a PNG export and an optional CH340/CH341 driver package.
