from pathlib import Path

import av
import numpy as np
import pytest

from muxtools_binaries.build import BuildContext
from muxtools_binaries.models import load_packages
from muxtools_binaries.pgo import TrainingCase, collect_y4m_profile, decode_clip_to_y4m
from muxtools_binaries.recipes import load_recipe, recipe_options

ROOT = Path(__file__).resolve().parents[3]


def test_decode_clip_to_y4m_produces_valid_10bit_yuv4mpeg(tmp_path):
    source = tmp_path / "sample.mkv"
    with av.open(str(source), mode="w") as container:
        stream = container.add_stream("ffv1", rate=24)
        stream.width = 64
        stream.height = 32
        stream.pix_fmt = "yuv420p10le"
        frame = av.VideoFrame.from_ndarray(np.zeros((32, 64, 3), dtype=np.uint8), format="rgb24").reformat(
            format="yuv420p10le"
        )
        for _ in range(2):
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)

    output = decode_clip_to_y4m(source, tmp_path / "out.y4m")
    raw = output.read_bytes()
    header, _, body = raw.partition(b"\n")
    assert header == b"YUV4MPEG2 W64 H32 F24:1 Ip A1:1 C420p10 XYSCSS=420P10"
    frame_bytes = 64 * 32 * 3 // 2 * 2
    assert len(body) == 2 * (len(b"FRAME\n") + frame_bytes)


def test_collect_y4m_profile_isolates_cases_and_merges_weighted_profiles(tmp_path, monkeypatch):
    package = load_packages(ROOT, ["x265-pgo-vodes"])["x265-pgo-vodes"]
    recipe = load_recipe(ROOT, "x265-pgo-vodes")
    options = recipe_options(package, "windows-x86_64", recipe.Options)

    work = tmp_path / "work"
    stage = tmp_path / "stage"
    work.mkdir()
    stage.mkdir()
    ctx = BuildContext(tmp_path, package, "windows-x86_64", work, stage, 2)

    clip = tmp_path / "clip.mkv"
    clip.write_bytes(b"clip")
    monkeypatch.setattr("muxtools_binaries.pgo.download", lambda _url, _sha, _cache: clip)
    monkeypatch.setattr(
        "muxtools_binaries.pgo.decode_clip_to_y4m",
        lambda _src, dst: dst.write_bytes(b"YUV4MPEG2\n") and dst,
    )
    monkeypatch.setattr("muxtools_binaries.pgo.llvm_profdata_command", lambda _tgt: ["llvm-profdata"])

    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        cmd = [str(a) for a in args]
        calls.append(cmd)
        env = kwargs.get("env") or {}
        if "LLVM_PROFILE_FILE" in env:
            profraw = Path(env["LLVM_PROFILE_FILE"].replace("%p-%m", "1-1"))
            profraw.write_bytes(b"raw")

    monkeypatch.setattr("muxtools_binaries.pgo.run", fake_run)

    pgo_work = work / "pgo"
    pgo_work.mkdir()
    cases = (
        TrainingCase("tskip", ("--tskip",), weight=70),
        TrainingCase("tskip-open", ("--tskip", "--open-gop"), weight=30),
    )
    profdata = collect_y4m_profile(
        ctx,
        "linux-x86_64",
        clip_url=options.pgo.clip_url,
        clip_sha256=options.pgo.clip_sha256,
        cases=cases,
        command_for=lambda y4m, case: ["x265", "--input", y4m, *case.args],
        work_dir=pgo_work,
    )

    assert not (pgo_work / "training.y4m").exists()
    assert profdata == pgo_work / "profile.profdata"
    merge_cmd = next(cmd for cmd in calls if cmd[:2] == ["llvm-profdata", "merge"])
    assert merge_cmd[:4] == ["llvm-profdata", "merge", "-o", str(profdata)]
    assert sum(arg.startswith("--weighted-input=70,") for arg in merge_cmd) == 1
    assert sum(arg.startswith("--weighted-input=30,") for arg in merge_cmd) == 1
    assert any("/tskip/" in arg.replace("\\", "/") for arg in merge_cmd)
    assert any("/tskip-open/" in arg.replace("\\", "/") for arg in merge_cmd)


