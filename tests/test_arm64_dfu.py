from pathlib import Path

import pytest

import arm64_dfu as a
import driver_fixer_gui as gui

STM32 = a.STM32_DFU
GD32 = a.GD32_DFU
STM32_GUID = a.DFU_INTERFACE_GUIDS[STM32]
GD32_GUID = a.DFU_INTERFACE_GUIDS[GD32]
STM32_ID = r"USB\VID_0483&PID_DF11\306F37793432"
GD32_ID = r"USB\VID_28E9&PID_0189\ABC123"
CLASS = a.USB_DEVICE_CLASS_GUID


# --------------------------------------------------------------------------
# Architecture detection
# --------------------------------------------------------------------------

@pytest.mark.parametrize("environ,machine,native,expected", [
    # native ARM64 Python
    ({"PROCESSOR_ARCHITECTURE": "ARM64"}, "ARM64", "ARM64", True),
    # x64 PyInstaller exe emulated on ARM64: PROCESSOR_ARCHITECTURE says AMD64
    ({"PROCESSOR_ARCHITECTURE": "AMD64", "PROCESSOR_ARCHITEW6432": "ARM64"}, "AMD64", None, True),
    # x86 exe emulated on ARM64
    ({"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "ARM64"}, "x86", None, True),
    # emulated, env vars unhelpful, but IsWow64Process2 knows the native machine
    ({"PROCESSOR_ARCHITECTURE": "AMD64"}, "AMD64", "ARM64", True),
    # only platform.machine() tells us
    ({}, "ARM64", None, True),
    # real x64 Windows
    ({"PROCESSOR_ARCHITECTURE": "AMD64"}, "AMD64", "AMD64", False),
    # 32-bit process on x64 Windows
    ({"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "AMD64"}, "x86", "AMD64", False),
    ({}, "", None, False),
])
def test_is_windows_arm64(environ, machine, native, expected):
    assert a.is_windows_arm64("win32", environ, machine, native or "") is expected


def test_is_windows_arm64_false_off_windows():
    assert a.is_windows_arm64("linux", {"PROCESSOR_ARCHITECTURE": "ARM64"}, "ARM64", "ARM64") is False


def test_is_windows_arm64_case_insensitive():
    assert a.is_windows_arm64("win32", {"PROCESSOR_ARCHITEW6432": "arm64"}, "amd64", "") is True


# --------------------------------------------------------------------------
# Fake Windows backend
# --------------------------------------------------------------------------

class FakeBackend:
    def __init__(self, devices=None, guids=None, inbox_key=CLASS + r"\0003",
                 setupapi_result=(True, "SetupAPI installed inbox winusb.inf (WinUsb Device)"),
                 setupapi_binds=True, class_keys_inbox=True, status=(True, "OK"),
                 restart_ok=True, raise_on_write=None):
        self.devices = devices if devices is not None else {}
        self.guids = guids if guids is not None else {}
        self.inbox_key = inbox_key
        self.setupapi_result = setupapi_result
        self.setupapi_binds = setupapi_binds
        self.class_keys_inbox = class_keys_inbox
        self.status = status
        self.restart_ok = restart_ok
        self.raise_on_write = raise_on_write
        self.calls = []

    def read_device_values(self, iid):
        return dict(self.devices.get(iid, {}))

    def write_device_value(self, iid, name, value, kind):
        if self.raise_on_write:
            raise self.raise_on_write
        self.calls.append(("write", iid, name, value, kind))
        self.devices.setdefault(iid, {})[name] = value

    def read_interface_guids(self, iid):
        return list(self.guids.get(iid, []))

    def write_interface_guids(self, iid, guids):
        if self.raise_on_write:
            raise self.raise_on_write
        self.calls.append(("guids", iid, list(guids)))
        self.guids[iid] = list(guids)

    def find_inbox_winusb_driver_key(self):
        self.calls.append(("find_inbox",))
        return self.inbox_key

    def class_driver_key_is_inbox_winusb(self, driver_key):
        return self.class_keys_inbox

    def setupapi_install_inbox_winusb(self, iid):
        self.calls.append(("setupapi", iid))
        ok, detail = self.setupapi_result
        if ok and self.setupapi_binds:
            d = self.devices.setdefault(iid, {})
            d["Service"] = "WINUSB"
            d["Driver"] = CLASS + r"\0004"
            d["ClassGUID"] = CLASS
        return ok, detail

    def restart_device(self, iid):
        self.calls.append(("restart", iid))
        return self.restart_ok, "Device restarted successfully." if self.restart_ok else "Failed"

    def device_status(self, iid):
        return self.status

    def names(self):
        return [c[0] for c in self.calls]


def bind(backend, iid=STM32_ID, key=STM32):
    logs = []
    ok, msg = a.bind_device_to_inbox_winusb(backend, iid, key, logs.append, settle_seconds=0)
    return ok, msg, logs


DRIVERLESS = {"ConfigFlags": 0}
BOUND = {"Service": "WINUSB", "Driver": CLASS + r"\0003", "ClassGUID": CLASS, "ConfigFlags": 0}


def test_setupapi_binds_driverless_stm32():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)})
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert b.devices[STM32_ID]["Service"] == "WINUSB"
    assert b.guids[STM32_ID] == [STM32_GUID]
    assert ("restart", STM32_ID) in b.calls
    assert "find_inbox" not in b.names()  # no registry fallback needed
    assert "inbox WinUSB" in msg


def test_gd32_gets_its_own_interface_guid():
    b = FakeBackend(devices={GD32_ID: dict(DRIVERLESS)})
    ok, msg, _ = bind(b, GD32_ID, GD32)
    assert ok, msg
    assert b.guids[GD32_ID] == [GD32_GUID]


def test_already_bound_device_is_left_untouched():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [STM32_GUID]})
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert b.calls == []  # no SetupAPI, no writes, no restart


