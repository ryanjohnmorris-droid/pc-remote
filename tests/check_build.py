"""Check that the root server.py and PC-Remote.zip match what source/ builds.

Builds a fresh copy in a temporary folder (the repo is not touched) and compares.
If this fails, run:  python source/build_single.py   and commit the result.
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def norm(b):
    return b.replace(b"\r\n", b"\n")   # a build on Windows writes CRLF line endings


def zip_files(path):
    with zipfile.ZipFile(path) as z:
        return {n: norm(z.read(n)) for n in z.namelist()}


def main():
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        shutil.copytree(ROOT / "source", tmp / "source")
        subprocess.run([sys.executable, str(tmp / "source" / "build_single.py")], check=True,
                       stdout=subprocess.DEVNULL)
        if norm((tmp / "server.py").read_bytes()) != norm((ROOT / "server.py").read_bytes()):
            problems.append("server.py")
        if zip_files(tmp / "PC-Remote.zip") != zip_files(ROOT / "PC-Remote.zip"):
            problems.append("PC-Remote.zip")
    if problems:
        print("Out of date: " + ", ".join(problems))
        print("Fix: run  python source/build_single.py  and commit the changed files.")
        return 1
    print("server.py and PC-Remote.zip match source/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
