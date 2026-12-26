"""Compile and check the supported compiler, target, frontend, and LTO combinations."""

import os
import re
import shlex
import shutil
import struct
import tempfile
from pathlib import Path

from muxtools_binaries.build import BuildContext
from muxtools_binaries.checks import reject_static_windows_runtimes
from muxtools_binaries.io import run
from muxtools_binaries.models import Package
from muxtools_binaries.pgo import LP64_TO_LLP64_REMAP, pgo_generate_flags
from muxtools_binaries.targets import TARGETS, TOOLCHAINS
from muxtools_binaries.testing import binary_format, structural


def package_for(target: str, toolchain: str, lto: bool | str) -> Package:
    target_info = TARGETS[target]
    return Package.model_validate(
        dict(
            name="qualify",
            version="1",
            version_code=1,
            type="source-build",
            source=dict(repository="https://example.invalid", tag="1", commit="0" * 40),
            targets={
                target: dict(
                    toolchain=toolchain,
                    lto=lto,
                    extra_ldflags=["-shared-libgcc"] if target_info.os == "linux" else [],
                )
            },
            executables={"hello": []},
        )
    )


def qualify_cmake(ctx: BuildContext, source: Path, output: Path) -> None:
    build = ctx.cmake(f"cmake-{ctx.target}", source, {}, clang_cl=True)
    executable = build / "hello.exe"
    binary_format(executable, ctx.target)
    imports = run(["objdump", "-p", executable], capture=True).stdout
    reject_static_windows_runtimes(re.findall(r"DLL Name: (\S+)", imports), ctx.toolchain.abi, executable.name)
    shutil.copy2(executable, output / f"{ctx.target}-clang-msvc-clang-cl.exe")


def qualify_pgo(ctx: BuildContext, windows_target: str | None, work: Path) -> None:
    pgo_source = work / "pgo.cpp"
    pgo_source.write_text(
        "#include <cstddef>\n#include <cstdint>\n#include <thread>\n"
        "int accumulate(const uint16_t* data, intptr_t stride, uint64_t scale, size_t count) {\n"
        "    int total = 0;\n"
        "    for (size_t i = 0; i < count; ++i) total += int(data[i] + stride + scale);\n"
        "    return total;\n"
        "}\n"
        "int main() {\n"
        "    uint16_t buf[8] = {1, 2, 3, 4, 5, 6, 7, 8};\n"
        "    int result = 0;\n"
        "    std::thread t([&] { result = accumulate(buf, 4, 2, 8); });\n"
        "    t.join();\n"
        "    return result == 0;\n"
        "}\n"
    )

    def compile_cxx(
        build_ctx: BuildContext,
        destination: Path,
        *,
        cxxflags: tuple[str, ...],
        ldflags: tuple[str, ...] = (),
    ) -> None:
        env = build_ctx.build_environment(extra_cxxflags=cxxflags, extra_ldflags=ldflags)
        run(
            [
                env["CXX"],
                *shlex.split(env["CXXFLAGS"]),
                pgo_source,
                "-pthread",
                *shlex.split(env["LDFLAGS"]),
                "-o",
                destination,
            ]
        )

    instrumented = work / f"{ctx.target}-pgo-gen"
    compile_cxx(ctx, instrumented, cxxflags=pgo_generate_flags(ctx), ldflags=("-fprofile-generate",))
    profraw = work / f"{ctx.target}-qualify.profraw"
    run([instrumented], env=dict(os.environ, LLVM_PROFILE_FILE=str(profraw)))
    if not profraw.is_file() or not profraw.stat().st_size:
        raise ValueError(f"PGO instrumented run produced no profile data: {profraw}")
    profdata = work / f"{ctx.target}-qualify.profdata"
    run(["llvm-profdata", "merge", "-o", profdata, profraw])

    strict_use = (
        f"-fprofile-use={profdata}",
        "-Werror=profile-instr-out-of-date",
        "-Werror=profile-instr-unprofiled",
        "-Werror=backend-plugin",
    )
    optimized = work / f"{ctx.target}-pgo-use"
    compile_cxx(ctx, optimized, cxxflags=strict_use)
    run([optimized])

    if windows_target:
        remap = work / "lp64-to-llp64.remap"
        remap.write_text(LP64_TO_LLP64_REMAP)
        win_package = package_for(windows_target, "clang", "thin")
        win_ctx = BuildContext(ctx.root, win_package, windows_target, work, work, 1)
        win_optimized = work / f"{windows_target}-pgo-use.exe"
        compile_cxx(win_ctx, win_optimized, cxxflags=(*strict_use, f"-fprofile-remapping-file={remap}"))
        binary_format(win_optimized, windows_target)


def check_clang_stack_size() -> None:
    min_stack = 8 << 20
    for tool in ("/opt/clang/bin/clang", "/opt/clang/bin/lld"):
        path = Path(tool).resolve()
        with path.open("rb") as handle:
            ehdr = handle.read(64)
            phoff = struct.unpack_from("<Q", ehdr, 32)[0]
            phent, phnum = struct.unpack_from("<HH", ehdr, 54)
            for index in range(phnum):
                handle.seek(phoff + index * phent)
                phdr = handle.read(56)
                if struct.unpack_from("<I", phdr, 0)[0] == 0x6474E551:
                    memsz = struct.unpack_from("<Q", phdr, 40)[0]
                    if memsz < min_stack:
                        raise ValueError(f"{path} PT_GNU_STACK p_memsz {memsz:#x} < {min_stack:#x}")
                    break
            else:
                raise ValueError(f"PT_GNU_STACK not found in {path}")


