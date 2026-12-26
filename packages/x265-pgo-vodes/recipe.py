import os
from typing import Self

from pydantic import Field, model_validator

from muxtools_binaries.build import BuildContext
from muxtools_binaries.checks import CheckSuite
from muxtools_binaries.models import Model, Package
from muxtools_binaries.pgo import (
    TrainingCase,
    collect_y4m_profile,
    pgo_generate_flags,
    pgo_host_context,
    pgo_use_flags,
    select_training_tier,
)
from muxtools_binaries.recipes import recipe_options
from muxtools_binaries.updates import source_update as discover_update
from muxtools_binaries.x265 import X265Options, build_x265, x265_checks

# Matches vsmuxtools.video.settings.settings_builder_x265() defaults (10-bit, MCSTF off).
MUXTOOLS_X265_BASE_ARGS: tuple[str, ...] = (
    "--preset",
    "slower",
    "--crf",
    "14.0",
    "--bframes",
    "16",
    "--ref",
    "4",
    "--rc-lookahead",
    "60",
    "--subme",
    "5",
    "--me",
    "3",
    "--aq-mode",
    "3",
    "--aq-strength",
    "0.75",
    "--qcomp",
    "0.75",
    "--cbqpoffs",
    "-2",
    "--crqpoffs",
    "-2",
    "--rd",
    "4",
    "--psy-rd",
    "2.0",
    "--psy-rdoq",
    "2.0",
    "--tu-intra-depth",
    "2",
    "--tu-inter-depth",
    "2",
    "--rect",
    "--no-amp",
    "--b-intra",
    "--weightb",
    "--no-cutree",
    "--no-mcstf",
    "--rskip",
    "0",
    "--deblock=-2:-2",
    "--no-sao",
    "--no-sao-non-deblock",
    "--no-strong-intra-smoothing",
    "--output-depth",
    "10",
)

# 50/50 tskip split and 70/30 closed/open GOP split. Short keyint on open-gop ensures a CRA boundary on the 33-frame clip.
TRAINING_CASES: tuple[TrainingCase, ...] = (
    TrainingCase("no-tskip-closed-gop", ("--no-tskip", "--no-open-gop"), weight=35),
    TrainingCase("tskip-closed-gop", ("--tskip", "--no-open-gop"), weight=35),
    TrainingCase("no-tskip-open-gop", ("--no-tskip", "--open-gop", "--keyint", "16", "--min-keyint", "8"), weight=15),
    TrainingCase("tskip-open-gop", ("--tskip", "--open-gop", "--keyint", "16", "--min-keyint", "8"), weight=15),
)


class PgoOptions(Model):
    clip_url: str = Field(pattern=r"^https://")
    clip_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Options(X265Options):
    pgo: PgoOptions

    @model_validator(mode="after")
    def requires_ten_bit(self) -> Self:
        if 10 not in self.bit_depths:
            raise ValueError("x265-pgo-vodes requires 10-bit in bit_depths for PGO training")
        return self


def build(ctx: BuildContext) -> None:
    if not ctx.toolchain.clang:
        raise ValueError("x265-pgo-vodes requires a Clang toolchain for LLVM PGO")
    if ctx.package.source is None:
        raise ValueError("x265-pgo-vodes requires a source pin")
    options = recipe_options(ctx.package, ctx.target, Options)

    # Share one source checkout across training and all tiers so internal-linkage PGO keys match.
    ctx.tier = "baseline"
    source = ctx.source("x265", ctx.package.source)

    pgo_work = ctx.work / "pgo"
    host_ctx = pgo_host_context(ctx, pgo_work)
    tier = select_training_tier(ctx.package, host_ctx.target)
    # Training encodes 10-bit only; skipping 12-bit preserves the x265_10bit C++ namespace while cutting build time.
    training_options = (
        options.model_copy(update={"bit_depths": [d for d in options.bit_depths if d != 12]})
        if 12 in options.bit_depths
        else options
    )
    gen_flags = pgo_generate_flags(host_ctx)
    instrumented = build_x265(
        host_ctx,
        training_options,
        tiers=(tier,),
        source=source,
        extra_cflags=gen_flags,
        extra_cxxflags=gen_flags,
        extra_ldflags=("-fprofile-generate",),
    )[tier]
    profdata = collect_y4m_profile(
        ctx,
        host_ctx.target,
        clip_url=options.pgo.clip_url,
        clip_sha256=options.pgo.clip_sha256,
        cases=TRAINING_CASES,
        command_for=lambda y4m, case: [
            instrumented,
            "--y4m",
            "--input",
            y4m,
            *MUXTOOLS_X265_BASE_ARGS,
            *case.args,
            "-o",
            os.devnull,
        ],
        work_dir=pgo_work,
    )
    compile_flags = pgo_use_flags(ctx, profdata, pgo_work)
    build_x265(
        ctx,
        options,
        source=source,
        extra_cflags=compile_flags,
        extra_cxxflags=compile_flags,
    )


def checks(package: Package, target: str) -> CheckSuite:
    return x265_checks(package, target, Options)


__all__ = ["Options", "build", "checks", "discover_update"]
