#!/usr/bin/env python3
"""CD: put what changed in a checked-out repository where the wrapper serves it.

    .venv/bin/python cd.py CHECKOUT PLACE/modules

GitHub Actions runs this on this machine after a push. Where a module comes from is in its own
module.yaml (`repository`: url, branch, path: the module's folder); only the placed modules that come from this repository
and branch are looked at. Only those that changed are placed, by deploy.sh, and only if they load:
for a broken one the old one stays and the exit status is 1. Place a new module once with deploy.sh.
"""

import filecmp
import subprocess
import sys
from pathlib import Path

import yaml

from agora.module import load_module, running_part

DEPLOY = Path(__file__).with_name("deploy.sh")


def git(at: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", at, *args], check=True, capture_output=True, text=True).stdout.strip()


def plain(url: str) -> str:
    return url.rstrip("/").removesuffix(".git")


def files(d: Path) -> dict[str, Path]:
    return {str(p.relative_to(d)): p for p in d.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p != d / "VERSION"}


def same(a: Path, b: Path) -> bool:
    x, y = files(a), files(b)
    return x.keys() == y.keys() and all(filecmp.cmp(x[k], y[k], shallow=False) for k in x)


def place(checkout: Path, modules: Path) -> bool:
    """False when something could not be placed."""
    url, branch = git(checkout, "remote", "get-url", "origin"), git(checkout, "branch", "--show-current")
    good = True
    for dest in sorted(d for d in modules.iterdir() if d.is_dir()):
        f = running_part(dest) / "module.yaml"
        if not f.is_file():
            continue
        repo = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}).get("repository") or {}
        if (plain(repo.get("url", "")), repo.get("branch")) != (plain(url), branch):
            continue
        path = repo["path"]
        try:
            if not (checkout / path).is_dir():
                raise ValueError(f"{path} is not in the repository")
            # the new version may say it now comes from elsewhere in the repository (a module moved)
            moved = (yaml.safe_load((running_part(checkout / path) / "module.yaml").read_text(encoding="utf-8")) or {}).get("repository") or {}
            if moved.get("path") and moved["path"] != path and (checkout / moved["path"]).is_dir():
                path = moved["path"]
            new = checkout / path
            if same(new, dest):
                print(f"{dest.name}: not changed", flush=True)
                continue
            if load_module(new).name != load_module(dest).name:
                raise ValueError("a module cannot change its name")
            subprocess.run(["bash", DEPLOY, checkout, branch, path, dest], check=True)
        except Exception as e:
            good = False
            print(f"{dest.name}: not placed, the old one stays: {e}", file=sys.stderr, flush=True)
    return good


if __name__ == "__main__":
    sys.exit(not place(*(Path(a).expanduser().resolve() for a in sys.argv[1:3])))
