#!/usr/bin/env python3
"""Download and install pywin32 for the Python that is running this script.

install_print_agent.bat calls this when win32print cannot be imported.
Internet access to PyPI is required. Embeddable Python builds get
site-packages enabled and pip bootstrapped first.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
PYPI_JSON_URL = "https://pypi.org/pypi/pywin32/json"
USER_AGENT = "SmartWagers-PrintAgent-Installer"


def die(message: str, code: int = 1) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(code)


def version_key(version: str) -> tuple:
    parts = []
    for piece in version.split("."):
        digits = []
        for char in piece:
            if char.isdigit():
                digits.append(char)
            else:
                break
        parts.append(int("".join(digits)) if digits else 0)
    return tuple(parts)


def wheel_matches(filename: str, cp: str, plat: str) -> bool:
    """True when a wheel filename targets this CPython tag and Windows platform."""
    name = filename.lower()
    if not name.endswith(".whl"):
        return False
    cp = cp.lower()
    plat = plat.lower()
    return name.endswith(f"-{cp}-{cp}-{plat}.whl") or name.endswith(f"-{cp}-abi3-{plat}.whl")


def iter_release_files(data: dict):
    """Yield (version, file_info) newest release first, skipping yanked files."""
    releases = data.get("releases") or {}
    latest = (data.get("info") or {}).get("version")
    ordered = []
    if latest and latest in releases:
        ordered.append(latest)
    others = [version for version in releases if version != latest]
    others.sort(key=version_key, reverse=True)
    ordered.extend(others)
    for version in ordered:
        for item in releases.get(version) or []:
            if item.get("yanked"):
                continue
            packagetype = item.get("packagetype")
            if packagetype not in (None, "bdist_wheel"):
                continue
            yield version, item


def choose_wheel(data: dict, cp: str, plat: str):
    """Return (version, filename, url) for the newest matching pywin32 wheel."""
    for version, item in iter_release_files(data):
        filename = item.get("filename") or ""
        url = item.get("url") or ""
        if url and wheel_matches(filename, cp, plat):
            return version, filename, url
    return None


def interpreter_wheel_tags() -> tuple[str, str]:
    cp = f"cp{sys.version_info.major}{sys.version_info.minor}"
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        plat = "win_amd64"
    elif machine in ("arm64", "aarch64"):
        plat = "win_arm64"
    elif machine in ("x86", "i386", "i686"):
        plat = "win32"
    else:
        plat = "win_amd64" if sys.maxsize > 2**32 else "win32"
    return cp, plat


def enable_site_packages(python_dir: Path) -> bool:
    """Uncomment import site in an embeddable python*._pth file.

    Returns True when a ._pth file was found (updated or already enabled).
    System Python installs have no ._pth and return False.
    """
    pth_files = list(python_dir.glob("python*._pth"))
    if not pth_files:
        return False
    pth = pth_files[0]
    text = pth.read_text(encoding="utf-8")
    lines = []
    saw_import_site = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") and "import site" in stripped:
            lines.append("import site")
            saw_import_site = True
        elif stripped == "import site":
            lines.append("import site")
            saw_import_site = True
        else:
            lines.append(line)
    if not saw_import_site:
        lines.append("import site")
    if not any("site-packages" in line for line in lines):
        lines.append(r"Lib\site-packages")
    updated = "\n".join(lines) + "\n"
    if updated != text and updated != text + "\n":
        pth.write_text(updated, encoding="utf-8")
        print(f"Enabled site-packages in {pth.name}")
    else:
        print(f"site-packages already enabled in {pth.name}")
    return True


def download(url: str, dest: Path) -> None:
    print(f"Downloading {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(request, timeout=120) as response, dest.open("wb") as out:
        shutil.copyfileobj(response, out)
    print(f"  -> {dest} ({dest.stat().st_size:,} bytes)")


def run(cmd: list[str], check: bool = True) -> int:
    print(">", " ".join(cmd))
    completed = subprocess.run(cmd)
    if check and completed.returncode != 0:
        die(f"Command failed with exit code {completed.returncode}: {' '.join(cmd)}")
    return completed.returncode


def imports_ok(show_error: bool = False) -> bool:
    completed = subprocess.run(
        [sys.executable, "-c", "import win32print, win32con"],
        capture_output=True,
        text=True,
    )
    if show_error and completed.returncode != 0 and completed.stderr:
        print(completed.stderr.strip())
    return completed.returncode == 0


def pip_available() -> bool:
    completed = subprocess.run(
        [sys.executable, "-m", "pip", "--version"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return completed.returncode == 0


def ensure_pip() -> None:
    if pip_available():
        return
    print("pip is missing — trying ensurepip...")
    subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"])
    if pip_available():
        return
    print("Downloading get-pip.py from the internet...")
    dest_dir = Path(tempfile.mkdtemp(prefix="smartwagers-get-pip-"))
    script = dest_dir / "get-pip.py"
    try:
        download(GET_PIP_URL, script)
        run([sys.executable, str(script), "--no-warn-script-location"])
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        die(f"Could not download get-pip.py ({exc}). Check this PC's internet connection.")
    if not pip_available():
        die("pip is still unavailable after get-pip.py")


def pip_install(target: str) -> None:
    run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--force-reinstall",
            "--disable-pip-version-check",
            "--no-warn-script-location",
            target,
        ]
    )


def fetch_pypi_json() -> dict:
    print(f"Resolving pywin32 from {PYPI_JSON_URL}")
    request = urllib.request.Request(PYPI_JSON_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        import json

        return json.load(response)


def run_postinstall() -> None:
    if run([sys.executable, "-m", "pywin32_postinstall", "-install"], check=False) == 0:
        return
    python_dir = Path(sys.executable).resolve().parent
    candidates = [
        python_dir / "Scripts" / "pywin32_postinstall.py",
        python_dir / "Lib" / "site-packages" / "win32" / "scripts" / "pywin32_postinstall.py",
    ]
    purelib = sysconfig.get_paths().get("purelib")
    if purelib:
        candidates.append(Path(purelib) / "win32" / "scripts" / "pywin32_postinstall.py")
    for script in candidates:
        if script.is_file():
            if run([sys.executable, str(script), "-install"], check=False) == 0:
                return
    print("WARNING: pywin32_postinstall did not succeed. Checking whether the modules import anyway.")


def install_matching_wheel() -> None:
    cp, plat = interpreter_wheel_tags()
    print(f"This Python needs a pywin32 wheel tagged {cp} / {plat}.")
    try:
        data = fetch_pypi_json()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"Could not read the PyPI index ({exc}).")
        print("Falling back to: pip install pywin32")
        try:
            pip_install("pywin32")
        except SystemExit:
            die(
                "Could not download pywin32. Check this PC can reach https://pypi.org "
                "and run install_print_agent.bat again."
            )
        return

    chosen = choose_wheel(data, cp, plat)
    if not chosen:
        die(
            "No pywin32 wheel on PyPI matches this Python "
            f"({sys.version.split()[0]}, {cp}, {plat}). "
            "Install the Print Agent package that includes python\\ (Python 3.12), "
            "or use a Python version that publishes a pywin32 wheel."
        )
    version, filename, url = chosen
    print(f"Selected pywin32 {version}: {filename}")
    dest_dir = Path(tempfile.mkdtemp(prefix="smartwagers-pywin32-"))
    wheel_path = dest_dir / filename
    try:
        download(url, wheel_path)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        die(f"Could not download {filename} ({exc}). Check this PC's internet connection.")
    pip_install(str(wheel_path))


def main() -> None:
    if os.name != "nt":
        die("pywin32 can only be installed on Windows.")

    if imports_ok():
        print("pywin32 is already installed for this Python.")
        return

    python_dir = Path(sys.executable).resolve().parent
    if enable_site_packages(python_dir) and imports_ok():
        print("pywin32 is already installed for this Python.")
        return

    print("pywin32 was not found. Downloading and installing it from the internet...")
    ensure_pip()
    install_matching_wheel()
    run_postinstall()
    if not imports_ok(show_error=True):
        die(
            "pywin32 was installed but win32print still cannot be imported. "
            "Install the Microsoft Visual C++ Redistributable (x64), then run "
            "install_print_agent.bat again."
        )
    print("pywin32 installed successfully.")


if __name__ == "__main__":
    main()
