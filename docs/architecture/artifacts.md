# Archives and catalog

Each target produces `{name}-{version}-{target}.tar.zst` and a matching
`.sha256` file. Linux, Windows, and macOS use the same archive format.

## Archive layout

Archives extract directly into the installation directory. They contain
`.metadata.toml`, executables, licenses, and any private runtime resources.

```text
x265.exe
x265.avx2.exe
x265.avx512.exe
x265.zn4.exe
licenses/
.metadata.toml
```

Archive members are sorted. Ownership is normalized. Files use mode `0755` when
executable and `0644` otherwise; directories use `0755`. File and directory
modification times are retained. Compression uses Zstandard level 19.

Imported files retain upstream modification times, including ZIP and 7z inputs.
Build and packaging times can differ between runs, so identical binaries can
produce different archive checksums.

## Metadata

New archives use metadata schema 5. Package manifests and the public catalog
remain on schema 1.

| Metadata field | Contents |
| --- | --- |
| `schema_version` | `5` for newly built archives. |
| `name`, `version`, `version_code`, `target` | Package identity and explicit target. |
| `platform` | Normalized target operating system and architecture. |
| `description` | Optional user-facing text from the package manifest. |
| `binaries` | Logical executable names mapped to CPU variants and archive paths. |
| `provenance` | Build type, test or release channel, optional provider, and imported asset details. |
| `builder` | Builder kind, backend, and repository revision; containers also record their pinned image. |
| `source`, `dependencies` | Source pins, when present. |
| `build` | Common and target recipe options; source builds also record toolchain, linker, versions (including `rust_version` when Cargo is invoked), CPU levels, LTO, and extra flags. |
| `runtime` | Linux requirements and exceptions, when declared. |

`build.options` and `build.target_options` retain the separate manifest tables.
They are not a dump of the merged options or every effective compiler flag.
CI logs retain the executed commands and diagnostics.

Packaging generates `.metadata.toml`, formats and lints it offline, then writes
the archive. Test definitions stay in the repository. Archive testing uses the
matching package manifest and recipe from the checkout selected by `--root`.
Older schemas remain readable for catalog recovery; schema 2 archives also retain
support for their embedded checks.

### Executable variants

For example, a Windows x265 archive records:

```toml
[binaries.x265]
baseline = "x265.exe"
avx2 = "x265.avx2.exe"
avx512 = "x265.avx512.exe"
zn4 = "x265.zn4.exe"
```

All requested CPU variants travel together. Consumers choose the variant.
See [CPU levels](builder.md#cpu-levels) for their compiler settings.

## Version catalog

The dedicated `catalog-v1` GitHub release hosts `versions.json`. This example
shows its structure; the URL, checksum, and size are illustrative:

```json
{
  "schema_version": 1,
  "packages": {
    "x265": {
      "description": "HEVC/H.265 Encoder",
      "provides": ["x265"],
      "versions": {
        "4.2": {
          "version": "4.2",
          "version_code": 1,
          "tag": "x265-4.2",
          "targets": {
            "linux-x86_64": {
              "url": "https://example.com/x265-4.2-linux-x86_64.tar.zst",
              "sha256": "...",
              "size": 123,
              "binaries": {
                "x265": {
                  "baseline": "x265"
                }
              },
              "runtime": {}
            }
          }
        }
      }
    }
  }
}
```

Each package's `provides` list contains the logical executable names from its
newest published version, selected by the highest `version_code`. It excludes
platform extensions and CPU suffixes. Per-target `binaries` mappings remain
authoritative for exact filenames and historical versions.

The optional package-level `description` comes from the same newest published
version. Descriptions appear only at package level in the catalog. Empty
descriptions are omitted; consumers should also accept a missing field in older
archives and catalogs. Description edits take
effect with the next new release; existing published versions remain unchanged.

Consumers should select versions by `version_code`, then use the target's URL,
checksum, runtime requirements, and executable mapping. Package versions can
include dependency versions or build suffixes and need not share one ordering scheme.

Catalog replacement is not atomic. Retry a transient 404 while `versions.json`
is replaced. See [catalog recovery](releases.md#catalog-recovery) for maintainer steps.

The catalog records only published releases. Building a version does not add it
to the catalog. Historical ZIP releases and the old repository catalog remain
separate from this contract.