def test_bound_but_missing_guid_only_adds_guid_and_restarts():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)})
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert "setupapi" not in b.names()
    assert b.guids[STM32_ID] == [STM32_GUID]
    assert b.names().count("restart") == 1


def test_existing_other_guids_are_preserved():
    other = "{11111111-2222-3333-4444-555555555555}"
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [other]})
    ok, _, _ = bind(b)
    assert ok
    assert b.guids[STM32_ID] == [STM32_GUID, other]


def test_guid_match_is_case_insensitive():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [STM32_GUID.lower()]})
    ok, _, _ = bind(b)
    assert ok
    assert b.calls == []


def test_setupapi_failure_falls_back_to_existing_inbox_key():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)},
                    setupapi_result=(False, "DiInstallDevice failed (Win32 error 5: Access denied)"))
    ok, msg, _logs = bind(b)
    assert ok, msg
    d = b.devices[STM32_ID]
    assert d["Service"] == "WINUSB"
    assert d["Driver"] == CLASS + r"\0003"
    assert d["ClassGUID"] == CLASS
    assert b.guids[STM32_ID] == [STM32_GUID]
    assert ("restart", STM32_ID) in b.calls


def test_setupapi_reports_success_but_not_bound_uses_fallback():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, setupapi_binds=False)
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert b.devices[STM32_ID]["Driver"] == CLASS + r"\0003"


def test_fresh_pc_without_inbox_key_and_setupapi_failure_reports_clearly():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, inbox_key=None,
                    setupapi_result=(False, "DiInstallDevice failed (Win32 error 2)"))
    ok, msg, _logs = bind(b)
    assert not ok
    assert "DiInstallDevice failed" in msg
    assert "no existing inbox winusb.inf driver key" in msg
    assert not any(c[0] == "write" for c in b.calls)


def test_fresh_pc_setupapi_creates_binding():
    # Fresh ARM64 PC: no winusb class key exists beforehand; SetupAPI creates it.
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, inbox_key=None)
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert "find_inbox" not in b.names()


def test_nonzero_configflags_cleared():
    dev = dict(BOUND, ConfigFlags=1)
    b = FakeBackend(devices={STM32_ID: dev}, guids={STM32_ID: [STM32_GUID]})
    ok, msg, _logs = bind(b)
    assert ok, msg
    assert ("write", STM32_ID, "ConfigFlags", 0, "dword") in b.calls
    assert ("restart", STM32_ID) in b.calls


def test_device_status_error_is_failure():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, status=(True, "Error"))
    ok, msg, _logs = bind(b)
    assert not ok
    assert "status 'Error'" in msg


def test_permission_error_mentions_administrator():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, raise_on_write=PermissionError("denied"))
    ok, msg, _logs = bind(b)
    assert not ok
    assert "Administrator" in msg


def test_non_inbox_winusb_still_ok_with_note():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [STM32_GUID]}, class_keys_inbox=False)
    ok, msg, _logs = bind(b)
    assert ok
    assert "not the inbox" in msg


def test_no_connected_device_explains_per_instance_binding():
    b = FakeBackend()
    ok, msg = a.install_inbox_winusb_for_dfu(b, STM32, [], settle_seconds=0)
    assert not ok
    assert "No STM32 DFU device is currently connected" in msg
    assert "individually" in msg
    assert "DFU/bootloader mode" in msg
    assert b.calls == []


def test_multiple_instances_all_bound():
    other = STM32_ID + "X"
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS), other: dict(DRIVERLESS)})
    ok, msg = a.install_inbox_winusb_for_dfu(b, STM32, [STM32_ID, other], settle_seconds=0)
    assert ok, msg
    assert b.guids[STM32_ID] == [STM32_GUID] and b.guids[other] == [STM32_GUID]


