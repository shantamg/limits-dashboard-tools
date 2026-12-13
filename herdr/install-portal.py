#!/usr/bin/env python3
"""Install the portal Herdr mod and bind Cmd+Shift+H to it.

Copies herdr/portal/ to <app>/mods/portal and adds
"cmd-shift-h": "mod.open:portal" to the "global" section of <app>/keys.json,
where <app> is $HERDR_APP_HOME or ~/.config/herdr-app.

It binds the key only if no section of keys.json binds it yet. On a clash, a
missing keys.json or one that is not plain JSON, it changes nothing and says why.
Before it changes keys.json it saves a copy beside it (keys.json.bak-<time>),
then writes the new file atomically. Running it again changes nothing.

Exit codes: 0 installed or already installed, 1 the key is taken, 2 cannot install.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KEY = "cmd-shift-h"
ACTION = "mod.open:portal"
MOD = "portal"
MOD_FILES = ("main.js", "mod.json")
SOURCE = Path(__file__).resolve().parent / MOD


def chord(key):
    """A key as a comparable chord: "shift-cmd-H" and "cmd-shift-h" are the same."""
    parts = key.lower().split("-")
    # A trailing "-" is the minus key ("cmd--").
    if key.endswith("-") and len(parts) > 1:
        parts = parts[:-2] + ["-"]
    return (frozenset(parts[:-1]), parts[-1])


def write_atomic(path, text, mode=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def fail(code, message):
    print("install-portal: " + message, file=sys.stderr)
    return code


def main():
    app = Path(os.environ.get("HERDR_APP_HOME") or Path.home() / ".config" / "herdr-app")
    keys_path = app / "keys.json"

    if not keys_path.is_file():
        return fail(2, f"{keys_path} not found. Start Herdr once so it writes keys.json, then run this again. Nothing changed.")
    original = keys_path.read_text()
    try:
        keys = json.loads(original)
    except json.JSONDecodeError as e:
        return fail(2, f"{keys_path} is not plain JSON ({e}). Fix it or add \"{KEY}\": \"{ACTION}\" to \"global\" by hand. Nothing changed.")
    if not isinstance(keys, dict) or not all(isinstance(v, dict) for v in keys.values()):
        return fail(2, f"{keys_path} is not an object of sections. Nothing changed.")
    if "global" not in keys:
        keys["global"] = {}

    want = chord(KEY)
    ours = False
    clashes = []
    for section, bindings in keys.items():
        for key, action in bindings.items():
            if chord(key) != want:
                continue
            if section == "global" and key == KEY and action == ACTION:
                ours = True
            else:
                clashes.append(f'  "{section}": "{key}" -> {json.dumps(action)}')
    if clashes:
        return fail(1, f"{KEY} is already bound in {keys_path}:\n" + "\n".join(clashes)
                    + "\nNothing changed. Free the key, or bind the mod to another key by hand.")

    mod_dir = app / "mods" / MOD
    mod_dir.mkdir(parents=True, exist_ok=True)
    for name in MOD_FILES:
        text = (SOURCE / name).read_text()
        target = mod_dir / name
        if not target.is_file() or target.read_text() != text:
            write_atomic(target, text)
    print(f"Mod files are in {mod_dir}")

    herdr_app = shutil.which("herdr-app")
    if herdr_app:
        check = subprocess.run([herdr_app, "check", str(mod_dir)])
        if check.returncode != 0:
            return fail(2, f"herdr-app check failed for {mod_dir}. keys.json not changed.")

    if ours:
        print(f"{KEY} is already bound to {ACTION}. keys.json not changed.")
        return 0

    keys["global"][KEY] = ACTION
    if keys_path.read_text() != original:
        return fail(2, f"{keys_path} changed while installing. Run this again.")
    backup = keys_path.with_name(f"keys.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(keys_path, backup)
    newline = "\n" if original.endswith("\n") else ""
    write_atomic(keys_path, json.dumps(keys, indent=2) + newline, keys_path.stat().st_mode & 0o7777)
    print(f"Bound {KEY} to {ACTION} in {keys_path} (backup: {backup.name}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
