"""Install the check as the README says, in a fresh copy of this repository, and run it
for the first time.

    python3 check/demo_install.py

It copies this repository's files to a temporary folder and runs the README's install
command there, with an empty home folder, so with no pip cache and no pip configuration,
as on a machine where nothing was installed before. It then makes sure that what was
installed is exactly what requirements.txt pins, and runs the check for the first time
with the new environment's Python, against a ready keyper of M1's local set
(check/demo.py ready). The folder is removed at the end.

It uses only Python's standard library, because it runs before anything is installed.
The install reaches GitHub and PyPI; the first run stays on this machine.

The output holds no key, port or path, so a run can be compared line by line with the
saved log in check/logs/. The exit code is 0 when the install and the first run gave the
result written next to them, 1 when one did not, and 2 when the run could not start.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import json  # noqa: E402 — after the line above on purpose
import os  # noqa: E402
import pathlib  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
COMMAND = "python3 check/demo_install.py"

# The install command, exactly as the README gives it. The run stops if the README no
# longer holds this line, so the demo cannot drift from what an operator is told to run.
INSTALL = "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
FIRST_RUN = [".venv/bin/python", "check/demo.py", "ready"]

# What a new virtual environment holds before anything is installed into it: pip, and
# before Python 3.12 also setuptools.
SEED = {"pip", "setuptools"}

# What a fresh copy leaves out: what Git keeps and what a run or an install leaves behind.
NOT_COPIED = shutil.ignore_patterns(".git", ".venv", "__pycache__", "*.pyc", ".pytest_cache")

# Passed through to the install, so that it works behind a proxy as pip itself would.
PASSED_THROUGH = ("PATH", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
                  "http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")

# Run with the new environment's Python: each installed package's name and version, and
# where pip installed a package from when it was a URL (PEP 610's direct_url.json).
LIST_INSTALLED = """
import importlib.metadata, json
out = {}
for dist in importlib.metadata.distributions():
    url = dist.read_text("direct_url.json")
    out[dist.metadata["Name"]] = [dist.version, json.loads(url)["url"] if url else None]
