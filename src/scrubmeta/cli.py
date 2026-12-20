import argparse
import json
import os
import sys

from . import __version__
from .core import SUPPORTED, clean_file

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv"}
# Folders holding sealed evidence: altering a file there would void its hash or timestamp.
SEALS = {"MANIFEST.sha256", "CHAIN_OF_CUSTODY.md", ".keep-metadata"}


def is_sealed(folder, cache):
    folder = os.path.abspath(folder)
    if folder not in cache:
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        parent = os.path.dirname(folder)
        cache[folder] = (any(n in SEALS or n.endswith(".ots") for n in names)
                         or (parent != folder and is_sealed(parent, cache)))
    return cache[folder]


def find_files(paths, emit):
    cache = {}
    for root in paths:
        if os.path.isfile(root):
            walk = [(os.path.dirname(root), [], [os.path.basename(root)])]
        else:
            walk = os.walk(root)
        for folder, dirs, names in walk:
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".scrubmeta-"))
            if is_sealed(folder or ".", cache):
                dirs[:] = []
                emit({"file": folder or ".", "status": "sealed"})
                continue
            for n in sorted(names):
                p = os.path.join(folder, n)
                if os.path.splitext(n)[1].lower() in SUPPORTED and os.path.isfile(p) and not os.path.islink(p):
                    yield p


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="scrubmeta",
        description="Remove metadata from documents, images, audio and video, IN PLACE.",
        epilog="Exit codes: 0 done, 1 --check found files to clean, 2 usage, 3 some file could not be cleaned.")
    ap.add_argument("paths", nargs="+", metavar="PATH", help="files or folders (recursive)")
    ap.add_argument("--check", action="store_true", help="change nothing; list the files that would change")
    ap.add_argument("--break-signatures", action="store_true", help="also clean digitally signed PDFs")
    ap.add_argument("--json", action="store_true", help="one JSON object per file")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    missing = [p for p in args.paths if not os.path.exists(p)]
    if missing:
        ap.error("no such file or folder: " + ", ".join(missing))

    counts = {}

    def emit(r):
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        if args.json:
            print(json.dumps(r, ensure_ascii=False), flush=True)
        elif r["status"] != "unchanged":
            print(f"{r['status']:<12}{r['file']}" + (f"  ({r['reason']})" if "reason" in r else ""), flush=True)
            for w in r.get("warnings", []):
                print(f"  warning: {w}", flush=True)

    for p in find_files(args.paths, emit):
        emit({"file": p, **clean_file(p, args.check, args.break_signatures)})
    if not args.json:
        print(", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no supported files found", file=sys.stderr)
    if counts.get("error") or counts.get("skipped"):
        return 3
    return 1 if counts.get("would-clean") else 0
