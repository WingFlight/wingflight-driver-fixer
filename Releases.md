## 0.0.19

- Add Windows on ARM64 support: bind connected STM32 and GD32/AT32 DFU devices to the built-in Microsoft-signed WinUSB driver instead of installing the bundled driver packages, which ARM64 rejects with a chain-of-trust error (0x800B0109).
- Detect Windows on ARM64 even when the x64/x86 build runs under emulation.
- ARM64-specific status and error messages, with Device Manager (WinUsb Device) as the manual fallback instead of Zadig.
- Add unit tests for architecture detection and the ARM64 binding logic.

## 0.0.18

- Version bump for release alignment; no driver-fixer-relevant changes this cycle.

## 0.0.17

- Version bump for release alignment; no driver-fixer-relevant changes this cycle.

## 0.0.16

- Version bump for release alignment; no driver-fixer-relevant changes this cycle.

## 0.0.1

- First release of WingFlight Driver Fixer: scan for a flight controller, reboot it to bootloader/DFU, and install the matching WinUSB driver (STM32, best-effort GD32/AT32).
