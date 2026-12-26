"""Install checksum-pinned cross toolchains and Clang PGO runtime into the builder image."""

import hashlib
import json
import platform
import shutil
import subprocess
import tarfile
import time
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

LOCK_PATH = Path("/opt/builder/lock.toml")
WORK = Path("/tmp/windows-toolchains")


def download(url: str, digest: str, name: str) -> Path:
    destination = WORK / name
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(url, timeout=180) as response, destination.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            break
        except OSError as error:
            last_error = error
            destination.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2 * attempt)
    else:
        assert last_error is not None
        raise last_error
    with destination.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest:
        raise ValueError(f"Toolchain hash mismatch for {url}: {actual}")
    return destination


def unpack(archive: Path, destination: Path) -> Path:
    destination.mkdir()
    with tarfile.open(archive) as source:
        source.extractall(destination, filter="data")
    children = list(destination.iterdir())
    if len(children) != 1:
        raise ValueError(f"Expected one top-level archive entry in {archive.name}")
    return children[0]


def install_llvm_mingw(config: dict[str, Any], host: dict[str, str]) -> None:
    archive = download(host["url"], host["sha256"], "llvm-mingw.tar.xz")
    source = unpack(archive, WORK / "llvm-mingw")
    shutil.move(source, "/opt/llvm-mingw")
    Path("/opt/llvm-mingw/bin/clang-cl").symlink_to("clang")
    Path("/opt/clang/bin/llvm-profdata").symlink_to("/opt/llvm-mingw/bin/llvm-profdata")
    windows_header = Path("/opt/llvm-mingw/generic-w64-mingw32/include/Windows.h")
    windows_header.symlink_to("windows.h")
    if config["version"] not in host["url"]:
        raise ValueError("The llvm-mingw archive URL does not match its locked version")


