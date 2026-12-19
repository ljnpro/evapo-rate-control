# How the desktop controller works

**R51.2** identifies this Windows software release. **R51** identifies the bundled control algorithm. The installer version lives in [evapo-rate.nsi](../packaging/evapo-rate.nsi). The unchanged [control.py](../app/control.py) declares `ALGORITHM_VERSION = "predictive-duty-v3-mist-r51-far-ramp"`. When investigating a run, use its recorded `control_engine`, `control_algorithm` and `algorithm_history`. Record the application version separately.

## From the dashboard to the device

1. [native.py](../app/native.py) starts Qt Quick, creates a `Dashboard` and exposes `Backend` and `ArchivePlots` to [Main.qml](../app/qml/Main.qml). The desktop program calls Python directly. It needs no HTTP server.
2. With `--preview`, `--example` or `--smoke-test`, the bridge disables hardware access and automatic connection. [server.py](../app/server.py) supplies the synthetic `SimulationController`. An ordinary Windows launch queues `connect_and_stop`.
3. [discovery.py](../app/discovery.py) probes USB serial candidates without writing settings. [protocol.py](../app/protocol.py) validates frames and KCM-XJ4M model 104. Automatic selection requires one match. The connection transaction then issues disable commands and checks all four channels.
4. `Dashboard` coordinates run state, sample capture, device writes and storage. [interlock.py](../app/interlock.py) enforces output eligibility, opposing-channel exclusions and minimum off times. The compressor on CH1 is reserved for standalone cooling. CH2 heats, CH3 dries and CH4 humidifies. [mist_host.py](../app/mist_host.py) and [mist_deadline.py](../app/mist_deadline.py) handle humidifier pulse timing.

The bridge gives state reads, ordinary actions and urgent stops separate worker pools. Preserve that separation. Slow file operations, modal dialogs and chart rendering must leave Stop All accessible.

## Trace a target change

**Start** checks recording storage before the first hardware change. [control_profile.py](../app/control_profile.py) plans operating setpoints and hysteresis, preserving the original settings needed for restoration. A requested target can differ from the effective target during a [staged transition](../app/target_transition.py). Either can differ from the individual actuator setpoints.

**Apply** captures a pre-change sample and writes the proposed revision to `run.json` as `target_update_pending`. The controller suspends the affected pairs, updates the profile, reads it back and reconfigures the supervisor. The accepted revision and profile change together under the hardware write gate. If saving then fails, the verified revision can remain pending on disk while storage retries.

**Stop** requests four disable writes and checks a fresh snapshot. The terminal sample captures the state before profile restoration. After all outputs are confirmed disabled, normal restoration targets the original hysteresis and the last committed logical setpoints. In R51.2, an interruption before Apply commits leaves the earlier profile in charge. The journal can retain the rejected or interrupted request for diagnosis. Check `profile_restoration` and its readback separately from stop confirmation. The [interrupted Apply test](../tests/test_profile_restore.py) exercises a stop between paired writes.

## Follow a sample into a figure

| Stage | Contract |
| --- | --- |
| Acquisition | `Dashboard._sample_locked` records elapsed seconds, UTC and Eastern timestamps, raw probe values, validity flags, requested and effective targets, and commanded and reported states. The reduced QML state serves the live display. |
| Export | [operator_export.py](../app/operator_export.py) reads saved rows and produces an eight-column CSV. Invalid pairs stay blank. Missing or contradictory readback yields Unknown. The compact format omits targets and simulation metadata. |
| Archive input | [archive_plot_view.py](../app/archive_plot_view.py) captures the file length under the recorder lock for a session plot. The reader parses that prefix off the UI thread. Selecting another run invalidates older results. |
| Curves | [archive_plot_data.py](../app/archive_plot_data.py) accepts elapsed seconds or timestamps with an explicit offset. It rejects backward time. It keeps block endpoints, extrema and gap markers as recordings grow. Dashed steps use recorded effective targets where enabled. |
| Output strips | [archive_plot_states.py](../app/archive_plot_states.py) retains each timed observation independently of curve reduction. If several readings share a pixel, an observed On wins. Missing time or a gap over 15 seconds breaks continuity. |
| PNG | [archive_plot_image.py](../app/archive_plot_image.py) renders the same 2400 × 1500 image for viewing, copying and saving. The viewer draws the cursor separately. |

After a normal Stop & Save, [run_artifacts.py](../app/run_artifacts.py) checks the returned state. A confirmed, error-free stopped run must have samples, no active control or recording and no storage warning, buffered samples or losses. A separate worker checks storage again, renders from `samples.csv` and publishes `trend.png` without replacing an existing file. A rendering failure leaves the recording available for manual plotting.

## Investigate a report

Start with the run ID, application version, connection mode and exact notice. Compare `run.json` with the surrounding rows in `samples.csv` by elapsed time and target revision. Use the original recording for numerical analysis. Reproduce the issue with synthetic data before changing code. See [Operations](OPERATIONS.md), [Build](BUILD.md) and [Testing](TESTING.md).
