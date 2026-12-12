"""Build the Windows x64 portable ZIP from the compiled Electron desktop app."""

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
from pathlib import Path
import platform
import shutil
import struct
import tempfile
from urllib.request import urlopen
import zipfile


DESKTOP = Path(__file__).resolve().parents[1]
PYTHON_URL = "https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip"
PYTHON_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
KEEP_ELECTRON_LOCALES = frozenset({"en-US.pak", "zh-CN.pak"})

# Full upstream license texts for npm dependencies whose published tarball omits a LICENSE file.
FALLBACK_PACKAGE_LICENSES: dict[str, str] = {
    "reicon-react": """MIT License

Copyright (c) 2025 REICON

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
""",
}


def write_zip_max_compression(source_dir: Path, archive_path: Path) -> None:
    """Create a standard Windows-compatible ZIP using maximum DEFLATE compression (level 9)."""
    base_root = source_dir.parent
    with zipfile.ZipFile(
        archive_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as zf:
        for file_path in sorted(source_dir.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, arcname=file_path.relative_to(base_root).as_posix())


def unpack_python(archive: Path, destination: Path) -> None:
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != PYTHON_SHA256:
        raise SystemExit("The Windows Python archive failed SHA-256 verification.")
    with zipfile.ZipFile(archive) as source:
        source.extractall(destination)


def apply_exe_icon(exe_path: Path, ico_path: Path) -> None:
    """Embed multi-resolution ICO into Windows PE executable resources (RT_GROUP_ICON / RT_ICON)."""
    raw = ico_path.read_bytes()
    if len(raw) < 6:
        raise ValueError(f"Invalid ICO file: {ico_path}")
    reserved, icon_type, count = struct.unpack_from("<HHH", raw, 0)
    if reserved != 0 or icon_type != 1 or count < 1:
        raise ValueError(f"Unsupported ICO header in {ico_path}")

    entries: list[tuple[int, int, int, int, int, int, bytes]] = []
    offset = 6
    for _ in range(count):
        bw, bh, cc, bres, planes, bit_count, img_size, img_offset = struct.unpack_from("<BBBBHHII", raw, offset)
        offset += 16
        img_bytes = raw[img_offset : img_offset + img_size]
        if len(img_bytes) != img_size:
            raise ValueError(f"Truncated ICO image entry in {ico_path}")
        entries.append((bw, bh, cc, bres, planes, bit_count, img_bytes))

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
    k32.BeginUpdateResourceW.restype = wintypes.HANDLE
    k32.UpdateResourceW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.WORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.UpdateResourceW.restype = wintypes.BOOL
    k32.EndUpdateResourceW.argtypes = [wintypes.HANDLE, wintypes.BOOL]
    k32.EndUpdateResourceW.restype = wintypes.BOOL

    handle = k32.BeginUpdateResourceW(str(exe_path), False)
    if not handle:
        raise OSError(ctypes.get_last_error(), f"BeginUpdateResourceW failed for {exe_path}")

    rt_icon = ctypes.c_void_p(3)
    rt_group_icon = ctypes.c_void_p(14)
    lang_en_us = 1033

    try:
        keep_buffers: list[object] = []
        grp_buf = bytearray(struct.pack("<HHH", 0, 1, len(entries)))
        for idx, (bw, bh, cc, bres, planes, bit_count, img_bytes) in enumerate(entries, start=1):
            img_buf = (ctypes.c_ubyte * len(img_bytes)).from_buffer_copy(img_bytes)
            keep_buffers.append(img_buf)
            ok = k32.UpdateResourceW(
                handle,
                rt_icon,
                ctypes.c_void_p(idx),
                lang_en_us,
                ctypes.cast(img_buf, ctypes.c_void_p),
                len(img_bytes),
            )
            if not ok:
                raise OSError(ctypes.get_last_error(), f"UpdateResourceW(RT_ICON #{idx}) failed")
            grp_buf.extend(
                struct.pack("<BBBBHHIH", bw, bh, cc, bres, planes, bit_count, len(img_bytes), idx)
            )

        grp_raw = bytes(grp_buf)
        grp_c = (ctypes.c_ubyte * len(grp_raw)).from_buffer_copy(grp_raw)
        keep_buffers.append(grp_c)
        ok = k32.UpdateResourceW(
            handle,
            rt_group_icon,
            ctypes.c_void_p(1),
            lang_en_us,
            ctypes.cast(grp_c, ctypes.c_void_p),
            len(grp_raw),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "UpdateResourceW(RT_GROUP_ICON #1) failed")
        if not k32.EndUpdateResourceW(handle, False):
            raise OSError(ctypes.get_last_error(), f"EndUpdateResourceW failed for {exe_path}")
        handle = None
    finally:
        if handle:
            k32.EndUpdateResourceW(handle, True)


def stage_desktop(destination: Path, manifest: dict) -> None:
    modules = DESKTOP / "node_modules"
    shutil.copytree(
        modules / "electron" / "dist", destination, ignore=shutil.ignore_patterns("default_app.asar")
    )
    locales_dir = destination / "locales"
    if locales_dir.is_dir():
        for pak in locales_dir.iterdir():
            if pak.is_file() and pak.name not in KEEP_ELECTRON_LOCALES:
                pak.unlink()
    nice_exe = destination / "Nice.exe"
    (destination / "electron.exe").rename(nice_exe)
    ico_path = DESKTOP / "build" / "icon.ico"
    if ico_path.is_file():
        apply_exe_icon(nice_exe, ico_path)

    app = destination / "resources" / "app"
    app.mkdir()
    app_manifest = {key: manifest[key] for key in ("name", "version", "main")}
    (app / "package.json").write_text(json.dumps(app_manifest, indent=2) + "\n", encoding="utf-8")
    shutil.copytree(DESKTOP / "dist", app / "dist")
    if ico_path.is_file():
        (app / "build").mkdir()
        shutil.copyfile(ico_path, app / "build" / "icon.ico")
    for directory in ("electron", "src/shared"):
        shutil.copytree(DESKTOP / "dist-electron" / directory, app / "dist-electron" / directory)

    licenses = destination / "resources" / "licenses"
    licenses.mkdir()
    for package in (
        "@fontsource-variable/geist",
        "@fontsource-variable/geist-mono",
        "markdown-to-jsx",
        "reicon-react",
        "react",
        "react-dom",
        "scheduler",
    ):
        pkg_dir = modules / Path(*package.split("/"))
        target_name = package.replace("@", "").replace("/", "-") + ".txt"
        license_file = pkg_dir / "LICENSE"
        if license_file.is_file():
            shutil.copyfile(license_file, licenses / target_name)
        elif package in FALLBACK_PACKAGE_LICENSES:
            pkg_meta = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
            header = (
                f"{pkg_meta.get('name', package)} {pkg_meta.get('version', '')}\n"
                f"Source: https://github.com/dqev/reicon/blob/main/LICENSE\n\n"
            )
            (licenses / target_name).write_text(
                header + FALLBACK_PACKAGE_LICENSES[package],
                encoding="utf-8",
            )
        else:
            raise SystemExit(f"Missing full license text for bundled dependency `{package}`.")

    shutil.copytree(
        DESKTOP.parent / "nice",
        destination / "resources" / "backend" / "nice",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DESKTOP.parent / "dist")
    parser.add_argument("--python-zip", type=Path, help="Use a local copy of the pinned Python ZIP")
    args = parser.parse_args()
    if platform.system() != "Windows" or platform.machine().upper() != "AMD64":
        raise SystemExit("Build this package with x64 Windows, Node.js, and Python.")

    manifest = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))
    package = f"Nice-{manifest['version']}-Windows-x64"
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nice-package-", dir=output) as temp:
        staging = Path(temp)
        destination = staging / package
        python_zip = args.python_zip
        if python_zip is None:
            python_zip = staging / "python-embed.zip"
            with urlopen(PYTHON_URL, timeout=30) as response, python_zip.open("wb") as target:
                shutil.copyfileobj(response, target)
        stage_desktop(destination, manifest)
        unpack_python(python_zip, destination / "resources" / "backend" / "python")
        archive = staging / f"{package}.zip"
        write_zip_max_compression(destination, archive)
        final = output / archive.name
        archive.replace(final)
    print(final)


if __name__ == "__main__":
    main()
