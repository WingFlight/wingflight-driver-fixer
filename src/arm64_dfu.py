#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows on ARM64 support for WingFlight Driver Fixer.

Why this exists
---------------
Windows on ARM64 only loads driver packages that carry a Microsoft
signature. ``pnputil /add-driver`` of the bundled STM32 package (signed by
STMicroelectronics via DigiCert) fails there with 0x800B0109 ("A certificate
chain processed, but terminated in a root certificate which is not trusted by
the trust provider"), and the unsigned GD32/AT32 package is rejected as well.
Neither INF has an ``NTarm64`` model section, and adding one to ST's INF would
break its catalog signature. Zadig/libwdi drivers are self-signed, so they are
blocked for the same reason.

What does work is Windows' own inbox WinUSB driver (``winusb.inf``,
Microsoft-signed, present on every Windows install, ARM64 build included).
This module binds each *connected* STM32 / GD32/AT32 DFU device instance to
that inbox driver, the same way Device Manager's "Update driver -> Browse my
computer -> Let me pick from a list -> WinUsb Device" does:

1. Ask SetupAPI to install the inbox ``winusb.inf`` onto the device instance:
   point the device's install params at ``%SystemRoot%\\INF\\winusb.inf`` with
   ``DI_ENUMSINGLEINF`` (plus ``DI_FLAGSEX_ALLOWEXCLUDEDDRVS``, since inbox INFs
   are excluded from manual selection), build the class driver list, pick the
   ``WINUSB.NT`` "WinUsb Device" entry and install it with ``DiInstallDevice``.
   Windows itself stages the inbox driver and creates its class driver key, so
   this also works on a fresh PC that has never had a WinUSB device attached.
2. If SetupAPI could not do it, fall back to pointing the device instance at
   an already-registered inbox ``winusb.inf`` class driver key
   (``Service=WINUSB``, ``Driver={88bae032-...}\\NNNN``).
3. Either way, make sure the DFU device interface GUID that the STM32/GD32
   INFs would have registered is listed in the device's
   ``Device Parameters\\DeviceInterfaceGUIDs``, clear ``ConfigFlags``, restart
   the device with ``pnputil /restart-device`` and verify the result.

The binding is per device instance (the inbox INF does not list the DFU
hardware IDs, so Windows will not apply it automatically to another board, or
to the same board on another USB port), which is why the board has to be
connected in DFU mode when the fix runs.

