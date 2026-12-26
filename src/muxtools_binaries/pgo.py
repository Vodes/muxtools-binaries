"""Shared Clang PGO helpers for video encoder recipes."""

import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import av

from .build import BuildContext
from .io import download, run
from .models import TIERS, Package
from .targets import BUILDERS, target_spec, toolchain_spec
from .testing import cpu_state, supports

LP64_TO_LLP64_REMAP = "type l x\ntype m y\n"


@dataclass(frozen=True)
class TrainingCase:
    name: str
    args: tuple[str, ...]
    weight: int


def select_training_tier(package: Package, target: str) -> str:
    levels = package.targets[target].cpu_levels
    if len(levels) == 1:
        return levels[0]
    features = cpu_state()
    best = levels[0]
    for tier in TIERS:
        if tier in levels and (tier == "baseline" or supports(tier, features)):
            best = tier
    return best


def llvm_profdata_command(target: str) -> list[str]:
    if target_spec(target).os == "macos" and shutil.which("xcrun"):
        return ["xcrun", "llvm-profdata"]
    if found := shutil.which("llvm-profdata"):
        return [found]
    raise FileNotFoundError("llvm-profdata was not found in the build environment")


def decode_clip_to_y4m(source: Path, destination: Path) -> Path:
    """Decode a video clip to 10-bit 4:2:0 YUV4MPEG2 (.y4m) using PyAV."""
    with av.open(str(source)) as container:
        if not container.streams.video:
            raise ValueError(f"Training clip contained no video streams: {source}")
        stream = container.streams.video[0]
        rate = stream.average_rate or stream.guessed_rate
        fps_num = rate.numerator if rate else 24
        fps_den = rate.denominator if rate else 1
        dimensions: tuple[int, int] | None = None
        frames = 0
        with destination.open("wb") as output:
            for frame in container.decode(stream):
                if frame.format.name != "yuv420p10le":
                    frame = frame.reformat(format="yuv420p10le")
                frame_size = (frame.width, frame.height)
                if dimensions is None:
                    dimensions = frame_size
                    header = (
                        f"YUV4MPEG2 W{frame.width} H{frame.height} F{fps_num}:{fps_den} Ip A1:1 C420p10 XYSCSS=420P10\n"
                    )
                    output.write(header.encode("ascii"))
                elif frame_size != dimensions:
                    raise ValueError(f"Training clip dimensions changed mid-stream: {dimensions} -> {frame_size}")
                output.write(b"FRAME\n")
                for plane in frame.planes:
                    row_bytes = plane.width * 2
                    raw = memoryview(plane)
                    if plane.line_size == row_bytes:
                        output.write(raw)
                    else:
                        for row in range(plane.height):
                            start = row * plane.line_size
                            output.write(raw[start : start + row_bytes])
                frames += 1
    if frames == 0:
        raise ValueError(f"Training clip contained no decodable video frames: {source}")
    return destination


def pgo_host_context(ctx: BuildContext, pgo_work: Path) -> BuildContext:
    """Create an isolated host BuildContext for building an instrumented training binary."""
    host_target = BUILDERS[ctx.target_info.builder].host_target
    if host_target not in ctx.package.targets:
        raise ValueError(f"PGO training requires host target {host_target} in {ctx.package.name}")
    host_config = ctx.package.targets[host_target]
    if not toolchain_spec(host_target, host_config.toolchain).clang:
        raise ValueError(f"PGO training requires a Clang host toolchain for {host_target}")
    pgo_stage = pgo_work / "stage"
    pgo_stage.mkdir(parents=True, exist_ok=True)
    return BuildContext(ctx.root, ctx.package, host_target, pgo_work, pgo_stage, ctx.jobs)


def pgo_generate_flags(ctx: BuildContext) -> tuple[str, ...]:
    """Return compiler flags for -fprofile-generate."""
    if ctx.target_info.os == "linux":
        # llvm-mingw's aarch64 llvm-profdata is built without zlib, so emit uncompressed .profraw names.
        return ("-fprofile-generate", "-mllvm", "-enable-name-compression=false")
    return ("-fprofile-generate",)


def pgo_use_flags(ctx: BuildContext, profdata: Path, work_dir: Path) -> tuple[str, ...]:
    """Return compiler flags for -fprofile-use, adding LP64->LLP64 remapping for Linux-to-Windows cross PGO."""
    flags = [f"-fprofile-use={profdata}", "-Wno-profile-instr-unprofiled", "-Wno-profile-instr-out-of-date"]
    host_target = BUILDERS[ctx.target_info.builder].host_target
    if ctx.target_info.os == "windows" and target_spec(host_target).os == "linux":
        remap = work_dir / "lp64-to-llp64.remap"
        remap.parent.mkdir(parents=True, exist_ok=True)
        remap.write_text(LP64_TO_LLP64_REMAP)
        flags.append(f"-fprofile-remapping-file={remap}")
    return tuple(flags)


def collect_y4m_profile(
    ctx: BuildContext,
    host_target: str,
    *,
    clip_url: str,
    clip_sha256: str,
    cases: Sequence[TrainingCase],
    command_for: Callable[[Path, TrainingCase], Sequence[str | Path]],
    work_dir: Path,
) -> Path:
    """Decode the pinned training clip to Y4M, run all weighted cases, and merge into a .profdata file."""
    clip_archive = download(clip_url, clip_sha256, ctx.cache)
    training_y4m = work_dir / "training.y4m"
    profraw_dir = work_dir / "profraw"
    weighted_inputs: list[str] = []
    try:
        decode_clip_to_y4m(clip_archive, training_y4m)
        for case in cases:
            case_dir = profraw_dir / case.name
            case_dir.mkdir(parents=True, exist_ok=True)
            pattern = str(case_dir / "%p-%m.profraw")
            run(command_for(training_y4m, case), env=dict(os.environ, LLVM_PROFILE_FILE=pattern))
            matches = sorted(case_dir.glob("*.profraw"))
            if not matches:
                raise RuntimeError(f"Instrumented training run produced no .profraw files for {case.name}")
            for match in matches:
                weighted_inputs.append(f"--weighted-input={case.weight},{match}")
    finally:
        training_y4m.unlink(missing_ok=True)

    profdata = work_dir / "profile.profdata"
    profdata_tool = llvm_profdata_command(host_target)
    run([*profdata_tool, "merge", "-o", profdata, *weighted_inputs])
    run([*profdata_tool, "show", "--topn=5", profdata])
    return profdata
