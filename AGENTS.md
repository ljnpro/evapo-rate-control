# Maintaining Evapo-Rate

This repository targets Windows x64. Read [Operations](docs/OPERATIONS.md) and [Engineering](docs/ENGINEERING.md) before changing behavior. Use [Build](docs/BUILD.md) and [Testing](docs/TESTING.md) for the release environment and known test limitations.

## Hardware boundary

- Work in simulation unless the operator explicitly requests hardware work. Use `build.cmd preview` or launch the executable with `--preview`. A plain Windows launch can automatically connect and write all four disable flags. The `--data-dir` option changes storage only.
- Leave real ports, controller diagnostics, live update tools and USB driver installation alone during routine development. Use fake controllers and temporary run folders for tests.
- Keep stop priority, fresh all-off readback, the stop lock, timing constraints and profile recovery intact. Preserve the distinction between command, reported state and physical output. Never use simulation results to claim physical performance.

## Where to edit

| Change | Start here | Regression coverage |
| --- | --- | --- |
| Dashboard actions and settings | `app/qml/Main.qml`, `app/qml/SettingsDrawer.qml`, `app/native.py` | `test_native`, `test_dashboard`, `test_feedback_timing_qml` |
| Connection and device I/O | `app/discovery.py`, `app/protocol.py`, `Dashboard.connect_and_stop` in `app/server.py` | `test_discovery`, `test_discovery_link_settings`, `test_protocol_off_recovery` |
| Target changes and shutdown | `app/server.py`, `app/control_profile.py`, `app/interlock.py` | `test_profile_restore`, `test_pulse_stop_priority`, `test_compressor_policy` |
| Recordings and figures | `app/operator_export.py`, `app/archive_plot_*.py`, `app/run_artifacts.py` | `test_storage`, `test_recovery`, `test_operator_export`, `test_archive_plot_*`, `test_reporting` |
| Windows distribution | `build.cmd`, `packaging/windows_build.py`, `tools/freeze_onefile.py`, `packaging/distribute.py`, `packaging/evapo-rate.nsi` | Build, install, exercise Demo and Example Plot, then verify uninstall in a disposable Windows environment. |

## Edit and verify

1. Inspect existing changes and reproduce the issue in isolation. Edit the active sources under `app/`. Preserve archived candidates under `analysis/`, the recorded example and any operator data. Keep presentation and packaging work separate from control tuning in `app/control.py`.
2. Add a focused regression test under `tests/`. Check whether [tools/check_release.py](tools/check_release.py) includes that module. Run `build.cmd test` for the selected offline suite. Some historical tests still fail. Report the exact suites run and any failures separately. Never remove a failing test to obtain a passing release run.
3. Use `build.cmd preview` to exercise changes. For reporting work, start a simulated Hold, apply a target change, stop and save, then reopen the session. Check the PNG against the viewer and confirm that the compact CSV omits target lines. Exercise incomplete saves and existing filenames.
4. Run `build.cmd` for the tested executable or `build.cmd installer` for the distribution. Review the diff and generated files before release. Keep builds, local paths, logs, credentials and private run folders out of source control.
5. Update affected guides and release notes. Distinguish the application version from the control algorithm revision. State which tests, Windows package checks and physical checks actually ran.
