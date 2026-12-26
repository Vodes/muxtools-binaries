ARG BASE=quay.io/pypa/manylinux_2_34_x86_64@sha256:bb028a9ce225d0153f67f741be3b22941959f99a6c31ebece649f7508b97c180
FROM ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f AS llvm_mingw_runtime
FROM ghcr.io/mayeut/static-clang:23.1.8.0@sha256:f4aacdde119108015223d0e5a4b2961d6ad3e1e219c044716596e5783af2c1b4 AS static_clang

FROM ${BASE}
ARG BUILDER_ID=manylinux-x86_64
RUN dnf install -y dnf-plugins-core epel-release \
    && dnf config-manager --set-enabled crb \
    && dnf install -y \
      gcc-toolset-16-gcc gcc-toolset-16-gcc-c++ gcc-toolset-16-binutils gcc-toolset-16-libstdc++-devel \
      llvm llvm-devel binutils \
      cmake ninja-build meson autoconf automake libtool gettext-devel pkgconf-pkg-config \
      make patch perl bison flex gperf zstd ruby rubygem-rake docbook-style-xsl libxslt ImageMagick inkscape cargo-c \
    && if [ "$(uname -m)" = x86_64 ]; then \
      dnf install -y \
        nasm yasm texinfo \
        mingw64-gcc mingw64-gcc-c++ mingw64-headers mingw64-crt mingw64-winpthreads-static; \
    fi \
    && dnf clean all
ENV DEVTOOLSET_ROOTPATH=/opt/rh/gcc-toolset-16/root
ENV PATH="/opt/clang/bin:/opt/rh/gcc-toolset-16/root/usr/bin:${PATH}"
COPY --from=static_clang /opt/clang /opt/clang
# static-clang links clang/lld against musl with PT_GNU_STACK=0 (128 KiB worker stack),
# which overflows during ThinLTO in ld.lld; bump PT_GNU_STACK p_memsz to 8 MiB.
RUN python3 - <<'EOF'
import os, struct
for tool in ("/opt/clang/bin/clang", "/opt/clang/bin/lld"):
    with open(os.path.realpath(tool), "r+b") as f:
        ehdr = f.read(64)
        assert ehdr[:6] == b"\x7fELF\x02\x01", tool
        phoff = struct.unpack_from("<Q", ehdr, 32)[0]
        phent, phnum = struct.unpack_from("<HH", ehdr, 54)
        for i in range(phnum):
            off = phoff + i * phent
            f.seek(off)
            if struct.unpack_from("<I", f.read(4), 0)[0] == 0x6474E551:
                f.seek(off + 40)
                f.write(struct.pack("<Q", 8 << 20))
                break
        else:
            raise RuntimeError(f"PT_GNU_STACK not found in {tool}")
EOF
RUN rm -f /opt/clang/bin/addr2line /opt/clang/bin/ar /opt/clang/bin/c++filt \
      /opt/clang/bin/nm /opt/clang/bin/objcopy /opt/clang/bin/objdump \
      /opt/clang/bin/ranlib /opt/clang/bin/readelf /opt/clang/bin/size \
      /opt/clang/bin/strings /opt/clang/bin/strip && \
    target_triple="$(uname -m)-unknown-linux-gnu" && \
    gcc_triple="$(gcc -dumpmachine)" && \
    printf '%s\n' \
      "-target ${target_triple}" \
      "--gcc-toolchain=${DEVTOOLSET_ROOTPATH}/usr" \
      "--gcc-triple=${gcc_triple}" \
      "-fuse-ld=lld" \
      > /opt/clang/bin/clang.cfg && \
    cp /opt/clang/bin/clang.cfg /opt/clang/bin/clang++.cfg && \
    gcc --version | grep -q ' 16\.' && \
    clang --version | grep -q 'clang version 23\.'
ARG RUST_VERSION=1.101.0
ARG RUSTUP_VERSION=1.29.4
ARG RUSTUP_X86_64_SHA256=dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13
ARG RUSTUP_AARCH64_SHA256=62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125
ARG TARGETARCH
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo PATH=/opt/cargo/bin:${PATH} RUSTUP_TOOLCHAIN=${RUST_VERSION}
RUN case "${TARGETARCH}" in \
      amd64) rust_arch=x86_64-unknown-linux-gnu; checksum="${RUSTUP_X86_64_SHA256}" ;; \
      arm64) rust_arch=aarch64-unknown-linux-gnu; checksum="${RUSTUP_AARCH64_SHA256}" ;; \
      *) echo "Unsupported Rust host architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac && \
    curl -fL --retry 5 -o /tmp/rustup-init \
      "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/${rust_arch}/rustup-init" && \
    echo "${checksum}  /tmp/rustup-init" | sha256sum -c - && \
    chmod 0755 /tmp/rustup-init && \
    /tmp/rustup-init -y --default-toolchain none --profile minimal && \
    rustup toolchain install "${RUST_VERSION}" --profile minimal && \
    rustup target add --toolchain "${RUST_VERSION}" \
      x86_64-pc-windows-gnu aarch64-pc-windows-gnullvm && \
    rustup default "${RUST_VERSION}" && \
    chmod -R a+rX "${RUSTUP_HOME}" "${CARGO_HOME}" && \
    rm -f /tmp/rustup-init
ENV PATH="/opt/python/cp312-cp312/bin:${PATH}" MUXTOOLS_BUILDER=1 MUXTOOLS_BUILDER_ID=${BUILDER_ID}
COPY builder/lock.toml builder/install-toolchains.py /opt/builder/
RUN python /opt/builder/install-toolchains.py
COPY --from=llvm_mingw_runtime /usr/lib/*-linux-gnu/libstdc++.so.6* /opt/llvm-mingw/host-libs/
ENV LD_LIBRARY_PATH="/opt/llvm-mingw/host-libs"
RUN /opt/llvm-mingw/bin/clang --version | grep -q 'clang version 23\.' && \
    llvm-profdata --version | grep -q 'LLVM version 23\.'
RUN rpm -qa --qf '%{NAME} %{VERSION}-%{RELEASE}.%{ARCH}\n' | sort > /opt/builder/packages.txt
WORKDIR /work
