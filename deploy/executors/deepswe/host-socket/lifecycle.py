#!/usr/bin/python3
"""Inspect the local socket or remove resources for one AutoEval Compose namespace."""
import json
import os
import re
import stat
import subprocess
import sys
import uuid

docker = ["docker", "--host", "unix:///var/run/docker.sock"]


def owned(kind, owner):
    label = "com.docker.compose.project"
    prefix = "ae-" + owner.hex + "-"
    args = ["ls", "--filter", "label=" + label, "--format", "{{.ID}}"]
    if kind == "container":
        args += ["--all", "--no-trunc"]
    if kind == "volume":
        args[4] = "{{.Name}}"
    ids = subprocess.check_output([*docker, kind, *args], text=True).splitlines()
    if not ids:
        return []
    rows = json.loads(subprocess.check_output([*docker, kind, "inspect", *ids]))
    selected = []
    for row in rows:
        labels = (row.get("Config", row).get("Labels") or {})
        if re.fullmatch(prefix + "[0-9a-f]{16}", labels.get(label, "")):
            selected.append(row["Name"] if kind == "volume" else row["Id"])
    return selected


def main(action, raw):
    owner = uuid.UUID(raw)
    if str(owner) != raw:
        raise ValueError("Non-canonical owner")
    if action == "ensure":
        socket = os.stat("/var/run/docker.sock")
        if not stat.S_ISSOCK(socket.st_mode):
            raise ValueError("Missing local Docker socket")
        print(socket.st_gid)
    elif action == "remove":
        for kind in ("container", "network", "volume"):
            ids = owned(kind, owner)
            if ids:
                flags = ["-fv"] if kind == "container" else []
                subprocess.run([*docker, kind, "rm", *flags, *ids], check=True)
            if owned(kind, owner):
                raise RuntimeError(f"Pending {kind} cleanup for {owner}")
    else:
        raise ValueError("Expected ensure or remove")


if __name__ == "__main__":
    main(*sys.argv[1:])
