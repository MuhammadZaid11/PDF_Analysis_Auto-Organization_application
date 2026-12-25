"""Optional native folder picker.

Streamlit has no built-in folder chooser, so the "Browse..." button opens the standard Windows
folder dialog (tkinter) in a separate short-lived process. If tkinter is not installed or no
display is available, `is_available()` is False and the dashboard falls back to typing the path.
"""
from __future__ import annotations

import os
import subprocess
import sys
from functools import lru_cache

_PICKER = (
    "import sys, tkinter as tk\n"
    "from tkinter import filedialog\n"
    "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)\n"
    "print(filedialog.askdirectory(initialdir=sys.argv[1] or None, title=sys.argv[2], mustexist=False) or '')\n"
)


@lru_cache(maxsize=1)
def is_available() -> bool:
    try:
        proc = subprocess.run([sys.executable, "-c", "import tkinter"], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def pick_folder(initial: str = "", title: str = "Choose a folder") -> str | None:
    """Show the folder dialog and return the chosen path, or None if cancelled / unavailable."""
    if not is_available():
        return None
    try:
        proc = subprocess.run([sys.executable, "-c", _PICKER, initial or "", title],
                              capture_output=True, text=True, timeout=600, check=False, encoding="utf-8",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})  # keeps Urdu folder names intact
    except (OSError, subprocess.TimeoutExpired):
        return None
    chosen = proc.stdout.strip()
    return chosen.replace("/", "\\") if chosen else None