def test_multiple_instances_one_failure_fails_overall():
    other = STM32_ID + "X"
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS), other: dict(DRIVERLESS)}, status=(True, "Error"))
    ok, msg = a.install_inbox_winusb_for_dfu(b, STM32, [STM32_ID, other], settle_seconds=0)
    assert not ok


def test_manual_fallback_points_to_device_manager_not_zadig_install():
    text = a.ARM64_MANUAL_FALLBACK
    assert "Device Manager" in text and "WinUsb Device" in text and "Let me pick" in text
    assert "Zadig will not help on ARM64" in text


def test_interface_guids_match_bundled_infs():
    root = Path(__file__).resolve().parents[1] / "src" / "drivers"
    stm = (root / "stm32" / "STM32Bootloader.inf").read_text(encoding="utf-16")
    gd = (root / "gd32" / "GD32Bootloader.inf").read_text(encoding="utf-8")
    assert STM32_GUID in stm
    assert GD32_GUID in gd


# --------------------------------------------------------------------------
# Dispatch in the GUI module: x64/x86 unchanged, ARM64 uses inbox binding
# --------------------------------------------------------------------------

class FakeCompleted:
    def __init__(self, rc=0, out="Driver package installed."):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


def test_x64_path_still_runs_pnputil_add_driver(monkeypatch):
    cmds = []

    def fake_run(cmd, timeout):
        cmds.append(cmd)
        return FakeCompleted()

    monkeypatch.setattr(gui, "_run_hidden", fake_run)
    monkeypatch.setattr(gui.arm64_dfu, "install_inbox_winusb_for_dfu",
                        lambda *a_, **k: pytest.fail("ARM64 path used on x64"))
    ok, msg = gui.install_driver_for_target(STM32, arm64=False)
    assert ok
    assert len(cmds) == 1
    assert cmds[0][:2] == ["pnputil.exe", "/add-driver"]
    assert cmds[0][2].endswith("STM32Bootloader.inf")
    assert cmds[0][3] == "/install"


def test_x64_gd32_path_unchanged(monkeypatch):
    cmds = []
    monkeypatch.setattr(gui, "_run_hidden", lambda cmd, timeout: cmds.append(cmd) or FakeCompleted(1, "bad"))
    ok, msg = gui.install_driver_for_target(GD32, arm64=False)
    assert not ok and msg == "bad"
    assert cmds[0][2].endswith("GD32Bootloader.inf")


def test_arm64_path_binds_present_instances_only(monkeypatch):
    monkeypatch.setattr(gui, "_run_hidden",
                        lambda *a_, **k: pytest.fail("pnputil /add-driver must not run on ARM64"))
    monkeypatch.setattr(gui, "scan_dfu_devices", lambda: [
        (STM32, STM32_ID, "DFU", False),
        (GD32, GD32_ID, "GD", False),
    ])
    seen = {}

    def fake_install(backend, key, instances, log):
        seen["key"] = key
        seen["instances"] = instances
        return True, "bound"

    monkeypatch.setattr(gui.arm64_dfu, "install_inbox_winusb_for_dfu", fake_install)
    ok, msg = gui.install_driver_for_target(STM32, arm64=True)
    assert ok and msg == "bound"
    assert seen == {"key": STM32, "instances": [STM32_ID]}


def test_arm64_path_with_no_device(monkeypatch):
    monkeypatch.setattr(gui, "scan_dfu_devices", list)
    ok, msg = gui.install_driver_for_target(GD32, arm64=True)
    assert not ok
    assert "GD32/AT32 DFU device is currently connected" in msg


def test_restart_failure_is_reported_as_failure():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, restart_ok=False)
    ok, msg, _logs = bind(b)
    assert not ok
    assert "restart-device failed" in msg
    assert "Unplug and replug" in msg


def test_bound_device_with_error_status_is_restarted():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [STM32_GUID]}, status=(True, "Error"))
    ok, msg, _logs = bind(b)
    assert not ok  # still Error after restart -> not reported as success
    assert ("restart", STM32_ID) in b.calls
    assert "setupapi" not in b.names()


def test_absent_device_is_not_reported_as_success():
    b = FakeBackend(devices={STM32_ID: dict(BOUND)}, guids={STM32_ID: [STM32_GUID]}, status=(False, "Unknown"))
    ok, msg, _logs = bind(b)
    assert not ok
    assert "no longer connected" in msg


def test_fallback_writes_driver_before_service():
    b = FakeBackend(devices={STM32_ID: dict(DRIVERLESS)}, setupapi_result=(False, "failed"))
    ok, msg, _logs = bind(b)
    assert ok, msg
    writes = [c[2] for c in b.calls if c[0] == "write"]
    assert writes.index("Driver") < writes.index("Service")