print(json.dumps(out))
"""


def _canonical(name: str) -> str:
    """A package name as pip compares it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pinned() -> tuple[dict[str, str], dict[str, str]]:
    """requirements.txt's pins: {name: version} and, for what is installed from a URL,
    {name: url}."""
    versions, urls = {}, {}
    for line in (REPO / "requirements.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if " @ " in line:
            name, url = line.split(" @ ", 1)
            urls[_canonical(name.split("[", 1)[0])] = url.strip()
        else:
            name, version = line.split("==", 1)
            versions[_canonical(name)] = version.strip()
    return versions, urls


def _environment(home: pathlib.Path) -> dict[str, str]:
    """A bare environment with an empty home folder: no pip cache, no pip configuration."""
    env = {name: os.environ[name] for name in PASSED_THROUGH if name in os.environ}
    env.update(HOME=str(home), XDG_CACHE_HOME=str(home / ".cache"), XDG_CONFIG_HOME=str(home / ".config"),
               # pip loads no configuration file at all when this names the null device.
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
    return env


def _tail(text: str, folder: pathlib.Path, lines: int = 20) -> str:
    """The end of a command's output, without the temporary folder's path."""
    return "\n".join("    | " + line.replace(str(folder), "<folder>") for line in text.splitlines()[-lines:])


def install(copy: pathlib.Path, env: dict[str, str], folder: pathlib.Path) -> bool:
    print("== Install")
    print(f"  command: {COMMAND}")
    print("  a fresh copy of this repository, an empty home folder: no pip cache, no pip configuration")
    print(f"  $ {INSTALL}")
    proc = subprocess.run(INSTALL, shell=True, cwd=copy, env=env, capture_output=True, text=True,
                          timeout=1800, check=False)
    print(f"    exit code {proc.returncode}")
    if proc.returncode != 0:
        print(_tail(proc.stdout + proc.stderr, folder))
        return False

    listed = subprocess.run([".venv/bin/python", "-I", "-c", LIST_INSTALLED], cwd=copy, env=env,
                            capture_output=True, text=True, timeout=120, check=False)
    installed = {_canonical(name): tuple(info) for name, info in json.loads(listed.stdout).items()}
    versions, urls = pinned()
    at_pins = all(installed.get(name, (None,))[0] == version for name, version in versions.items())
    from_urls = all(name in installed and installed[name][1] == url for name, url in urls.items())
    others = sorted(set(installed) - set(versions) - set(urls) - SEED)
    commits = ", ".join(re.sub(r".*/archive/([0-9a-f]{7})[0-9a-f]*\.tar\.gz$", r"\1", url) for url in urls.values())
    print(f"  installed, besides what a new environment holds: {len(set(installed) - SEED)} packages;"
          f" requirements.txt pins {len(versions) + len(urls)}")
    print(f"  each at the version requirements.txt pins: {'yes' if at_pins else 'NO'}")
    print(f"  the suite from its archive at commit {commits}: {'yes' if from_urls else 'NO'}")
    print(f"  nothing else installed: {'yes' if not others else 'NO: ' + ', '.join(others)}")

    print("  $ .venv/bin/pip check")
    check = subprocess.run([".venv/bin/pip", "check"], cwd=copy, env=env, capture_output=True, text=True,
                           timeout=120, check=False)
    for line in (check.stdout + check.stderr).strip().splitlines():
        print(f"    {line}")
    print(f"    exit code {check.returncode}")
    ok = at_pins and from_urls and not others and check.returncode == 0
    print(f"  {'AS EXPECTED' if ok else 'NOT AS EXPECTED'}: the packages requirements.txt pins, and nothing else")
    return ok


def first_run(copy: pathlib.Path, env: dict[str, str], folder: pathlib.Path) -> bool:
    print("== First run")
    print("  the check, with the new environment's Python, against a ready keyper of M1's local set")
    print(f"  $ {' '.join(FIRST_RUN)}")
    proc = subprocess.run(FIRST_RUN, cwd=copy, env=env, capture_output=True, text=True, timeout=600, check=False)
    for line in proc.stdout.rstrip().splitlines():
        print(f"    {line}" if line else "")
    if proc.stderr.strip():
        print(_tail(proc.stderr, folder))
    print(f"    exit code {proc.returncode}")
    ok = proc.returncode == 0 and "RESULT: ready" in proc.stdout
    print(f"  {'AS EXPECTED' if ok else 'NOT AS EXPECTED'}: ready, exit code 0")
    return ok


SUMMARY = {
    "install": "the packages requirements.txt pins, and nothing else",
    "first-run": "ready, exit code 0",
}


def main() -> int:
    readme = (REPO / "README.md").read_text()
    if INSTALL not in readme.splitlines():
        print(f"README.md does not give the install command this demo runs: {INSTALL}", file=sys.stderr)
        return 2
    if shutil.which("python3") is None:
        print("python3 is not on PATH; the README's install command needs it", file=sys.stderr)
        return 2

    print("Install the check as the README says, in a fresh copy of this repository, and run it")
    print("for the first time. The install reaches GitHub and PyPI; the first run stays on this")
    print("machine. The copy is removed at the end")
    print()
    results = {}
    with tempfile.TemporaryDirectory(prefix="readykeyper-install-") as tmp:
        folder = pathlib.Path(tmp)
        copy = folder / "readykeyper"
        shutil.copytree(REPO, copy, ignore=NOT_COPIED)
        (folder / "home").mkdir()
        env = _environment(folder / "home")
        results["install"] = install(copy, env, folder)
        print()
        if results["install"]:
            results["first-run"] = first_run(copy, env, folder)
        else:
            print("== First run")
            print("  not run: the install did not give the result above")
            results["first-run"] = False
    print()
    for name, ok in results.items():
        print(f"{'AS EXPECTED' if ok else 'NOT AS EXPECTED':<16} {name:<27} {SUMMARY[name]}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
