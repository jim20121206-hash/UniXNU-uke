#!/bin/bash
# Build an LTO-capable ld64 and libLTO next to the UniXNU Linux toolchain, without modifying the
# toolchain's own (non-LTO) ld64. This is used only for the symbol-bearing RELEASE/LTO prelink
# comparison kernel; the running kernel keeps the normal toolchain.
#
#   /opt/unixnu-linux/ld64-lto/bin/ld          cctools-port at the toolchain's ref, --enable-lto-support
#   /opt/unixnu-linux/ld64-lto/lib/libLTO.so   libLTO of the toolchain's LLVM commit (AArch64 only)
#
# Usage: scripts/setup-ld64-lto.sh [TOOLCHAIN_DIR] [UNIXNU_DIR]
set -eu
T=${1:-/opt/unixnu-linux}
U=${2:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/UniXNU}
P=$T/ld64-lto
DISPATCH=$T/CommandLineTools/usr/libdispatch
SETUP=$U/scripts/linux/setup-toolchain.py
CCTOOLS_REF=$(sed -n "s/^CCTOOLS_PORT_REF = '\(.*\)'/\1/p" "$SETUP")
LLVM_COMMIT=$(sed -n "s/^LLVM_COMMIT = '\(.*\)'/\1/p" "$SETUP")
if [ -z "$CCTOOLS_REF" ] || [ -z "$LLVM_COMMIT" ]; then
  echo "cannot read CCTOOLS_PORT_REF / LLVM_COMMIT from $SETUP" >&2
  exit 1
fi
LLVM_CONFIG=${LLVM_CONFIG:-$(command -v llvm-config || command -v llvm-config-18 || true)}
if [ -z "$LLVM_CONFIG" ]; then
  echo "llvm-config not found" >&2
  exit 1
fi
CC_BIN=${HOST_CC:-clang}
CXX_BIN=${HOST_CXX:-clang++}
WORK=${UNIXNU_LTO_WORK:-/var/tmp/unixnu-ld64-lto}
mkdir -p "$P/lib" "$WORK"

if [ ! -x "$P/bin/ld" ]; then
  S=$WORK/cctools-port
  rm -rf "$S"
  git clone -q https://github.com/tpoechtrager/cctools-port.git "$S"
  git -C "$S" checkout -q "$CCTOOLS_REF"
  cd "$S/cctools"
  CC="$CC_BIN" CXX="$CXX_BIN" ./configure --prefix="$P" --target=arm64-apple-darwin --program-prefix= \
    --enable-lto-support --with-llvm-config="$LLVM_CONFIG" \
    --with-libdispatch="$DISPATCH" --with-libblocksruntime="$DISPATCH"
  make -j"$(nproc)" PROGRAM_PREFIX=
  make install PROGRAM_PREFIX=
  cd /
  rm -rf "$S"
fi

if [ ! -f "$P/lib/libLTO.so" ]; then
  S=$WORK/llvm-${LLVM_COMMIT:0:8}
  rm -rf "$S"
  mkdir -p "$S"
  cd "$S"
  git init -q
  git remote add origin https://github.com/llvm/llvm-project
  git fetch -q --depth 1 origin "$LLVM_COMMIT"
  git checkout -q FETCH_HEAD
  cmake -G Ninja -S llvm -B build -DLLVM_TARGETS_TO_BUILD=AArch64 -DCMAKE_BUILD_TYPE=Release \
    -DLLVM_ENABLE_ASSERTIONS=ON -DLLVM_INCLUDE_TESTS=OFF -DLLVM_INCLUDE_EXAMPLES=OFF \
    -DLLVM_INCLUDE_BENCHMARKS=OFF -DLLVM_PARALLEL_LINK_JOBS=2 \
    -DCMAKE_C_COMPILER="$CC_BIN" -DCMAKE_CXX_COMPILER="$CXX_BIN"
  ninja -C build LTO
  cp -L build/lib/libLTO.so "$P/lib/libLTO.so"
  cd /
  rm -rf "$S"
fi

"$P/bin/ld" -v 2>&1 | head -1
echo "libLTO: $P/lib/libLTO.so"