def test_build_shares_source_skips_12bit_training_and_remaps_windows_pgo(tmp_path, monkeypatch):
    package = load_packages(ROOT, ["x265-pgo-vodes"])["x265-pgo-vodes"]
    recipe = load_recipe(ROOT, "x265-pgo-vodes")

    work = tmp_path / "work"
    stage = tmp_path / "stage"
    work.mkdir()
    stage.mkdir()
    ctx = BuildContext(tmp_path, package, "windows-x86_64", work, stage, 1)
    original = (
        list(ctx.config.extra_cflags),
        list(ctx.config.extra_cxxflags),
        list(ctx.config.extra_ldflags),
    )

    shared_source = work / "baseline/sources/x265"
    (shared_source / "source").mkdir(parents=True)
    monkeypatch.setattr(BuildContext, "source", lambda self, name, pin: shared_source)
    monkeypatch.setattr(recipe, "select_training_tier", lambda _pkg, _tgt: "avx2")

    fake_profdata = work / "pgo/profile.profdata"
    monkeypatch.setattr(recipe, "collect_y4m_profile", lambda *args, **kwargs: fake_profdata)

    cmake_calls: list[tuple[str, str, str, Path, tuple[str, ...], tuple[str, ...]]] = []

    def fake_cmake(
        self,
        name,
        source,
        definitions,
        *,
        install=False,
        clang_cl=False,
        extra_cflags=(),
        extra_cxxflags=(),
        extra_ldflags=(),
    ):
        cmake_calls.append((self.target, self.tier, name, source, tuple(extra_cflags), tuple(extra_ldflags)))
        out = self.work / self.tier / name
        out.mkdir(parents=True, exist_ok=True)
        if name == "x265-8":
            (out / ("x265" + self.target_info.executable_suffix)).write_bytes(b"exe")
        else:
            (out / "libx265.a").write_bytes(b"lib")
        return out

    monkeypatch.setattr(BuildContext, "cmake", fake_cmake)
    recipe.build(ctx)

    # Training runs on linux-x86_64 avx2 for [10, 8] only (12-bit skipped) with -fprofile-generate.
    expected_gen = ("-fprofile-generate", "-mllvm", "-enable-name-compression=false")
    train_calls = [call for call in cmake_calls if call[0] == "linux-x86_64"]
    assert [(c[1], c[2], c[3], c[4], c[5]) for c in train_calls] == [
        ("avx2", "x265-10", shared_source / "source", expected_gen, ("-fprofile-generate",)),
        ("avx2", "x265-8", shared_source / "source", expected_gen, ("-fprofile-generate",)),
    ]

    # Final build runs all 4 Windows tiers across [12, 10, 8] with shared source, LP64->LLP64 remap, and no PGO ldflags.
    final_calls = [call for call in cmake_calls if call[0] == "windows-x86_64"]
    assert len(final_calls) == 4 * 3
    assert {c[3] for c in final_calls} == {shared_source / "source"}
    remap = work / "pgo/lp64-to-llp64.remap"
    assert remap.read_text() == "type l x\ntype m y\n"
    for call in final_calls:
        assert f"-fprofile-use={fake_profdata}" in call[4]
        assert f"-fprofile-remapping-file={remap}" in call[4]
        assert call[5] == ()
    assert (ctx.config.extra_cflags, ctx.config.extra_cxxflags, ctx.config.extra_ldflags) == original


def test_build_rejects_non_clang_toolchain(tmp_path):
    package = load_packages(ROOT, ["x265-pgo-vodes"])["x265-pgo-vodes"]
    recipe = load_recipe(ROOT, "x265-pgo-vodes")
    gcc_package = package.model_copy(
        update={
            "targets": {
                **package.targets,
                "linux-x86_64": package.targets["linux-x86_64"].model_copy(update={"toolchain": "gcc", "lto": False}),
            }
        }
    )
    ctx = BuildContext(tmp_path, gcc_package, "linux-x86_64", tmp_path / "work", tmp_path / "stage", 1)
    with pytest.raises(ValueError, match="Clang"):
        recipe.build(ctx)