def main() -> None:
    check_clang_stack_size()
    root = Path.cwd()
    output = root / "dist/qualification"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        c_source = work / "hello.c"
        c_source.write_text('#include <stdio.h>\nint main(void){ puts("ok"); return 0; }\n')
        cxx_source = work / "hello.cpp"
        cxx_source.write_text(
            "#include <iostream>\n#include <thread>\n#if defined(__x86_64__) || defined(_M_X64)\n"
            "#include <immintrin.h>\n#endif\n#ifdef _WIN32\n#include <windows.h>\n#endif\n"
            'int main(){ std::thread t([]{}); t.join(); std::cout << "ok\\n"; }\n'
        )
        cmake_source = work / "cmake-source"
        cmake_source.mkdir()
        (cmake_source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.20)\n"
            "project(qualification LANGUAGES C CXX)\n"
            "add_library(c_qualification STATIC ../hello.c)\n"
            "add_executable(hello ../hello.cpp)\n"
        )
        builder = os.environ["MUXTOOLS_BUILDER_ID"]
        targets = [name for name, target in TARGETS.items() if target.builder == builder]
        for target in targets:
            target_info = TARGETS[target]
            target_output = output / target
            target_output.mkdir(parents=True, exist_ok=True)
            for toolchain_name, toolchain in TOOLCHAINS[target].items():
                if toolchain.clang:
                    version = run([toolchain.cc, "--version"], capture=True).stdout.splitlines()[0]
                    if not re.search(r"\b(?:clang )?version 23\.", version):
                        raise ValueError(f"Clang toolchain is not LLVM 23: {version}")
                lto_modes: tuple[bool | str, ...] = (False, "full", "thin") if toolchain.clang else (False, "full")
                for lto in lto_modes:
                    package = package_for(target, toolchain_name, lto)
                    ctx = BuildContext(root, package, target, work, work, 1)
                    env = ctx.build_environment()
                    stem = f"{target}-{toolchain_name}-{lto}"
                    c_output = target_output / f"{stem}-c{target_info.executable_suffix}"
                    cxx_output = target_output / f"{stem}-cxx{target_info.executable_suffix}"
                    run(
                        [
                            env["CC"],
                            *shlex.split(env["CFLAGS"]),
                            c_source,
                            *shlex.split(env["LDFLAGS"]),
                            "-o",
                            c_output,
                        ]
                    )
                    thread_flags = [] if toolchain.abi == "msvc" else ["-pthread"]
                    run(
                        [
                            env["CXX"],
                            *shlex.split(env["CXXFLAGS"]),
                            cxx_source,
                            *thread_flags,
                            *shlex.split(env["LDFLAGS"]),
                            "-o",
                            cxx_output,
                        ]
                    )
                    for executable in (c_output, cxx_output):
                        binary_format(executable, target)
                        if target_info.os == "linux":
                            run([executable])
                        else:
                            imports = run(["objdump", "-p", executable], capture=True).stdout
                            reject_static_windows_runtimes(
                                re.findall(r"DLL Name: (\S+)", imports), toolchain.abi, executable.name
                            )
                    for tier in target_info.cpu_flags:
                        ctx.tier = tier
                        flags = ctx.build_environment()
                        run(
                            [
                                flags["CC"],
                                *shlex.split(flags["CFLAGS"]),
                                "-x",
                                "c",
                                "-c",
                                "/dev/null",
                                "-o",
                                work / "empty.o",
                            ]
                        )
                if target_info.os == "windows" and toolchain_name == "clang-msvc":
                    package = package_for(target, toolchain_name, "thin")
                    ctx = BuildContext(root, package, target, work, work, 1)
                    qualify_cmake(ctx, cmake_source, target_output)
                if target_info.os == "linux" and toolchain_name == "clang":
                    package = package_for(target, toolchain_name, "thin")
                    ctx = BuildContext(root, package, target, work, work, 1)
                    windows_target = next(
                        (candidate for candidate in targets if TARGETS[candidate].os == "windows"), None
                    )
                    qualify_pgo(ctx, windows_target, work)
    for target in targets:
        target_info = TARGETS[target]
        structural(
            output / target,
            dict(
                name="qualify",
                target=target,
                binaries={"hello": {"baseline": f"{target}-clang-thin-cxx{target_info.executable_suffix}"}},
                runtime={"requirements": ["libgcc_s.so.1"] if target_info.os == "linux" else []},
            ),
        )
    version_tools = ["gcc", "clang", "llvm-profdata", "ld", "ld.lld", "cmake", "ninja", "meson"]
    if builder == "manylinux-x86_64":
        version_tools += ["nasm", "yasm", "gperf", "x86_64-w64-mingw32-gcc"]
    version_tools += ["/opt/llvm-mingw/bin/clang", "/opt/xwin-tools/xwin"]
    (output / "tool-versions.txt").write_text(
        "\n".join(run([tool, "--version"], capture=True).stdout.splitlines()[0] for tool in version_tools)
    )


if __name__ == "__main__":
    main()
