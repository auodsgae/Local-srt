"""Local SRT installer.

Run it through the bundled uv, which brings its own Python, so nothing has to be
installed beforehand:

    uv run --no-project --python 3.12 install_localsrt.py [--cpu | --cuda] [--portable]

What it does:

* creates the worker's Python environment with uv (a uv-managed Python 3.12);
* installs PyTorch from the CPU or CUDA index, then the Local SRT wheel;
* ffmpeg comes from the imageio-ffmpeg wheel, so there is no separate ffmpeg
  download or zip extraction;
* on Windows, copies the desktop app, installs WebView2 if it is missing, writes
  LocalSRT.cmd and creates shortcuts.

Downloads go through uv's cache, so running the installer again (to repair,
upgrade or switch CPU/GPU) reuses what was already downloaded.

Only the standard library is used here, because this script runs before any
Local SRT dependency is installed.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PYTHON_VERSION = "3.12"
TORCH_INDEXES = {
    "cpu": "https://download.pytorch.org/whl/cpu",
    "cuda": "https://download.pytorch.org/whl/cu128",
}
TORCH_LOCAL_TAGS = {"cpu": "+cpu", "cuda": "+cu128"}
WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
WEBVIEW2_CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
# Oldest driver branch that runs the CUDA 12.8 PyTorch build (CUDA minor
# version compatibility on Windows).
MIN_CUDA_DRIVER = 528
DESKTOP_EXE = "LocalSRT-MyGO.exe"
IS_WINDOWS = sys.platform == "win32"


class InstallError(RuntimeError):
    pass


def step(message: str) -> None:
    print(f"\n== {message} ==", flush=True)


def run(cmd: list[str | Path], env: dict[str, str] | None = None) -> None:
    printable = " ".join(str(part) for part in cmd)
    print(f"> {printable}", flush=True)
    result = subprocess.run([str(part) for part in cmd], env=env, check=False)
    if result.returncode != 0:
        raise InstallError(f"Command failed with exit code {result.returncode}: {printable}")


def output(cmd: list[str | Path]) -> str | None:
    try:
        result = subprocess.run([str(part) for part in cmd], capture_output=True, text=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def find_uv(explicit: str | None) -> Path:
    candidates = [explicit, os.environ.get("UV")]
    here = Path(__file__).resolve().parent
    candidates += [str(here / ("uv.exe" if IS_WINDOWS else "uv")), shutil.which("uv")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise InstallError("Could not find uv. Run this installer from the Local SRT release package.")


def detect_nvidia_gpu() -> tuple[str, str] | None:
    """Return (GPU name, driver version) when an NVIDIA GPU and driver are present."""
    candidates = [shutil.which("nvidia-smi")]
    if IS_WINDOWS:
        candidates.append(str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"))
    for smi in candidates:
        if not smi or not Path(smi).is_file():
            continue
        found = output([smi, "--query-gpu=name,driver_version", "--format=csv,noheader"])
        if found:
            name, _, driver = found.splitlines()[0].rpartition(",")
            return name.strip(), driver.strip()
    return None


def driver_supports_cuda(driver: str) -> bool:
    try:
        major = int(driver.split(".")[0])
    except ValueError:
        return True
    return major >= MIN_CUDA_DRIVER


def choose_runtime(runtime: str) -> str:
    if runtime != "ask":
        return runtime
    if not IS_WINDOWS:
        return "cpu"
    gpu = detect_nvidia_gpu()
    recommended = "cuda" if gpu and driver_supports_cuda(gpu[1]) else "cpu"
    print()
    if gpu:
        print(f"Found NVIDIA GPU: {gpu[0]} (driver {gpu[1]})")
        if not driver_supports_cuda(gpu[1]):
            print(f"This driver is too old for GPU mode. Update the NVIDIA driver to {MIN_CUDA_DRIVER} or newer to use it.")
    else:
        print("No NVIDIA GPU was found, so the CPU runtime is recommended.")
    print("Choose the speech runtime to download:")
    print("  1. CPU - smaller download, works on most Windows computers" + (" (recommended)" if recommended == "cpu" else ""))
    print("  2. NVIDIA GPU - bigger download, much faster on a compatible NVIDIA GPU" + (" (recommended)" if recommended == "cuda" else ""))
    default = "2" if recommended == "cuda" else "1"
    try:
        choice = input(f"Type 1 or 2, then press Enter [{default}]: ").strip() or default
    except EOFError:
        choice = default
    return "cuda" if choice == "2" else "cpu"


def default_install_root(portable: bool) -> Path:
    if portable:
        return Path(__file__).resolve().parent
    if IS_WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "LocalSRT"
    return Path.home() / ".local" / "share" / "LocalSRT"


def unpack_payload(payload: Path, temp: Path) -> Path:
    if payload.is_dir():
        return payload
    if not payload.is_file():
        raise InstallError(f"The Local SRT package is missing: {payload}")
    target = temp / "payload"
    with zipfile.ZipFile(payload) as archive:
        archive.extractall(target)
    return target


def find_wheel(payload_dir: Path) -> Path:
    wheels = sorted(payload_dir.rglob("local_srt-*.whl"))
    if not wheels:
        raise InstallError("The Local SRT package does not contain the worker wheel.")
    return wheels[-1]


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if IS_WINDOWS else "bin/python3")


def portable_python(root: Path) -> Path:
    return root / "python" / ("python.exe" if IS_WINDOWS else "bin/python3")


def is_junction(path: Path) -> bool:
    return hasattr(path, "is_junction") and path.is_junction()


def remove_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        path.unlink()
        return
    if is_junction(path):
        os.rmdir(path)
        return
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        print(f"Could not remove {path}. It is safe to delete later.")


def prepare_venv(uv: Path, root: Path, env: dict[str, str]) -> Path:
    venv = root / ".venv"
    config = venv / "pyvenv.cfg"
    if config.exists() and "\nuv = " not in "\n" + config.read_text(encoding="utf-8", errors="replace"):
        print("Replacing the Python environment made by the previous installer.")
        remove_tree(venv)
    run([uv, "venv", "--allow-existing", "--python", PYTHON_VERSION, venv], env)
    return venv_python(venv)


def prepare_portable_python(uv: Path, root: Path, temp: Path, env: dict[str, str]) -> Path:
    python = portable_python(root)
    if output([python, "-c", "import sys; print(sys.version_info[:2] == (3, 12))"]) == "True":
        return python
    install_dir = temp / "python-install"
    run([uv, "python", "install", "--install-dir", install_dir, PYTHON_VERSION], env)
    installed = [
        entry
        for entry in install_dir.iterdir()
        if entry.is_dir()
        and not entry.is_symlink()
        and not is_junction(entry)
        and (entry / python.relative_to(root / "python")).is_file()
    ]
    if not installed:
        raise InstallError("uv did not install a usable Python runtime.")
    remove_tree(root / "python")
    shutil.move(str(installed[0]), str(root / "python"))
    for marker in (root / "python").rglob("EXTERNALLY-MANAGED"):
        marker.unlink()
    return python


def pinned_requirements(payload_dir: Path, temp: Path) -> tuple[str | None, list[str | Path]]:
    """Read the tested versions shipped with the package.

    Returns the tested torch version and the uv options that pin every other
    package and leave out the demo-only dependencies of qwen-asr.
    """
    options: list[str | Path] = []
    torch_version = None
    constraints = next(payload_dir.rglob("constraints.txt"), None)
    if constraints is not None:
        kept = []
        for line in constraints.read_text(encoding="utf-8").splitlines():
            name = line.split("==")[0].strip().lower()
            if name == "torch":
                # Torch comes from the PyTorch index in its own step.
                torch_version = line.split("==")[1].split(";")[0].strip()
                continue
            kept.append(line)
        without_torch = temp / "constraints.txt"
        without_torch.write_text("\n".join(kept) + "\n", encoding="utf-8")
        options += ["--constraints", without_torch]
    excludes = next(payload_dir.rglob("excludes.txt"), None)
    if excludes is not None:
        options += ["--excludes", excludes]
    return torch_version, options


def install_packages(
    uv: Path,
    python: Path,
    wheel: Path,
    runtime: str,
    torch_index: str,
    pins: tuple[str | None, list[str | Path]],
    env: dict[str, str],
) -> None:
    torch_version, options = pins
    step(f"Installing PyTorch ({'NVIDIA GPU' if runtime == 'cuda' else 'CPU'})")
    installed = output([python, "-c", "import importlib.metadata as m; print(m.version('torch'))"])
    reinstall: list[str | Path] = []
    if installed and not installed.endswith(TORCH_LOCAL_TAGS[runtime]):
        print(f"Replacing torch {installed} with the {runtime} build.")
        reinstall = ["--reinstall-package", "torch"]
    base: list[str | Path] = [uv, "pip", "install", "--python", python, "--compile-bytecode", "--index-url", torch_index]
    try:
        run(base + [f"torch=={torch_version}" if torch_version else "torch"] + reinstall, env)
    except InstallError:
        if not torch_version:
            raise
        print(f"torch {torch_version} is not available for this runtime, so the newest build is used.")
        run(base + ["torch"] + reinstall, env)

    step("Installing Local SRT, speech libraries and ffmpeg")
    run(
        [uv, "pip", "install", "--python", python, "--compile-bytecode", *options, "--reinstall-package", "local-srt", wheel, "hf_xet"],
        env,
    )


def verify(python: Path) -> None:
    step("Checking the installation")
    found = output([python, "-c", "from local_srt.media import find_ffmpeg; print(find_ffmpeg() or '')"])
    if not found:
        raise InstallError("Local SRT was installed, but ffmpeg could not be found.")
    print(f"ffmpeg: {found}")
    if output([python, "-c", "import torch, qwen_asr; print('ok')"]) != "ok":
        raise InstallError("The speech runtime did not import correctly.")
    print("Speech runtime: ok")


def webview2_installed() -> bool:
    import winreg

    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT}"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                version, _ = winreg.QueryValueEx(handle, "pv")
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return True
    return False


def install_webview2(temp: Path) -> None:
    if webview2_installed():
        return
    step("Installing Microsoft Edge WebView2")
    bootstrapper = temp / "MicrosoftEdgeWebview2Setup.exe"
    request = urllib.request.Request(WEBVIEW2_URL, headers={"User-Agent": "LocalSRT-Installer"})
    with urllib.request.urlopen(request, timeout=120) as response, bootstrapper.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    run([bootstrapper, "/silent", "/install"])
    if not webview2_installed():
        raise InstallError("Microsoft Edge WebView2 setup did not register the runtime.")


def write_launcher(root: Path, runtime: str, portable: bool) -> Path:
    step("Creating launcher")
    launcher = root / "LocalSRT.cmd"
    lines = [
        "@echo off",
        'set "LOCAL_SRT_ROOT=%~dp0"',
        f'set "LOCAL_SRT_DEFAULT_DEVICE={runtime}"',
    ]
    if portable:
        lines.append('set "LOCAL_SRT_APP_DATA=%LOCAL_SRT_ROOT%data"')
    lines.append(f'start "Local SRT" "%LOCAL_SRT_ROOT%{DESKTOP_EXE}"')
    launcher.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    return launcher


def create_shortcuts(launcher: Path, root: Path, desktop: bool) -> None:
    step("Creating shortcuts")
    start_menu = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Local SRT"
    start_menu.mkdir(parents=True, exist_ok=True)
    targets = [start_menu / "Local SRT.lnk"]
    script = [
        "$shell = New-Object -ComObject WScript.Shell",
        "$targets = @($env:LOCALSRT_LINK)",
    ]
    if desktop:
        script.append("$targets += Join-Path ([Environment]::GetFolderPath('Desktop')) 'Local SRT.lnk'")
    script += [
        "foreach ($path in $targets) {",
        "  $link = $shell.CreateShortcut($path)",
        "  $link.TargetPath = $env:LOCALSRT_TARGET",
        "  $link.WorkingDirectory = $env:LOCALSRT_ROOT",
        "  $link.Save()",
        "}",
    ]
    env = dict(os.environ, LOCALSRT_LINK=str(targets[0]), LOCALSRT_TARGET=str(launcher), LOCALSRT_ROOT=str(root))
    run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "\n".join(script)], env)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install the Local SRT speech runtime.")
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument("--cpu", dest="runtime", action="store_const", const="cpu")
    runtime.add_argument("--cuda", dest="runtime", action="store_const", const="cuda")
    parser.set_defaults(runtime="ask")
    parser.add_argument("--portable", action="store_true", help="Keep everything, including models, in one folder.")
    parser.add_argument("--install-root", type=Path, help="Where to install (default: per-user folder, or this folder with --portable).")
    parser.add_argument("--payload", type=Path, help="LocalSRT-source.zip or a folder with the worker wheel.")
    parser.add_argument("--no-desktop-shortcut", action="store_true")
    parser.add_argument("--uv", help="Path to uv (default: the uv running this script, or the one next to it).")
    parser.add_argument("--torch-index-url", help="Override the PyTorch package index.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if IS_WINDOWS and sys.maxsize <= 2**32:
        raise InstallError("Local SRT requires 64-bit Windows.")
    uv = find_uv(args.uv)
    runtime = choose_runtime(args.runtime)
    root = (args.install_root or default_install_root(args.portable)).resolve()
    payload = args.payload or Path(__file__).resolve().parent / "LocalSRT-source.zip"
    torch_index = args.torch_index_url or TORCH_INDEXES[runtime]

    env = dict(os.environ, UV_NO_CONFIG="1", UV_PYTHON_PREFERENCE="only-managed")
    env.pop("VIRTUAL_ENV", None)

    print("Local SRT will be installed to:")
    print(f"  {root}")
    print(f"Runtime choice: {runtime}")
    if args.portable:
        print("Portable mode: app data and speech models will stay inside this folder.")
    root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="LocalSRT-Setup-") as temp_name:
        temp = Path(temp_name)
        payload_dir = unpack_payload(payload, temp)
        wheel = find_wheel(payload_dir)

        step("Preparing Python")
        if args.portable:
            python = prepare_portable_python(uv, root, temp, env)
            remove_tree(root / ".venv")
        else:
            python = prepare_venv(uv, root, env)
        install_packages(uv, python, wheel, runtime, torch_index, pinned_requirements(payload_dir, temp), env)
        verify(python)

        # Older installers kept an editable copy of the source and a separate
        # ffmpeg download here; both now live inside the Python environment.
        remove_tree(root / "app")

        if IS_WINDOWS:
            desktop_exe = next(payload_dir.rglob(DESKTOP_EXE), None)
            if desktop_exe is None:
                raise InstallError("The app executable is missing. Download the complete Windows installer from GitHub Releases.")
            shutil.copy2(desktop_exe, root / DESKTOP_EXE)
            install_webview2(temp)
            launcher = write_launcher(root, runtime, args.portable)
            if not args.portable:
                create_shortcuts(launcher, root, not args.no_desktop_shortcut)

    step("Done")
    if IS_WINDOWS and args.portable:
        print("Open Local SRT by running:")
        print(f"  {root / 'LocalSRT.cmd'}")
    elif IS_WINDOWS:
        print("Open Local SRT from the Desktop shortcut or the Start menu.")
    else:
        print("Point the desktop app at this Python with LOCAL_SRT_PYTHON:")
        print(f"  {python}")
    print("The speech models will download the first time you transcribe a file.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (InstallError, OSError, zipfile.BadZipFile) as exc:
        print(f"\nLocal SRT setup failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nLocal SRT setup was cancelled.", file=sys.stderr)
        sys.exit(1)