Everything that touches Windows (registry, SetupAPI, pnputil) goes through
:class:`WindowsBackend`, so the logic can be unit-tested with fakes on any OS.
"""

import os
import platform
import re
import sys
import time

STM32_DFU = (0x0483, 0xDF11)
GD32_DFU = (0x28E9, 0x0189)

# Device interface GUIDs registered by the bundled INFs
# (drivers/stm32/STM32Bootloader.inf and drivers/gd32/GD32Bootloader.inf,
# [Strings] DeviceGUID). Tools such as STM32CubeProgrammer look the bootloader
# up by the STM32 GUID, so keep them identical.
DFU_INTERFACE_GUIDS = {
    STM32_DFU: "{01105872-BF45-43BE-8B67-3C0F2B8CF0D9}",
    GD32_DFU: "{BD23036D-0BC0-4AA5-AC7F-A763F9C7D8C3}",
}

DFU_LABELS = {
    STM32_DFU: "STM32 DFU",
    GD32_DFU: "GD32/AT32 DFU",
}

USB_DEVICE_CLASS_GUID = "{88bae032-5a81-49f0-bc3d-a4ff138216d6}"
WINUSB_SERVICE = "WINUSB"
INBOX_WINUSB_INF = "winusb.inf"
INBOX_WINUSB_SECTION = "WINUSB.NT"

ARM64_MANUAL_FALLBACK = (
    "Manual fallback on Windows on ARM64: open Device Manager, right-click the DFU device and choose "
    "Update driver > Browse my computer for drivers > Let me pick from a list of available drivers on "
    "my computer, pick \"Universal Serial Bus devices\" (if asked) and then \"WinUsb Device\", click Next, "
    "then run Fix Driver again so the DFU interface GUID gets registered. Zadig will not help on ARM64: "
    "its self-signed driver certificates are rejected there, just like the bundled driver packages."
)

ARM64_NO_DFU_DEVICE = (
    "No {label} device is currently connected. On Windows on ARM64 the driver is bound to each "
    "connected device individually, so put the board into DFU/bootloader mode (hold the BOOT button "
    "while plugging it in) and click Fix Driver again."
)


# ---------------------------------------------------------------------------
# Architecture detection
# ---------------------------------------------------------------------------

_ARM64_NAMES = {"ARM64", "AARCH64"}


def _is_arm64_name(value):
    return bool(value) and str(value).strip().upper() in _ARM64_NAMES


def native_machine_from_os():
    """Return the OS's native machine architecture on Windows via
    IsWow64Process2 (e.g. "ARM64", "AMD64"), or None if unavailable.

    IsWow64Process2 reports the native machine whether the calling process is
    native, x64 (emulated) or x86 (emulated). That matters because the
    released Driver Fixer builds are x64/x86 binaries that run under
    emulation on ARM64 Windows.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = getattr(kernel32, "IsWow64Process2", None)
        if fn is None:  # Windows before 10 version 1511
            return None
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.USHORT)]
        fn.restype = wintypes.BOOL
        process_machine = wintypes.USHORT()
        native_machine = wintypes.USHORT()
        if not fn(kernel32.GetCurrentProcess(), ctypes.byref(process_machine), ctypes.byref(native_machine)):
            return None
        return {
            0xAA64: "ARM64",
            0x8664: "AMD64",
            0x014C: "x86",
            0x01C4: "ARM",
        }.get(native_machine.value, f"0x{native_machine.value:04X}")
    except Exception:
        return None


def is_windows_arm64(sys_platform=None, environ=None, machine=None, native_machine=None):
    """True when running on Windows on ARM64, including from an x64 or x86
    process running under emulation.

    Any one of these is sufficient:
      * IsWow64Process2's native machine == ARM64
      * PROCESSOR_ARCHITEW6432 == ARM64 (set for emulated processes)
      * PROCESSOR_ARCHITECTURE == ARM64 (native ARM64 process)
      * platform.machine() == ARM64
    """
    sys_platform = sys.platform if sys_platform is None else sys_platform
    if sys_platform != "win32":
        return False
    environ = os.environ if environ is None else environ
    if native_machine is None:
        native_machine = native_machine_from_os()
    if machine is None:
        try:
            machine = platform.machine()
        except Exception:
            machine = ""
    candidates = (
        native_machine,
        environ.get("PROCESSOR_ARCHITEW6432"),
        environ.get("PROCESSOR_ARCHITECTURE"),
        machine,
    )
    return any(_is_arm64_name(c) for c in candidates)


# ---------------------------------------------------------------------------
# Windows access (registry, SetupAPI, pnputil)
# ---------------------------------------------------------------------------

def _enum_key_path(instance_id):
    return "SYSTEM\\CurrentControlSet\\Enum\\" + instance_id


def _query(winreg, key, name):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


