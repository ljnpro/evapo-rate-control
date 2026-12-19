# Operating Evapo-Rate on Windows x64

Use **Evapo-Rate Demo** for practice. The plain **Evapo-Rate** shortcut can send commands as soon as it finds a controller, before you select Start.

## Choose a Start menu shortcut

| Shortcut | What opens |
| --- | --- |
| Evapo-Rate Demo | The dashboard with synthetic readings and hardware access disabled (`--preview`). No USB adapter is needed. |
| Example Plot | A saved chamber recording in the trend viewer. The dashboard behind it runs in simulation only (`--example`). |
| Evapo-Rate | The hardware dashboard. It searches for a KCM-XJ4M and requests that all four outputs be disabled. |
| [Software Guide](Evapo-Rate%20Software%20Guide.pdf) | A walkthrough of the desktop application. |
| [Product Manual](Evapo-Rate%20Product%20Manual.pdf) | Chamber setup, physical safeguards, maintenance and fault procedures. |

## Practice a run

1. Open **Evapo-Rate Demo**. Check for **Preview · No device** in the header.
2. Select **Software** and **Hold**. Try 25 °C and 45% RH in the simulator. Select **Start** and check that the sample count increases.
3. Change the temperature to 26 °C and humidity to 44% RH. Select **Apply** and wait for acknowledgment. The recording continues under the same run ID.
4. Select **Plot run**. Check the dashed target steps and move the pointer over the curves. This window shows a snapshot. Select **Back to dashboard** and reopen the plot for newer samples.
5. Select **Stop & Save**. Check the stop and save messages, then look for the separate plot notification. Open **Settings → Sessions** to find the recording by ID.

These practice values illustrate the controls. Label any readings or screenshots from Demo as simulated. Keep the suggested `Simulation - ` filename prefix when exporting a demo CSV so the plot viewer can recognize it later.

## Connect the chamber

Follow the Product Manual and the site's physical shutdown procedure. Before opening the hardware dashboard, confirm that you have the intended controller and that no other program is operating it.

1. Check **Device Manager → Ports (COM & LPT)** for the adapter. If a COM port is present and working, skip driver installation. For an unrecognized WCH CH340/CH341 adapter, see the [optional driver instructions](../packaging/Drivers/README.md). Setup places those files under `%LOCALAPPDATA%\Programs\Evapo-Rate\Drivers`.
2. Open **Evapo-Rate**. Check the connected port, current probe readings and all four disable confirmations. If several controllers match, select the intended COM port under **Settings → General → Connection**. The usual settings are 9,600 baud, address 1 and 8-N-1. Use the device's actual settings.
3. Resolve any shutdown, sensor or restoration warning before starting. Reconnection requests another shutdown. It does not resume an interrupted experiment.

### Choose the run settings

- **Software** uses the mean of CH1 and CH2 for temperature and CH3 and CH4 for humidity. **Classic** uses each output's own sensor. The large readouts show pair means in either case.
- **Single Test** turns control off once the targets are reached. **Hold** continues regulating. Use **Stop & Save** to end the recording. Choose feedback and mode before Start.
- Enter at least one target. A blank field disables that pair. During a run, edits remain drafts until **Apply**. Clearing both fields and applying can leave recording active with both pairs disabled.
- Ordinary experiments cool passively. **Settings → Advanced** offers a separate one-time compressor operation when idle and eligible. A zero wait counter alone does not authorize an output.

## Stop and check the result

**If the display says STOP NOT CONFIRMED, follow the physical emergency-stop or power-isolation procedure immediately.** A controller disable flag reports the controller's state. It cannot establish that power has been physically isolated.

| Check | What to do |
| --- | --- |
| Output shutdown | **Stop & Save** requests a normal stop. **Stop All** prioritizes shutdown and latches the stop lock. Check each channel. After resolving the fault, **Override Lock** requires fresh all-off readback. Starting again is a separate action. |
| Controller settings | After confirmed shutdown, a normal experiment attempts to restore original hysteresis (HY) and the last accepted logical setpoints (SP). Check any restoration warning before changing programs. If Stop interrupted Apply, verify final SPs on the controller. If the change was still pending, R51.2 attempts to restore the previously accepted targets. |
| Recording | If samples remain buffered, keep the application open, restore write access or free disk space and retry export. Check the active folder and any lost-sample count. A saved file can still be incomplete. |
| Automatic plot | After a confirmed **Stop & Save**, the application queues `trend.png` only for a stopped run with samples, no active control or recording, no error or storage warning and no buffered or lost samples. It leaves an existing image untouched. If plotting fails, check the recording and use **Plot → Save plot…** with a new filename. |

## Find and share a run

Use **Settings → Sessions → Open Data Folder** to find the active location, especially if a session says **backup**. Keep the complete run folder together. The installed program normally uses `%LOCALAPPDATA%\Evapo Rate\Control\runs` and Demo uses `%LOCALAPPDATA%\Evapo Rate\Demo\runs`. Each has a sibling `logs` folder containing `native.log`.

| Need | Where to look |
| --- | --- |
| Reconstruct a run | Keep `run.json` for mode, targets, revisions and controller profile. Keep `samples.csv` for the individual probes, timestamps, target changes and channel readback. Sessions also offers **JSON** export. |
| Use a spreadsheet | Select **Export CSV** or **CSV** beside the desired session. Each saved sample gets one row with Eastern time, elapsed seconds, temperature and humidity means, then Cooling, Heating, Drying and Humidifying. An invalid reading is blank. **Unknown** means the output state could not be established. |
| Inspect an earlier test | Select **Plot** beside the session or **Open CSV…** for a file. The compact eight-column CSV omits targets. Use the original `samples.csv` to see dashed lines for enabled targets. |
| Share a figure | Select **Copy plot** (Ctrl+C) or **Save plot…** (Ctrl+S) for the 2400 × 1500 image. The pointer guide stays on screen only. |

A gap longer than 15 seconds breaks the trace. Invalid readings can interrupt just one curve. Long plots retain representative points and extremes. Use the original CSV for exact values and timing. The four output strips show sampled readback, so an event between samples can go unobserved.