def install_llvm_profile(config: dict[str, Any], host_arch: str) -> None:
    if config["version"] not in config["url"]:
        raise ValueError("The llvm-project archive URL does not match its locked version")
    archive = download(config["url"], config["sha256"], "llvm-project.src.tar.xz")
    prefix = f"llvm-project-{config['version']}.src"
    source_root = WORK / "llvm-project"
    source_root.mkdir()
    subprocess.run(
        [
            "tar",
            "-xf",
            archive,
            "-C",
            source_root,
            f"{prefix}/cmake",
            f"{prefix}/compiler-rt",
            f"{prefix}/llvm/cmake",
            f"{prefix}/llvm/include/llvm/ProfileData",
            f"{prefix}/third-party",
        ],
        check=True,
    )
    target_triple = f"{'aarch64' if host_arch == 'arm64' else 'x86_64'}-unknown-linux-gnu"
    llvm_src = source_root / prefix / "llvm"
    build_dir = WORK / "compiler-rt-profile"
    subprocess.run(
        [
            "cmake",
            "-G",
            "Ninja",
            "-S",
            source_root / prefix / "compiler-rt",
            "-B",
            build_dir,
            "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_C_COMPILER=/opt/clang/bin/clang",
            "-DCMAKE_CXX_COMPILER=/opt/clang/bin/clang++",
            "-DCMAKE_AR=/opt/clang/bin/llvm-ar",
            "-DCMAKE_RANLIB=/opt/clang/bin/llvm-ranlib",
            "-DCMAKE_C_FLAGS=--gcc-toolchain=/opt/rh/gcc-toolset-16/root/usr",
            "-DCMAKE_CXX_FLAGS=--gcc-toolchain=/opt/rh/gcc-toolset-16/root/usr",
            f"-DLLVM_MAIN_SRC_DIR={llvm_src}",
            f"-DLLVM_CMAKE_DIR={llvm_src / 'cmake' / 'modules'}",
            "-DCOMPILER_RT_STANDALONE_BUILD=ON",
            "-DCOMPILER_RT_DEFAULT_TARGET_ONLY=ON",
            "-DCOMPILER_RT_BUILD_BUILTINS=OFF",
            "-DCOMPILER_RT_BUILD_SANITIZERS=OFF",
            "-DCOMPILER_RT_BUILD_XRAY=OFF",
            "-DCOMPILER_RT_BUILD_LIBFUZZER=OFF",
            "-DCOMPILER_RT_BUILD_MEMPROF=OFF",
            "-DCOMPILER_RT_BUILD_ORC=OFF",
            "-DCOMPILER_RT_BUILD_CTX_PROFILE=OFF",
            "-DCOMPILER_RT_BUILD_GWP_ASAN=OFF",
            "-DCOMPILER_RT_BUILD_PROFILE=ON",
            "-DCOMPILER_RT_INCLUDE_TESTS=OFF",
            "-DLLVM_ENABLE_PER_TARGET_RUNTIME_DIR=ON",
            f"-DCMAKE_C_COMPILER_TARGET={target_triple}",
            f"-DCMAKE_CXX_COMPILER_TARGET={target_triple}",
        ],
        check=True,
    )
    subprocess.run(["cmake", "--build", build_dir, "--target", "profile", "--parallel"], check=True)
    matches = sorted(build_dir.rglob("libclang_rt.profile*.a"))
    if len(matches) != 1:
        raise ValueError(f"Expected one built libclang_rt.profile archive, found {matches}")
    resource_dir = Path(
        subprocess.run(
            ["/opt/clang/bin/clang", "-print-resource-dir"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    clang_major = config["version"].split(".", 1)[0]
    if resource_dir.name != clang_major:
        raise ValueError(f"Clang resource dir {resource_dir} does not match llvm-project {config['version']}")
    destination = resource_dir / "lib" / target_triple / "libclang_rt.profile.a"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(matches[0], destination)


def install_xwin(config: dict[str, Any], host: dict[str, str]) -> None:
    archive = download(host["url"], host["sha256"], "xwin.tar.gz")
    source = unpack(archive, WORK / "xwin")
    executable = source if source.is_file() else next(source.rglob("xwin"))
    installed = Path("/opt/xwin-tools/xwin")
    installed.parent.mkdir()
    shutil.copy2(executable, installed)
    installed.chmod(0o755)

    manifest = download(config["manifest_url"], config["manifest_sha256"], "VisualStudio.vsman")
    packages = json.loads(manifest.read_text())["packages"]
    crt_headers = next(
        (package for package in packages if package["id"] == f"Microsoft.VC.{config['crt']}.CRT.Headers.base"),
        None,
    )
    if not crt_headers or crt_headers["version"] != config["toolset"]:
        raise ValueError("The frozen manifest does not contain the locked MSVC toolset")
    cache = WORK / "xwin-cache"
    (cache / "dl").mkdir(parents=True)
    shutil.copy2(manifest, cache / "dl" / f"pkg_manifest_{config['manifest_sha256']}.vsman")
    channel = WORK / "xwin-channel.json"
    channel.write_text(
        json.dumps(
            {
                "channelItems": [
                    {
                        "id": "Microsoft.VisualStudio.Manifests.VisualStudio",
                        "version": "frozen",
                        "type": "Manifest",
                        "payloads": [
                            {
                                "fileName": "VisualStudio.vsman",
                                "sha256": config["manifest_sha256"],
                                "size": manifest.stat().st_size,
                                "url": config["manifest_url"],
                            }
                        ],
                    }
                ]
            }
        )
    )
    shutil.copy2(manifest, "/opt/builder/VisualStudio.vsman")
    shutil.copy2(channel, "/opt/builder/xwin-channel.json")
    subprocess.run(
        [
            installed,
            "--accept-license",
            "--manifest",
            channel,
            "--cache-dir",
            cache,
            "--sdk-version",
            config["sdk"],
            "--crt-version",
            config["crt"],
            "--arch",
            host["xwin_arch"],
            "--http-retry",
            "3",
            "--timeout",
            "180s",
            "splat",
            "--output",
            "/opt/xwin",
            "--use-winsysroot-style",
            "--preserve-ms-arch-notation",
        ],
        check=True,
    )
    expected = (
        Path("/opt/xwin/VC/Tools/MSVC") / config["crt"],
        Path("/opt/xwin/Windows Kits/10/Include") / config["sdk"],
        Path("/opt/xwin/Windows Kits/10/Lib") / config["sdk"],
    )
    if not all(path.is_dir() for path in expected):
        raise ValueError("xwin did not install the locked SDK and MSVC toolset")
    Path("/opt/xwin/WindowsKits").symlink_to("Windows Kits", target_is_directory=True)


def main() -> None:
    lock = tomllib.loads(LOCK_PATH.read_text())
    if lock.get("schema_version") != 3:
        raise ValueError("Unsupported builder lock schema")
    aliases = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}
    try:
        host_arch = aliases[platform.machine().casefold()]
    except KeyError as error:
        raise ValueError(f"Unsupported builder architecture: {platform.machine()}") from error
    WORK.mkdir()
    toolchains = lock["toolchains"]
    llvm_mingw = toolchains["llvm-mingw"]
    install_llvm_mingw(llvm_mingw, llvm_mingw["hosts"][host_arch])
    install_llvm_profile(toolchains["llvm-project"], host_arch)
    xwin = toolchains["xwin"]
    install_xwin(xwin, xwin["hosts"][host_arch])
    shutil.rmtree(WORK)


if __name__ == "__main__":
    main()