class WindowsBackend:
    """Thin wrapper around the Windows APIs used for the ARM64 binding.
    Replaced by fakes in unit tests."""

    def __init__(self, run_hidden):
        self._run_hidden = run_hidden

    @staticmethod
    def _winreg():
        import winreg
        return winreg

    def read_device_values(self, instance_id):
        """Device instance Enum key values as a dict ({} if missing)."""
        winreg = self._winreg()
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _enum_key_path(instance_id)) as key:
                values = {}
                i = 0
                while True:
                    try:
                        name, value, _type = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    values[name] = value
                    i += 1
                return values
        except FileNotFoundError:
            return {}

    def write_device_value(self, instance_id, name, value, kind):
        """kind: 'sz', 'dword' or 'multi_sz'."""
        winreg = self._winreg()
        type_map = {"sz": winreg.REG_SZ, "dword": winreg.REG_DWORD, "multi_sz": winreg.REG_MULTI_SZ}
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, _enum_key_path(instance_id), 0,
                                winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, type_map[kind], value)

    def read_interface_guids(self, instance_id):
        winreg = self._winreg()
        path = _enum_key_path(instance_id) + "\\Device Parameters"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                value, _type = winreg.QueryValueEx(key, "DeviceInterfaceGUIDs")
        except FileNotFoundError:
            return []
        if isinstance(value, str):
            value = [value]
        return [v for v in (value or []) if v]

    def write_interface_guids(self, instance_id, guids):
        winreg = self._winreg()
        path = _enum_key_path(instance_id) + "\\Device Parameters"
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DeviceInterfaceGUIDs", 0, winreg.REG_MULTI_SZ, list(guids))

    def _class_key_info(self, driver_key):
        winreg = self._winreg()
        path = "SYSTEM\\CurrentControlSet\\Control\\Class\\" + driver_key
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                return {
                    "InfPath": _query(winreg, key, "InfPath"),
                    "InfSection": _query(winreg, key, "InfSection"),
                    "InfSectionExt": _query(winreg, key, "InfSectionExt"),
                    "ProviderName": _query(winreg, key, "ProviderName"),
                }
        except OSError:
            return None

    @staticmethod
    def _is_inbox_winusb(info, require_section=True):
        if not info or str(info.get("InfPath") or "").lower() != INBOX_WINUSB_INF:
            return False
        # Windows may split the decorated section: InfSection=WINUSB, InfSectionExt=.NTArm64.
        section = (str(info.get("InfSection") or "") + str(info.get("InfSectionExt") or "")).upper()
        if require_section and not (section.startswith(INBOX_WINUSB_SECTION) or section == "WINUSB"):
            return False
        return str(info.get("ProviderName") or "").lower() in ("", "microsoft")

    def find_inbox_winusb_driver_key(self):
        """Return e.g. '{88bae032-...}\\0003' for a class driver key created
        from the inbox winusb.inf (WINUSB.NT), or None if Windows has never
        installed its inbox WinUSB driver on this PC."""
        winreg = self._winreg()
        base = "SYSTEM\\CurrentControlSet\\Control\\Class\\" + USB_DEVICE_CLASS_GUID
        found = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as key:
                i = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    i += 1
                    if not re.fullmatch(r"\d{4}", sub):
                        continue
                    if self._is_inbox_winusb(self._class_key_info(USB_DEVICE_CLASS_GUID + "\\" + sub)):
                        found.append(sub)
        except OSError:
            return None
        if not found:
            return None
        return USB_DEVICE_CLASS_GUID + "\\" + min(found)

    def class_driver_key_is_inbox_winusb(self, driver_key):
        """True if the device's 'Driver' value names a class driver key
        created from the inbox winusb.inf."""
        if not driver_key:
            return False
        return self._is_inbox_winusb(self._class_key_info(driver_key), require_section=False)

    def inbox_winusb_inf_path(self):
        root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
        return os.path.join(root, "INF", INBOX_WINUSB_INF)

    def setupapi_install_inbox_winusb(self, instance_id):
        """Install the inbox winusb.inf onto one device instance via
        SetupAPI/newdev. Returns (ok, detail)."""
        return _setupapi_install_inbox_winusb(instance_id, self.inbox_winusb_inf_path())

    def restart_device(self, instance_id):
        try:
            result = self._run_hidden(["pnputil.exe", "/restart-device", instance_id], timeout=60)
        except Exception as e:
            return False, f"Failed to run pnputil /restart-device: {e}"
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        # pnputil returns 3010 (ERROR_SUCCESS_REBOOT_REQUIRED) on success
        # when a reboot would be needed; the device restart itself worked.
        return result.returncode in (0, 3010), output

    def device_status(self, instance_id):
        """Return (present, status) from Get-PnpDevice, or (None, None)."""
        import json
        safe_id = instance_id.replace("'", "''")
        ps = (
            "$ErrorActionPreference='SilentlyContinue'; "
            f"Get-PnpDevice -InstanceId '{safe_id}' | Select-Object Present, Status | ConvertTo-Json -Compress"
        )
        try:
            result = self._run_hidden(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=20)
            data = json.loads((result.stdout or "").strip() or "null")
        except Exception:
            return None, None
        if not isinstance(data, dict):
            return None, None
        return bool(data.get("Present")), str(data.get("Status") or "")


