"""Resolve the next stable Windows release and stamp only the staged payload."""
import argparse
from pathlib import Path
import re
import subprocess
import tomllib
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
INIT = "src/skydive_agent/__init__.py"
NUMBER = r"(?:0|[1-9]\d*)"
VERSION = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
RUNTIME = re.compile(rf'^__version__ = "({VERSION})"$', re.M)


def parts(version):
    if not re.fullmatch(VERSION, version):
        raise ValueError(f"Invalid stable version: {version}")
    return tuple(map(int, version.split(".")))


def next_version(floor, tags):
    latest = max((parts(tag[1:]) for tag in tags if re.fullmatch("v" + VERSION, tag)), default=None)
    minimum = parts(floor)
    if latest is None or minimum > latest:
        return floor
    major, minor, patch = latest
    return f"{major}.{minor}.{patch + 1}"


def check(project, runtime):
    version = tomllib.loads(project)["project"]["version"]
    parts(version)
    if RUNTIME.findall(runtime) != [version]:
        raise ValueError("pyproject.toml and runtime versions disagree")
    return version


def archive_version(archive):
    with ZipFile(archive) as bundle:
        def read(path):
            return bundle.read("MiniSkydive-Windows/" + path).decode("utf8").replace("\r\n", "\n")
        return check(read("pyproject.toml"), read(INIT))


def stamp(pkg, previous=None):
    tags = subprocess.check_output(["git", "tag", "--list", "v*"], cwd=ROOT, text=True,
                                   encoding="utf8").splitlines()
    if previous and previous.is_file():
        tags.append("v" + archive_version(previous))
    project = (pkg / "pyproject.toml").read_text("utf8")
    runtime = (pkg / INIT).read_text("utf8")
    version = next_version(check(project, runtime), tags)
    project, count = re.subn(rf'^version = "{VERSION}"$', f'version = "{version}"', project, flags=re.M)
    runtime = RUNTIME.sub(f'__version__ = "{version}"', runtime)
    if count != 1 or check(project, runtime) != version:
        raise ValueError("Cannot stamp Windows release version")
    (pkg / "pyproject.toml").write_bytes(project.encode())
    (pkg / INIT).write_bytes(runtime.encode())
    print(f"Windows v{version}")
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--stage", type=Path)
    action.add_argument("--verify", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    if args.stage:
        stamp(args.stage, args.previous)
    else:
        print(archive_version(args.verify))
