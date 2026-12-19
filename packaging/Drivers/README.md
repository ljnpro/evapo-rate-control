# Windows USB serial driver

The simulator works without a USB adapter. For physical use, plug in the chamber adapter and check **Device Manager → Ports (COM & LPT)**. An existing working COM port is sufficient.

For an unrecognized WCH CH340/CH341 adapter on Windows x64, use **Update driver → Browse my computer** and select the adjacent `CH341` directory. Windows may require an administrator. The included files are the x64 WCH 3.9.2024.9 driver from the development PC's Driver Store. The CH341SER.CAT signature was verified with signer **Microsoft Windows Hardware Compatibility Publisher**. The application launcher has no driver-install step.

The [Microsoft Update Catalog entry](https://www.catalog.update.microsoft.com/ScopedViewInline.aspx?updateid=dbfa2e87-c6a7-438b-9882-1b61b780c6b6) lists supported USB hardware IDs. WCH supplies the [vendor installer](https://www.wch-ic.com/downloads/CH341SER_EXE.html).