# ---------------------------------------------------------------------------
# SetupAPI
# ---------------------------------------------------------------------------

def _setupapi_install_inbox_winusb(instance_id, inf_path):
    import ctypes
    from ctypes import wintypes

    DI_ENUMSINGLEINF = 0x00010000
    DI_FLAGSEX_ALLOWEXCLUDEDDRVS = 0x00000800
    SPDIT_CLASSDRIVER = 0x00000001
    SPDIT_COMPATDRIVER = 0x00000002
    SPDRP_CLASS = 0x00000007
    SPDRP_CLASSGUID = 0x00000008
    DIF_INSTALLDEVICE = 0x00000002
    LINE_LEN = 256
    MAX_PATH = 260

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", GUID),
                    ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_size_t)]

    class SP_DRVINFO_DATA_W(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("DriverType", wintypes.DWORD),
                    ("Reserved", ctypes.c_size_t),
                    ("Description", wintypes.WCHAR * LINE_LEN),
                    ("MfgName", wintypes.WCHAR * LINE_LEN),
                    ("ProviderName", wintypes.WCHAR * LINE_LEN),
                    ("DriverDate", FILETIME), ("DriverVersion", ctypes.c_ulonglong)]

    class SP_DEVINSTALL_PARAMS_W(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("Flags", wintypes.DWORD), ("FlagsEx", wintypes.DWORD),
                    ("hwndParent", wintypes.HWND),
                    ("InstallMsgHandler", ctypes.c_void_p), ("InstallMsgHandlerContext", ctypes.c_void_p),
                    ("FileQueue", ctypes.c_void_p), ("ClassInstallReserved", ctypes.c_size_t),
                    ("Reserved", wintypes.DWORD), ("DriverPath", wintypes.WCHAR * MAX_PATH)]

    # Fixed part only; the variable-length HardwareID array is not read.
    class SP_DRVINFO_DETAIL_DATA_W(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("InfDate", FILETIME),
                    ("CompatIDsOffset", wintypes.DWORD), ("CompatIDsLength", wintypes.DWORD),
                    ("Reserved", ctypes.c_size_t),
                    ("SectionName", wintypes.WCHAR * LINE_LEN),
                    ("InfFileName", wintypes.WCHAR * MAX_PATH),
                    ("DrvDescription", wintypes.WCHAR * LINE_LEN),
                    ("HardwareID", wintypes.WCHAR * 1)]

    try:
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        newdev = ctypes.WinDLL("newdev", use_last_error=True)
    except OSError as e:
        return False, f"SetupAPI unavailable: {e}"

    PDEV = ctypes.POINTER(SP_DEVINFO_DATA)
    PDRV = ctypes.POINTER(SP_DRVINFO_DATA_W)
    setupapi.SetupDiCreateDeviceInfoList.restype = ctypes.c_void_p
    setupapi.SetupDiCreateDeviceInfoList.argtypes = [ctypes.c_void_p, wintypes.HWND]
    setupapi.SetupDiOpenDeviceInfoW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.HWND,
                                                wintypes.DWORD, PDEV]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiGetDeviceInstallParamsW.argtypes = [ctypes.c_void_p, PDEV,
                                                       ctypes.POINTER(SP_DEVINSTALL_PARAMS_W)]
    setupapi.SetupDiSetDeviceInstallParamsW.argtypes = setupapi.SetupDiGetDeviceInstallParamsW.argtypes
    setupapi.SetupDiBuildDriverInfoList.argtypes = [ctypes.c_void_p, PDEV, wintypes.DWORD]
    setupapi.SetupDiDestroyDriverInfoList.argtypes = setupapi.SetupDiBuildDriverInfoList.argtypes
    setupapi.SetupDiEnumDriverInfoW.argtypes = [ctypes.c_void_p, PDEV, wintypes.DWORD, wintypes.DWORD, PDRV]
    setupapi.SetupDiGetDriverInfoDetailW.argtypes = [ctypes.c_void_p, PDEV, PDRV,
                                                    ctypes.POINTER(SP_DRVINFO_DETAIL_DATA_W),
                                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    setupapi.SetupDiSetSelectedDriverW.argtypes = [ctypes.c_void_p, PDEV, PDRV]
    setupapi.SetupDiSetDeviceRegistryPropertyW.argtypes = [ctypes.c_void_p, PDEV, wintypes.DWORD,
                                                          ctypes.c_char_p, wintypes.DWORD]
    setupapi.SetupDiCallClassInstaller.argtypes = [wintypes.DWORD, ctypes.c_void_p, PDEV]
    newdev.DiInstallDevice.argtypes = [wintypes.HWND, ctypes.c_void_p, PDEV, PDRV, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.BOOL)]

    def err(prefix):
        code = ctypes.get_last_error()
        return f"{prefix} failed (Win32 error {code}: {ctypes.FormatError(code).strip()})"

    if not os.path.isfile(inf_path):
        return False, f"Inbox driver {inf_path} not found"

    hdev = setupapi.SetupDiCreateDeviceInfoList(None, None)
    if not hdev or hdev == ctypes.c_void_p(-1).value:
        return False, err("SetupDiCreateDeviceInfoList")
    notes = []
    try:
        dev = SP_DEVINFO_DATA()
        dev.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
        if not setupapi.SetupDiOpenDeviceInfoW(hdev, instance_id, None, 0, ctypes.byref(dev)):
            return False, err(f"SetupDiOpenDeviceInfo({instance_id})")

        if bytes(dev.ClassGuid) == bytes(ctypes.sizeof(GUID)):
            # A driverless device can have no setup class at all; the inbox
            # WinUSB driver belongs to the USBDevice class.
            guid_bytes = (USB_DEVICE_CLASS_GUID + "\0").encode("utf-16-le")
            setupapi.SetupDiSetDeviceRegistryPropertyW(hdev, ctypes.byref(dev), SPDRP_CLASSGUID,
                                                      guid_bytes, len(guid_bytes))
            cls_bytes = "USBDevice\0".encode("utf-16-le")
            setupapi.SetupDiSetDeviceRegistryPropertyW(hdev, ctypes.byref(dev), SPDRP_CLASS,
                                                      cls_bytes, len(cls_bytes))
            notes.append("assigned USBDevice class")

        params = SP_DEVINSTALL_PARAMS_W()
        params.cbSize = ctypes.sizeof(SP_DEVINSTALL_PARAMS_W)
        if not setupapi.SetupDiGetDeviceInstallParamsW(hdev, ctypes.byref(dev), ctypes.byref(params)):
            return False, err("SetupDiGetDeviceInstallParams")
        params.DriverPath = inf_path
        params.Flags |= DI_ENUMSINGLEINF
        params.FlagsEx |= DI_FLAGSEX_ALLOWEXCLUDEDDRVS
        if not setupapi.SetupDiSetDeviceInstallParamsW(hdev, ctypes.byref(dev), ctypes.byref(params)):
            return False, err("SetupDiSetDeviceInstallParams")

        last_error = "'WinUsb Device' (WINUSB.NT) entry not found in " + inf_path
        for driver_type in (SPDIT_CLASSDRIVER, SPDIT_COMPATDRIVER):
            if not setupapi.SetupDiBuildDriverInfoList(hdev, ctypes.byref(dev), driver_type):
                last_error = err("SetupDiBuildDriverInfoList")
                continue
            try:
                index = 0
                while True:
                    info = SP_DRVINFO_DATA_W()
                    info.cbSize = ctypes.sizeof(SP_DRVINFO_DATA_W)
                    if not setupapi.SetupDiEnumDriverInfoW(hdev, ctypes.byref(dev), driver_type,
                                                           index, ctypes.byref(info)):
                        break
                    index += 1
                    detail = SP_DRVINFO_DETAIL_DATA_W()
                    # cbSize must be sizeof(SP_DRVINFO_DETAIL_DATA_W); Windows
                    # rejects the "fixed part only" size with ERROR_INVALID_USER_BUFFER.
                    detail.cbSize = ctypes.sizeof(SP_DRVINFO_DETAIL_DATA_W)
                    section = ""
                    ctypes.set_last_error(0)
                    got_detail = setupapi.SetupDiGetDriverInfoDetailW(
                        hdev, ctypes.byref(dev), ctypes.byref(info), ctypes.byref(detail),
                        ctypes.sizeof(detail), None)
                    # ERROR_INSUFFICIENT_BUFFER (122): the fixed part is still filled in.
                    if got_detail or ctypes.get_last_error() == 122:
                        section = detail.SectionName or ""
                    desc = (info.Description or "").strip().lower()
                    provider = (info.ProviderName or "").strip().lower()
                    # The plain WinUSB function driver entry is "WinUsb Device".
                    # On Windows 11 ARM64 its detail SectionName is "WINUSB"
                    # (winusb.inf also offers Billboard/ADB/VM redirection
                    # entries, which must not be picked).
                    is_winusb = desc == "winusb device" and section.upper() in (
                        "", "WINUSB", INBOX_WINUSB_SECTION)
                    if not is_winusb or provider not in ("", "microsoft"):
                        continue

                    setupapi.SetupDiSetSelectedDriverW(hdev, ctypes.byref(dev), ctypes.byref(info))
                    reboot = wintypes.BOOL(False)
                    ctypes.set_last_error(0)
                    if newdev.DiInstallDevice(None, hdev, ctypes.byref(dev), ctypes.byref(info), 0,
                                              ctypes.byref(reboot)):
                        msg = f"SetupAPI installed inbox {os.path.basename(inf_path)} ({info.Description})"
                        if reboot.value:
                            msg += "; Windows reports a reboot is required"
                        return True, "; ".join(notes + [msg])
                    last_error = err("DiInstallDevice")
                    # Fallback for older systems / edge cases.
                    ctypes.set_last_error(0)
                    if setupapi.SetupDiCallClassInstaller(DIF_INSTALLDEVICE, hdev, ctypes.byref(dev)):
                        return True, "; ".join(notes + ["Installed inbox winusb.inf via DIF_INSTALLDEVICE"])
                    last_error += "; " + err("DIF_INSTALLDEVICE")
            finally:
                setupapi.SetupDiDestroyDriverInfoList(hdev, ctypes.byref(dev), driver_type)
        return False, "; ".join(notes + [last_error])
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)


