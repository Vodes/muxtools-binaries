from muxtools_binaries.build import BuildContext
from muxtools_binaries.recipes import recipe_options
from muxtools_binaries.updates import source_update as discover_update
from muxtools_binaries.x265 import X265Options as Options
from muxtools_binaries.x265 import build_x265
from muxtools_binaries.x265 import x265_checks as checks


def build(ctx: BuildContext) -> None:
    options = recipe_options(ctx.package, ctx.target, Options)
    build_x265(ctx, options)


__all__ = ["Options", "build", "checks", "discover_update"]
