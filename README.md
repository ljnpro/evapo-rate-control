# Evapo-Rate

We built this chamber for Professor Tang’s lab at Northeastern University. The lab films a drop as it dries. Our software sets the temperature and relative humidity around the drop, records four probe readings and saves a graph of each run.

**New to the chamber?** Start with the [two-page software guide](docs/Evapo-Rate%20Software%20Guide.pdf). The [product manual](docs/Evapo-Rate%20Product%20Manual.pdf) covers the chamber, wiring, sample placement, shutdown and maintenance.

![The Windows dashboard during a simulated run](docs/images/dashboard.png)

## Try it without the box

After installing the Windows app, open **Evapo-Rate → Example Plot** from the Start menu. You’ll see a drying test we recorded at 40 °C. Move the pointer along the graph to see the readings and which parts were running. **Copy plot** lets you paste the figure into a lab note.

For a practice run, close the viewer and dashboard, then open **Evapo-Rate Demo**. Try **30 °C** and **50% RH**. Select **Software**, **Hold** and **Start**. Change either target and click **Apply**. A successful **Stop & Save** writes the recording and generates a plot named `trend.png`.

The **Evapo-Rate** shortcut connects to the physical controller and sends output-disable commands on connection. Use that shortcut only when you’re ready to work at the bench. Read [the operating instructions](docs/OPERATIONS.md) first.

## Run the source on Windows x64

Use a short writable folder on a 64-bit Intel or AMD PC. From Command Prompt:

```bat
git clone https://github.com/ljnpro/evapo-rate-control.git
cd evapo-rate-control
build.cmd preview
```

The first run downloads a [pinned developer kit](https://github.com/ljnpro/evapo-rate-control/releases/tag/toolchain-v1) and checks its SHA-256. The installer for lab users already includes the runtime. See [Build](docs/BUILD.md) for offline use, tests and installer packaging.

| I want to… | Start here |
| --- | --- |
| Work with recordings and graphs | [Operating instructions](docs/OPERATIONS.md) and [example CSV](Example/Chamber%20test%20-%20drying%20steps.csv) |
| Understand how a target reaches the controller | [Engineering notes](docs/ENGINEERING.md) |
| Change the interface or add a feature with a coding agent | [Maintainer instructions](AGENTS.md) |
| Rebuild the app or installer | [Build instructions](docs/BUILD.md) |
| Check what was tested and what still needs bench work | [Test record](docs/TESTING.md) |
| Review the release or dependencies | [Changes](CHANGELOG.md) and [third-party notices](packaging/THIRD-PARTY.md) |

The desktop release is **R51.2**. The controller algorithm remains **R51**. Data recorded in Demo are simulated. The [example plot](docs/images/trend.png) uses recorded chamber data.

Team 18 · Mechanical Engineering Capstone · December 2026
