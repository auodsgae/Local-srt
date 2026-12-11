# Local SRT Online Installer

This is the small release package for Local SRT.

For a portable install, unzip this folder where you want Local SRT to live, then run
`Install-LocalSRT-Portable.cmd`. It downloads everything into this same folder and later creates
`LocalSRT.cmd`, which launches the app. App data and speech models stay in the local `data` folder.

For a normal per-user install, run `Install-LocalSRT.cmd`.

Both `.cmd` files only start `install_localsrt.py` with the bundled `uv.exe`, which brings its own Python.
The installer downloads:

- Python 3.12 (managed by uv)
- only the selected PyTorch runtime, CPU or NVIDIA GPU
- the Local SRT worker's Python packages, including ffmpeg (from the `imageio-ffmpeg` package)
- Microsoft Edge WebView2, if it is missing

Downloads are kept in uv's cache, so running the installer again to repair, update or switch between
CPU and GPU only downloads what changed.

Advanced options: `uv.exe run --no-project --python 3.12 install_localsrt.py --help`.

The speech models are not included in the release package. They download later when the app transcribes for the first time.

`uv.exe` is from https://github.com/astral-sh/uv and is licensed under MIT or Apache-2.0 (`uv-LICENSE-*`).
