import hashlib
import io
import os
import struct
import tarfile
import time
import zipfile
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest

from muxtools_binaries.artifacts import metadata, pack, read_metadata, validate_layout
from muxtools_binaries.build import BuildContext
from muxtools_binaries.io import download, extract, sha256
from muxtools_binaries.models import Package
from muxtools_binaries.testing import binary_format, cpu_state, supports


@pytest.mark.parametrize("linked", [False, True])
def test_unsafe_archive(tmp_path, linked):
    archive = tmp_path / "bad.tar"
    with tarfile.open(archive, "w") as tar:
        member = tarfile.TarInfo("link" if linked else "../escape")
        member.type = tarfile.SYMTYPE if linked else tarfile.REGTYPE
        member.linkname = "../escape" if linked else ""
        tar.addfile(member, io.BytesIO())
    with pytest.raises(ValueError):
        extract(archive, tmp_path / "out", "tar")
    assert not (tmp_path / "escape").exists()


def test_download_retries_transport_errors(tmp_path, monkeypatch):
    content = b"verified download"
    digest = hashlib.sha256(content).hexdigest()
    response = Mock()
    response.iter_bytes.return_value = [content]
    stream = Mock(side_effect=[httpx2.ConnectTimeout("temporary failure"), nullcontext(response)])
    monkeypatch.setattr("muxtools_binaries.io.httpx2.stream", stream)
    monkeypatch.setattr("muxtools_binaries.io.time.sleep", lambda _: None)

    assert download("https://example.test/source.tar.xz", digest, tmp_path).read_bytes() == content
    assert stream.call_count == 2


def test_arm64_elf_target_detection(tmp_path):
    executable = tmp_path / "example"
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, 183)
    executable.write_bytes(header)

    assert binary_format(executable, "linux-arm64") == "elf"
    with pytest.raises(ValueError, match="Wrong target architecture"):
        binary_format(executable, "linux-x86_64")


def test_future_arm64_binary_formats_are_recognized(tmp_path):
    pe = tmp_path / "example.exe"
    pe_header = bytearray(70)
    pe_header[:2] = b"MZ"
    struct.pack_into("<I", pe_header, 60, 64)
    pe_header[64:70] = b"PE\0\0d\xaa"
    pe.write_bytes(pe_header)
    assert binary_format(pe) == "pe"

    macho = tmp_path / "example-macos"
    macho.write_bytes(b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C))
    assert binary_format(macho) == "macho"


def test_arm64_target_accepts_only_registered_toolchains_and_cpu_levels(package):
    definition = package.model_dump()
    definition["targets"] = {"linux-arm64": {"toolchain": "gcc"}}
    assert Package.model_validate(definition).targets["linux-arm64"].cpu_levels == ["baseline"]

    definition["targets"]["linux-arm64"]["toolchain"] = "unknown"
    with pytest.raises(ValueError, match="Unsupported toolchain"):
        Package.model_validate(definition)
    definition["targets"]["linux-arm64"] = {"toolchain": "gcc", "cpu_levels": ["baseline", "avx2"]}
    with pytest.raises(ValueError, match="Unsupported CPU level"):
        Package.model_validate(definition)


def test_macos_target_is_native_baseline_only(package):
    definition = package.model_dump()
    definition["targets"] = {"macos-arm64": {"toolchain": "clang"}}
    native = Package.model_validate(definition)
    assert native.targets["macos-arm64"].cpu_levels == ["baseline"]
    with pytest.raises(ValueError, match="Unsupported toolchain gcc for macos-arm64"):
        Package.model_validate(definition | {"targets": {"macos-arm64": {"toolchain": "gcc"}}})


