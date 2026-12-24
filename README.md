# WingFlight Driver Fixer

A small Windows tool that gets a flight controller's USB bootloader/DFU
driver installed, so a browser-based configurator (WebUSB) can see it.

The Wingflight Configurator is moving to a web app, and browsers cannot
install Windows drivers themselves. If a flight controller ends up in
bootloader/DFU mode without the right WinUSB driver installed, this tool
fixes that — similar in spirit to ImpulseRC's Driver Fixer.

## What it does

One button — **Fix Driver** — does the whole job:

1. **Find** — scans serial ports for a connected flight controller (or a
   device already sitting in DFU/bootloader mode). If exactly one candidate
   is connected, it's auto-selected; you only need to pick from the list
   yourself if multiple devices are plugged in.
2. **Identify** — classifies the selected device: already in DFU mode, or
   a normal flight controller that needs rebooting first.
3. **Reboot** — if needed, sends the standard MSP reboot-to-bootloader
   command over its serial port (the same command the Wingflight
   Configurator itself uses, shared across the betaflight/inav/wingflight
   MSP lineage), then waits for it to re-enumerate in DFU mode.
4. **Install** — installs the matching WinUSB driver via `pnputil`, the
   same mechanism the Wingflight Configurator's Windows installer already
   uses.

Rebooting is just a means to that end — the goal the app is built around is
always "driver installed," not "device rebooted."

Supported bootloader USB IDs (matching what `wingflight-configurator`
itself watches for):

| Target       | USB ID        | Driver status                              |
|--------------|---------------|---------------------------------------------|
| STM32 DFU    | `0483:DF11`   | Signed driver package, fully supported       |
| GD32/AT32 DFU| `28E9:0189`   | Best-effort — unsigned, see note below       |

### A note on the GD32/AT32 driver

There is no vendor-supplied, Microsoft-signed driver catalog for the
GD32/AT32 DFU bootloader ID, so `drivers/gd32/GD32Bootloader.inf` was
authored from scratch using the standard Microsoft WinUSB co-installer INF
template (same structure as the STM32 package, just retargeted). Windows'
driver-signature-enforcement policy may block or warn on installing it,
depending on the machine. If it fails, use [Zadig](https://zadig.akeo.ie/) as a manual fallback
(on Windows on ARM64 see below instead - Zadig is blocked there too).

### Windows on ARM64

Windows on ARM64 only loads driver packages signed by Microsoft. Installing
the bundled STM32 package with `pnputil /add-driver` fails there with
`0x800B0109` (chain of trust / untrusted root certificate), the unsigned
GD32/AT32 package is rejected too, and neither INF has an `NTarm64` section
(editing ST's INF would break its catalog signature). Zadig's self-signed
drivers are blocked for the same reason.

On ARM64 the app therefore leaves the bundled packages alone and binds each
**connected** STM32 (`0483:DF11`) or GD32/AT32 (`28E9:0189`) DFU device to
Windows' own built-in, Microsoft-signed WinUSB driver (`winusb.inf`):

1. SetupAPI installs the inbox `winusb.inf` onto that device instance (the
   same thing Device Manager does with *Update driver > Browse my computer >
   Let me pick > WinUsb Device*). Windows creates the WinUSB driver key
   itself, so this also works on a fresh PC that has never had a WinUSB
   device attached. If SetupAPI cannot do it, the app falls back to pointing
   the device at an existing inbox `winusb.inf` driver key.
2. The DFU device interface GUID from the matching bundled INF is added to
   the device's `DeviceInterfaceGUIDs`, `ConfigFlags` is cleared, and the
   device is restarted with `pnputil /restart-device`.

Because the binding is per device instance, the board must be plugged in and
in DFU mode when you click **Fix Driver**; a different board (or the same
board on a different USB port, if Windows gives it a new instance) needs
**Fix Driver** run again while it is connected. No Secure Boot, test-signing
or driver-signature changes are needed. Windows x64/x86 behaviour is
unchanged.

ARM64 is detected even when the x64 or x86 build of this app runs under
emulation (`IsWow64Process2`, `PROCESSOR_ARCHITEW6432`,
`PROCESSOR_ARCHITECTURE`, `platform.machine()`).

This tool never flashes firmware — that stays in the Wingflight
Configurator. It only fixes the driver so the device can be seen at all.

## Download

Binaries are published on GitHub Releases:

```
https://github.com/WingFlight/wingflight-driver-fixer/releases
```

Asset name: `wingflight-driver-fixer-<version>-windows-<arch>.zip`

## Developer Notes

Run from source:

```
cd src
pip install -r requirements_driver_fixer.txt
python driver_fixer_gui.py
```

Installing a driver requires an elevated (Administrator) process — the app
shows a warning banner if it isn't running elevated.

Build a standalone EXE:

1. Windows build host (PyInstaller target).
2. Python 3.9+ on PATH.
3. PyInstaller installed: `pip install pyinstaller`
4. From `src`, run: `make.cmd`
5. Output EXE: `wingflight-driver-fixer.exe`
