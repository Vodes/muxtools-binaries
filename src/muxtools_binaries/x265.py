"""Shared multilib build and check helpers for x265 packages."""

from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Self

from pydantic import model_validator

from .build import BuildContext
from .checks import CheckSuite, VideoCheck, default_checks
from .models import Model, Package
from .recipes import recipe_options


class X265Options(Model):
    bit_depths: list[Literal[8, 10, 12]]
    cmake: dict[str, str | bool | int]

    @model_validator(mode="after")
    def multilib(self) -> Self:
        if 8 not in self.bit_depths or len(set(self.bit_depths)) != len(self.bit_depths):
            raise ValueError("x265 needs an 8-bit CLI and unique bit depths")
        reserved = {
            "HIGH_BIT_DEPTH",
            "MAIN12",
            "EXPORT_C_API",
            "ENABLE_CLI",
            "LINKED_10BIT",
            "LINKED_12BIT",
            "EXTRA_LIB",
        }
        if reserved & self.cmake.keys():
            raise ValueError("Configure x265 bit_depths instead of overriding multilib wiring")
        return self


def multilib_definitions(depth: int, libraries: dict[int, Path]) -> dict[str, str | bool | int]:
    definitions: dict[str, str | bool | int] = dict(
        HIGH_BIT_DEPTH=depth > 8,
        MAIN12=depth == 12,
        EXPORT_C_API=depth == 8,
        ENABLE_CLI=depth == 8,
    )
    if depth == 8:
        definitions.update(
            LINKED_10BIT=10 in libraries,
            LINKED_12BIT=12 in libraries,
            EXTRA_LIB=";".join(map(str, libraries.values())),
        )
    return definitions


def build_x265(
    ctx: BuildContext,
    options: X265Options,
    *,
    tiers: Sequence[str] | None = None,
    source: Path | None = None,
    extra_cflags: Sequence[str] = (),
    extra_cxxflags: Sequence[str] = (),
    extra_ldflags: Sequence[str] = (),
) -> dict[str, Path]:
    if source is None and ctx.package.source is None:
        raise ValueError("x265 requires a source pin")
    outputs: dict[str, Path] = {}
    for tier in tiers or ctx.config.cpu_levels:
        ctx.tier = tier
        if source is not None:
            cmake_source = source / "source"
        else:
            assert ctx.package.source is not None
            cmake_source = ctx.source("x265", ctx.package.source) / "source"
        libraries: dict[int, Path] = {}
        for depth in sorted(options.bit_depths, reverse=True):
            result = ctx.cmake(
                f"x265-{depth}",
                cmake_source,
                options.cmake | multilib_definitions(depth, libraries),
                extra_cflags=extra_cflags,
                extra_cxxflags=extra_cxxflags,
                extra_ldflags=extra_ldflags,
            )
            if depth == 8:
                binary = result / ("x265" + ctx.target_info.executable_suffix)
                ctx.stage_binary(binary, "x265")
                outputs[tier] = binary
            else:
                libraries[depth] = result / "libx265.a"
    return outputs


def x265_checks(package: Package, target: str, schema: type[X265Options] = X265Options) -> CheckSuite:
    options = recipe_options(package, target, schema)
    suite = default_checks(package)
    suite.functional = [
        VideoCheck(
            command="x265",
            suffix="hevc",
            bit_depth=depth,
            args=[
                "--input",
                "{source}",
                "--input-res",
                "{width}x{height}",
                "--fps",
                "24",
                "--input-depth",
                "{bit_depth}",
                "--output-depth",
                "{bit_depth}",
                "--frames",
                "1",
                "--preset",
                "ultrafast",
                "-o",
                "{output}",
            ],
        )
        for depth in options.bit_depths
    ]
    return suite