def test_archive_roundtrip(tmp_path):
    stage = tmp_path / "stage"
    stage.mkdir()
    binary = stage / "example"
    binary.write_bytes(b"fixture")
    binary.chmod(0o755)
    os.utime(binary, (1700000000.25, 1700000000.25))
    data = dict(
        schema_version=1,
        name="example",
        version="1",
        version_code=1,
        target="linux-x86_64",
        binaries={"example": {"baseline": "example"}},
        smoke={"example": []},
        provenance={"channel": "test"},
    )
    first = sha256(pack(stage, data, tmp_path / "dist"))
    os.utime(binary, (1700000010.5, 1700000010.5))
    archive = pack(stage, data, tmp_path / "dist")
    assert archive.name == f"{data['name']}-{data['version']}-{data['target']}.tar.zst"
    assert sha256(archive) != first
    extract(archive, tmp_path / "unpacked", "tar.zst")
    assert read_metadata(tmp_path / "unpacked") == data
    assert (tmp_path / "unpacked/example").read_bytes() == binary.read_bytes()
    assert (tmp_path / "unpacked/example").stat().st_mtime == binary.stat().st_mtime


@pytest.mark.parametrize("description", [None, "", 'Encode café audio.\nSupports "quoted" text.'])
def test_optional_description_roundtrip(package, tmp_path, monkeypatch, description):
    definition = package.model_dump(exclude={"description"})
    if description is not None:
        definition["description"] = description
    package = Package.model_validate(definition)
    assert package.schema_version == 1
    assert package.description == (description or "")
    with monkeypatch.context() as patch:
        patch.setattr("muxtools_binaries.artifacts.run", Mock(return_value=SimpleNamespace(stdout="compiler 1.0")))
        data = metadata(package, "linux-x86_64", "revision", "image", "test")
    assert data["schema_version"] == 5
    assert data["platform"] == {"os": "linux", "arch": "x86_64"}
    assert data["builder"]["backend"] == "manylinux-x86_64"
    assert data["builder"]["kind"] == "container"
    assert ("description" in data) == bool(description)
    stage = tmp_path / "stage"
    stage.mkdir()
    binary = stage / "example"
    binary.write_bytes(b"fixture")
    binary.chmod(0o755)
    archive = pack(stage, data, tmp_path / "dist")
    extract(archive, tmp_path / "unpacked", "tar.zst")
    assert read_metadata(tmp_path / "unpacked").get("description", "") == (description or "")
    with pytest.raises(ValueError, match="Invalid artifact description"):
        validate_layout(stage, dict(data, description=123))


def test_native_metadata_omits_image_and_records_apple_linker_stderr(package, monkeypatch):
    definition = package.model_dump()
    definition["targets"] = {"macos-arm64": {"toolchain": "clang"}}
    native = Package.model_validate(definition)

    def version(args, **kwargs):
        if args == ["ld", "-v"]:
            return SimpleNamespace(stdout="Apple ld 123\n", stderr="supported architectures: arm64\n")
        return SimpleNamespace(stdout="Apple clang 17\n", stderr="")

    monkeypatch.setattr("muxtools_binaries.artifacts.run", version)
    data = metadata(native, "macos-arm64", "revision", None, "test")
    assert data["builder"] == {
        "kind": "native",
        "backend": "native-macos-arm64",
        "revision": "revision",
    }
    assert data["build"]["linker_version"] == "Apple ld 123"
    assert "rust_version" not in data["build"]


def test_metadata_records_rust_version_only_when_used(package, monkeypatch):
    def version(args, **kwargs):
        if args == ["rustc", "--version"]:
            return SimpleNamespace(stdout="rustc 1.101.0 (4fe83d837 2026-12-22)\n", stderr="")
        return SimpleNamespace(stdout="clang version 23.1.8\n", stderr="")

    monkeypatch.setattr("muxtools_binaries.artifacts.run", version)
    without_rust = metadata(package, "linux-x86_64", "revision", "image", "test")
    assert "rust_version" not in without_rust["build"]

    with_rust = metadata(package, "linux-x86_64", "revision", "image", "test", used_rust=True)
    assert with_rust["build"]["rust_version"] == "rustc 1.101.0 (4fe83d837 2026-12-22)"


