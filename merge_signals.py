"""
Merge signal_history.json from GitHub into local VPS file.
Adds new records from GitHub without overwriting bot-added signals.

Usage:
    python3 merge_signals.py <github_file>

Example:
    wget -O /tmp/signal_history_new.json "<github_raw_url>"
    python3 merge_signals.py /tmp/signal_history_new.json
"""

import json
import sys
import os

LOCAL = os.path.join(os.path.dirname(__file__), "signal_history.json")


def merge(new_file: str):
    with open(LOCAL, encoding="utf-8") as f:
        local = json.load(f)

    with open(new_file, encoding="utf-8") as f:
        remote = json.load(f)

    local_ids  = {s.get("id") for s in local}
    remote_ids = {s.get("id") for s in remote}

    # Records in remote but not local → add them
    added = [s for s in remote if s.get("id") not in local_ids]

    # Records in local but not remote → keep them (bot-added signals)
    kept = len(local) - len([s for s in local if s.get("id") in remote_ids])

    # For records in both: take remote version (has manual corrections)
    merged = []
    remote_map = {s.get("id"): s for s in remote}
    for s in local:
        sid = s.get("id")
        if sid in remote_map:
            merged.append(remote_map[sid])  # use corrected remote version
        else:
            merged.append(s)               # keep local bot-added record

    # Add new records from remote
    merged.extend(added)

    with open(LOCAL, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, ensure_ascii=False)

    print(f"✅ Merge complete:")
    print(f"   Local records  : {len(local)}")
    print(f"   Remote records : {len(remote)}")
    print(f"   Added from remote : {len(added)}")
    print(f"   Bot-only records kept : {kept}")
    print(f"   Total after merge : {len(merged)}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 merge_signals.py <new_file>")
        sys.exit(1)
    merge(sys.argv[1])
