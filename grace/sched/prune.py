"""Prune a cargo target dir of build output no build has used lately.

A shared box keeps one target dir per checkout, and every pin move leaves the
previous generation of dependency artifacts behind: the 0.6 server target grew
to 81 GB across eight pin moves (2026-12-01) and the disk fell under 40 GB three
times. Cargo never deletes an artifact it stopped using.

Unit of deletion: one `<crate>-<hash>` build unit, i.e. its `.fingerprint/`
dir, its `build/` dir and every `deps/` file named for it. The unit's last use
is the newest atime/mtime of any file in it (the root fs is `relatime`, so a
read refreshes atime at least daily). A unit unused for `days` is deleted whole.
Deleting a unit is always safe for cargo: a later build that needs it finds no
fingerprint and rebuilds it.

A profile dir another cargo is building in is skipped: we take its
`.cargo-lock` with a non-blocking flock, the same lock cargo holds, and skip the
profile if we can't. Stdlib only.

    python3 -m grace.sched.prune <target-dir> [--days 3] [--keep 3 --idle-hours 2] [--dry-run]
"""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Tuple


def _last_use(paths: Iterable[Path]) -> float:
    """Newest use of a unit: a FILE's atime or mtime, a DIRECTORY's mtime only.
    Listing a directory (our own walk included) refreshes its atime, so a dir's
    atime would make every unit look used by the prune that is judging it; an
    lstat of a file does not touch the file's atime."""
    newest = 0.0
    for p in paths:
        try:
            st = os.lstat(p)
            if p.is_dir() and not p.is_symlink():
                newest = max(newest, st.st_mtime)
                for root, dirs, files in os.walk(p):
                    for name in dirs:
                        try:
                            newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
                        except OSError:
                            pass
                    for f in files:
                        try:
                            fs = os.lstat(os.path.join(root, f))
                            newest = max(newest, fs.st_atime, fs.st_mtime)
                        except OSError:
                            pass
            else:
                newest = max(newest, st.st_atime, st.st_mtime)
        except OSError:
            pass
    return newest


def _size(p: Path) -> int:
    try:
        if p.is_dir() and not p.is_symlink():
            return sum(_size(c) for c in p.iterdir())
        return os.lstat(p).st_size
    except OSError:
        return 0


def _hash(name: str) -> str:
    """The 16-hex metadata hash cargo appends to every artifact of a unit:
    `.fingerprint/ciris-persist-040c…`, `deps/libciris_persist-040c….rlib` and a
    test binary `deps/every_route_answers-4794…` (whose fingerprint dir is named
    for its PACKAGE, `ciris-server-4794…`) all share it, though their names
    differ (package vs crate name, `lib` prefix, test target name). "" if none."""
    stem = name.split(".", 1)[0]
    _, _, tail = stem.rpartition("-")
    return tail if len(tail) == 16 and all(c in "0123456789abcdef" for c in tail) else ""


def units(profile: Path) -> Dict[str, List[Path]]:
    """Map each `<package>-<hash>` unit in a profile dir to its paths, joined
    on the shared metadata hash."""
    fp = profile / ".fingerprint"
    out: Dict[str, List[Path]] = {}
    by_hash: Dict[str, str] = {}
    if not fp.is_dir():
        return out
    for d in fp.iterdir():
        out[d.name] = [d]
        h = _hash(d.name)
        if h:
            by_hash[h] = d.name
    for sub in ("build", "deps"):
        dd = profile / sub
        if not dd.is_dir():
            continue
        for f in dd.iterdir():
            key = by_hash.get(_hash(f.name))
            if key:
                out[key].append(f)
    return out


def _crate(unit: str) -> str:
    """`ciris-persist-040c1f7292ae6561` -> `ciris-persist`."""
    head, _, tail = unit.rpartition("-")
    return head if head and _hash(unit) else unit


def stale(unit_paths: Dict[str, List[Path]], cutoff: float, keep: int = 0, idle_cutoff: float = 0.0) -> List[str]:
    """The units to delete (a pure read): every unit last used before `cutoff`,
    and, with `keep` > 0, every unit of a crate beyond its `keep` most recently
    used ones that has also sat idle since `idle_cutoff`. The second rule is
    what reclaims a busy day's pin moves: each move leaves a full older
    generation of the same crates, all used within the day."""
    last = {k: _last_use(ps) for k, ps in unit_paths.items()}
    out = {k for k, t in last.items() if t < cutoff}
    if keep > 0:
        by_crate: Dict[str, List[str]] = {}
        for k in last:
            by_crate.setdefault(_crate(k), []).append(k)
        for ks in by_crate.values():
            ks.sort(key=lambda k: last[k], reverse=True)
            out.update(k for k in ks[keep:] if last[k] < idle_cutoff)
    return sorted(out)


def profiles(target: Path) -> List[Path]:
    """Every dir under `target` that holds a `.fingerprint/` (debug, release,
    a profile under a target triple, maturin's)."""
    found = []
    for root, dirs, _files in os.walk(target):
        if ".fingerprint" in dirs:
            found.append(Path(root))
            dirs[:] = []  # don't descend into a profile
    return found


def prune(target: Path, days: float, dry_run: bool = False, log=print, keep: int = 0, idle_hours: float = 2.0) -> Tuple[int, int]:
    now = time.time()
    cutoff = now - days * 86400
    idle_cutoff = now - idle_hours * 3600
    freed = removed = 0
    for prof in profiles(target):
        lock_path = prof / ".cargo-lock"
        lock = None
        try:
            lock = open(lock_path, "a+")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log(f"prune: {prof}: a build holds it; skipped")
            if lock:
                lock.close()
            continue
        try:
            u = units(prof)
            for key in stale(u, cutoff, keep, idle_cutoff):
                for p in u[key]:
                    freed += _size(p)
                    if not dry_run:
                        if p.is_dir() and not p.is_symlink():
                            shutil.rmtree(p, ignore_errors=True)
                        else:
                            try:
                                p.unlink()
                            except OSError:
                                pass
                removed += 1
            inc = prof / "incremental"
            if inc.is_dir():
                for d in inc.iterdir():
                    if _last_use([d]) < cutoff:
                        freed += _size(d)
                        removed += 1
                        if not dry_run:
                            shutil.rmtree(d, ignore_errors=True)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
    verb = "would free" if dry_run else "freed"
    log(f"prune: {target}: {removed} unused build units, {verb} {freed / 2**30:.1f} GB (unused > {days:g} d" + (f"; or beyond the newest {keep} per crate and idle > {idle_hours:g} h)" if keep else ")"))
    return removed, freed


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="grace.sched.prune")
    ap.add_argument("target", type=Path)
    ap.add_argument("--days", type=float, default=3.0)
    ap.add_argument("--keep", type=int, default=0,
                    help="also keep only the N most recently used builds of each crate (older ones idle for --idle-hours are deleted)")
    ap.add_argument("--idle-hours", type=float, default=2.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if not (a.target / "CACHEDIR.TAG").is_file():
        print(f"prune: {a.target} has no CACHEDIR.TAG; not a cargo target dir, refusing", file=sys.stderr)
        return 2
    prune(a.target, a.days, a.dry_run, keep=a.keep, idle_hours=a.idle_hours)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