@pytest.mark.parametrize("kind", ["zip", "tar", "7z"])
def test_imported_timestamps_survive_packaging(tmp_path, kind):
    source = tmp_path / "source"
    source.mkdir()
    binary = source / "example"
    binary.write_bytes(b"imported fixture")
    binary.chmod(0o755)
    date_time = (2024, 1, 2, 3, 4, 6)
    modified = time.mktime((*date_time, 0, 0, -1))
    os.utime(binary, (modified, modified))
    archive = tmp_path / f"upstream.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.write(binary, "example")
    elif kind == "7z":
        import py7zr

        with py7zr.SevenZipFile(archive, "w") as seven:
            seven.write(binary, "example")
    else:
        with tarfile.open(archive, "w") as tar:
            tar.add(binary, "example")
    stage = tmp_path / "stage"
    extract(archive, stage, kind)
    assert (stage / "example").stat().st_mtime == modified
    (stage / "example").chmod(0o755)
    data = dict(
        schema_version=1,
        name="example",
        version="1",
        version_code=1,
        target="linux-x86_64",
        binaries={"example": {"baseline": "example"}},
        smoke={"example": []},
        provenance={"channel": "test", "type": "import"},
    )
    packaged = pack(stage, data, tmp_path / "dist")
    extract(packaged, tmp_path / "unpacked", "tar.zst")
    assert (tmp_path / "unpacked/example").stat().st_mtime == modified


def test_cpu_detection_and_os_gate(monkeypatch):
    flags = "cx16 lahf_lm popcnt pni ssse3 sse4_1 sse4_2 avx avx2 bmi1 bmi2 f16c fma abm movbe xsave".split()
    monkeypatch.setattr("muxtools_binaries.testing.get_cpu_info", lambda: {"flags": flags})
    monkeypatch.setattr("muxtools_binaries.testing.sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr("muxtools_binaries.testing.platform.system", lambda: "Linux")
    monkeypatch.setattr("muxtools_binaries.testing.Path.read_text", lambda _: "flags : avx avx2\n")
    features = cpu_state()
    assert supports("baseline", features)
    assert not supports("baseline", features - {"popcnt"})
    assert supports("avx2", features)
    assert not supports("avx512", features)
    assert not supports("avx2", features - {"fma"})
    monkeypatch.setattr("muxtools_binaries.testing.Path.read_text", lambda _: "flags : sse sse2\n")
    assert not supports("avx2", cpu_state())
    flags.extend("avx512f avx512bw avx512cd avx512dq avx512vl avx512_vnni 3dnowprefetch".split())
    monkeypatch.setattr("muxtools_binaries.testing.Path.read_text", lambda _: "flags : avx avx2\n")
    assert not supports("avx512", cpu_state())
    enabled = Mock(return_value=6)
    monkeypatch.setattr("muxtools_binaries.testing.sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr("ctypes.WinDLL", lambda _: SimpleNamespace(GetEnabledXStateFeatures=enabled), raising=False)
    assert not supports("avx512", cpu_state())
    enabled.return_value = 0
    assert not supports("avx2", cpu_state())
    enabled.return_value = 0xE6
    assert supports("avx512", cpu_state())
    assert {"avx512vnni", "prfchw"} <= cpu_state()
    flags.extend(
        "aes pclmulqdq rdrnd rdseed adx sha_ni clflushopt clwb fsgsbase "
        "avx512ifma avx512vbmi avx512vbmi2 avx512bitalg avx512vpopcntdq "
        "gfni vaes vpclmulqdq rdpid wbnoinvd clzero mwaitx".split()
    )
    features = cpu_state()
    assert supports("zn4", features)
    assert supports("zn4", features - {"fsgsbase", "wbnoinvd", "clzero", "mwaitx"})
    assert not supports("zn4", features - {"rdpid"})
    enabled.return_value = 6
    assert not supports("zn4", cpu_state())


def test_shared_runtime_override(package, tmp_path):
    ctx = BuildContext(tmp_path, package, "linux-x86_64", tmp_path, tmp_path, 1)
    assert "-static-libgcc" in ctx.environment()["LDFLAGS"].split()
    ctx.config.extra_ldflags = ["-shared-libgcc"]
    flags = ctx.environment()["LDFLAGS"].split()
    assert "-shared-libgcc" in flags and "-static-libgcc" not in flags
