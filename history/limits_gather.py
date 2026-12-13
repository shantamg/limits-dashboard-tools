"""Read this machine's limits-collector cache and print it as one JSON object. Read-only.

usage_history.py pipes this file to each machine (`hc exec -i ... python3 -`), so nothing is
installed there. Stdlib only, Python 3.9+.
"""
import glob
import hashlib
import json
import os
import sys
import time

CONFIG = "~/.config/limits-collector/config.json"
CACHE_DIR = "~/.cache/limits-collector"


def _read_json(path):
    try:
        with open(os.path.expanduser(path)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _homes(source):
    if source.get("home"):
        return [source["home"]]
    return sorted(glob.glob(os.path.expanduser(source.get("glob") or "")))


def gather(config_path=CONFIG, cache_dir=CACHE_DIR):
    """One entry per configured home that has a cached reading (the collector's key scheme)."""
    config = _read_json(config_path) or {}
    readings = []
    for source in config.get("sources") or []:
        for home in _homes(source):
            key = hashlib.sha256(os.path.realpath(os.path.expanduser(home)).encode()).hexdigest()[:16]
            cached = _read_json(os.path.join(cache_dir, "%s-usage-%s.json" % (source.get("provider"), key)))
            reading = (cached or {}).get("reading")
            if isinstance(reading, dict):
                readings.append({"provider": source.get("provider"), "account": source.get("account"),
                                 "home": home, "reading": reading})
    return {"machine": config.get("machine"), "now": int(time.time()), "readings": readings}


def main(_args=None):
    json.dump(gather(), sys.stdout)


if __name__ == "__main__":
    main()
