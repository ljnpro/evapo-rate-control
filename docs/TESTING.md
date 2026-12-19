# Test record for R51.2

We tested the source on a 64-bit Windows 11 workstation with an AMD EPYC processor. The [release suite](../tools/check_release.py) ran **310 checks** with simulated controllers. The tests exercise the desktop bridge, plots, files, connection choices and shutdown. Physical equipment was disconnected. These results do not measure temperature accuracy, drying time or the performance of a real USB adapter.

## Repeat the checks

From a clean Windows checkout, run `build.cmd test`. The script checks the toolchain and runs the test groups in separate processes. The Windows file picker has its own Qt process because a rejected dialog can otherwise leave delayed events for the next test. Failures stop the build. Several tests inject missing replies and locked files. Read each group’s final result and the exit code, since the log includes the intentional faults.

For a faster editing cycle, use the Python interpreter under a completed `build\stage-*\venv\Scripts` directory. From the repository root, set `PYTHONPATH` to `%CD%\app;%CD%\tests`, set `QT_QPA_PLATFORM=offscreen` and run the selected tests:

```bat
python -B -m unittest -v test_reporting test_archive_plot_data test_archive_plot_image test_archive_plot_states
python -B -m unittest -v test_profile_restore test_dashboard test_control_profile
```

Use the virtual environment’s Python for those commands. [serial_loopback.py](../tools/serial_loopback.py) also supports a POSIX host with pySerial. Run `python tools/serial_loopback.py .` to allocate two private pseudo-terminals. A sole matching controller should receive four disable commands. The wrong model and ambiguous matches should receive none.

## Cases worth checking by hand

1. Open **Example Plot** with the dashboard closed. Check the recorded example and the four output rows. Copy the image and save a PNG. Reopening a CSV should leave the source file unchanged.
2. In **Demo**, start a Hold and change a target. Stop and save. Open the run again and compare its graph with the automatic PNG. A compact CSV lacks the original target columns.
3. Try an interrupted Apply in the fake controller fixture. Confirm that the restored setpoints match the last committed revision and that a later check uses the same reference. Changing the recorded readback must invalidate verification.
4. Install as a standard Windows user, open the example, compare both installed guides, then remove the application. Check that previously recorded runs remain available.

## What the wider test set still reports

The repository retains older control experiments, comparison fixtures and integration tests. A separate module-by-module run found **34 test methods with failures or errors** that also failed on the incoming sources. Two parameterized tests each report two cases. The 310 checks above do not cover those unresolved cases.

| Area | Test methods | What to investigate |
| --- | ---: | --- |
| Control response, timing and dose limits | 20 | Recorded expectations for feedback, humidity pulses and adaptation |
| Controller handover | 3 | Older fixtures read a history attribute that the current view does not expose |
| Output deferral, dwell and pair changes | 4 | Eligibility timing and reconfiguration across both pairs |
| Native integration and review | 6 | Context identity, proposal lifetime, reservation and commit tests |
| External command status | 1 | Handling of an unreadable discovery file and the platform’s resolved path |

The [case list](legacy-checks.md) maps each finding to the test module. Keep this comparison separate from the operator checks. Reproduce the affected cases and review new results before changing a control rule or its test expectations. The physical controller still needs a supervised bench check before relying on an updated build for experiments.