# ---------------------------------------------------------------------------
# Binding logic
# ---------------------------------------------------------------------------

def _norm_guid(g):
    return str(g or "").strip().upper()


def device_uses_winusb(backend, instance_id):
    values = backend.read_device_values(instance_id)
    if str(values.get("Service") or "").upper() != WINUSB_SERVICE:
        return False
    driver = str(values.get("Driver") or "")
    return driver.upper().startswith(USB_DEVICE_CLASS_GUID.upper())


def _ensure_interface_guid(backend, instance_id, guid, log):
    current = backend.read_interface_guids(instance_id)
    if any(_norm_guid(g) == _norm_guid(guid) for g in current):
        return False
    backend.write_interface_guids(instance_id, [guid] + list(current))
    log(f"  Registered DFU device interface GUID {guid}.")
    return True


def bind_device_to_inbox_winusb(backend, instance_id, dfu_key, log=lambda _m: None,
                               settle_seconds=2.0, sleep=time.sleep):
    """Bind one connected DFU device instance to the inbox WinUSB driver.
    Returns (ok, message). Idempotent: an instance that is already bound
    correctly is left alone (no reinstall, no restart)."""
    guid = DFU_INTERFACE_GUIDS[dfu_key]
    label = DFU_LABELS.get(dfu_key, "DFU")
    log(f"Windows on ARM64: binding {label} device {instance_id} to the inbox Microsoft WinUSB driver.")

    try:
        already_winusb = device_uses_winusb(backend, instance_id)
        changed = False

        if already_winusb:
            log("  Device is already using the WinUSB driver.")
        else:
            ok, detail = backend.setupapi_install_inbox_winusb(instance_id)
            log(f"  SetupAPI: {detail}")
            changed = True
            if not device_uses_winusb(backend, instance_id):
                driver_key = backend.find_inbox_winusb_driver_key()
                if not driver_key:
                    return False, (
                        f"Could not bind {instance_id} to the inbox WinUSB driver ({detail}), and no "
                        "existing inbox winusb.inf driver key was found to fall back to.")
                log(f"  Falling back to inbox WinUSB driver key {driver_key}.")
                # Driver first: if the second write fails, Service is still not
                # WINUSB, so a retry redoes the binding instead of assuming it.
                backend.write_device_value(instance_id, "Driver", driver_key, "sz")
                backend.write_device_value(instance_id, "Service", WINUSB_SERVICE, "sz")
                backend.write_device_value(instance_id, "ClassGUID", USB_DEVICE_CLASS_GUID, "sz")

        values = backend.read_device_values(instance_id)
        if values.get("ConfigFlags", 0) not in (0, None):
            backend.write_device_value(instance_id, "ConfigFlags", 0, "dword")
            changed = True

        if _ensure_interface_guid(backend, instance_id, guid, log):
            changed = True

        present, status = backend.device_status(instance_id)
        if not changed and present and status and status.upper() != "OK":
            # e.g. an earlier run wrote the binding but the restart failed.
            log(f"  Device status is '{status}'; restarting it to load the WinUSB binding.")
            changed = True

        if changed:
            ok, output = backend.restart_device(instance_id)
            log(f"  pnputil /restart-device: {'ok' if ok else 'failed'}{(' - ' + output) if output else ''}")
            if not ok:
                return False, (f"{instance_id} was configured for WinUSB, but pnputil /restart-device failed"
                               f"{(' (' + output + ')') if output else ''}. Unplug and replug the board, "
                               "then run Fix Driver again.")
            if settle_seconds:
                sleep(settle_seconds)
            present, status = backend.device_status(instance_id)

        if not device_uses_winusb(backend, instance_id):
            values = backend.read_device_values(instance_id)
            return False, (f"{instance_id} is not using WinUSB after the binding attempt "
                           f"(Service={values.get('Service')!r}, Driver={values.get('Driver')!r}).")
        guids = backend.read_interface_guids(instance_id)
        if not any(_norm_guid(g) == _norm_guid(guid) for g in guids):
            return False, f"{instance_id} is using WinUSB but the DFU interface GUID {guid} is not registered."

        if present is False:
            return False, (f"{instance_id} is configured for WinUSB but is no longer connected. Plug the "
                           "board back in (in DFU mode) and run Fix Driver again.")
        if present and status and status.upper() != "OK":
            return False, f"{instance_id} is bound to WinUSB but Windows reports device status '{status}'."
        driver = backend.read_device_values(instance_id).get("Driver")
        inbox = backend.class_driver_key_is_inbox_winusb(driver)
        suffix = "" if inbox else " (WinUSB driver key is not the inbox winusb.inf, but the device is working)"
        return True, f"{label} device {instance_id} is bound to the Windows inbox WinUSB driver{suffix}."
    except PermissionError as e:
        return False, f"Access denied while configuring {instance_id}: {e}. Run the app as Administrator."
    except OSError as e:
        return False, f"Windows error while configuring {instance_id}: {e}"


def install_inbox_winusb_for_dfu(backend, dfu_key, present_instances, log=lambda _m: None, **kwargs):
    """ARM64 entry point. ``present_instances`` is a list of instance IDs of
    currently connected DFU devices of type ``dfu_key``.
    Returns (ok, message)."""
    label = DFU_LABELS.get(dfu_key, "DFU")
    if not present_instances:
        return False, ARM64_NO_DFU_DEVICE.format(label=label)
    results = [bind_device_to_inbox_winusb(backend, iid, dfu_key, log, **kwargs) for iid in present_instances]
    ok = all(r[0] for r in results)
    return ok, "\n".join(r[1] for r in results)
