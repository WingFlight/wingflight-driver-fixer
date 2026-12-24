"""Make src/ importable and stub GUI/serial dependencies that may be missing
on a headless test machine (tkinter) - the tests never open a window."""
import sys
import types
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

try:
    import tkinter
except ImportError:
    tk = types.ModuleType("tkinter")
    for name in ("ttk", "scrolledtext", "messagebox"):
        sub = types.ModuleType("tkinter." + name)
        setattr(tk, name, sub)
        sys.modules["tkinter." + name] = sub
    sys.modules["tkinter"] = tk

try:
    import serial
except ImportError:
    serial = types.ModuleType("serial")
    tools = types.ModuleType("serial.tools")
    lp = types.ModuleType("serial.tools.list_ports")
    lp.comports = list
    tools.list_ports = lp
    serial.tools = tools
    sys.modules["serial"] = serial
    sys.modules["serial.tools"] = tools
    sys.modules["serial.tools.list_ports"] = lp
