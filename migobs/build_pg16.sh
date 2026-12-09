#!/usr/bin/env bash
# Portable build script for Stock PostgreSQL 16.15 and the MigObs-instrumented
# PostgreSQL 16.15 server binary (309 added non-blank C lines in observe.patch).
#
# Usage:
#   mkdir -p /tmp/migguard-pg && cd /tmp/migguard-pg
#   bash /path/to/MigGuard-artifact/migobs/build_pg16.sh
#
# Environment overrides:
#   JOBS=4                         Parallel make jobs (default: nproc or 4)
#   PG_TARBALL=postgresql-16.15.tar.bz2  Path to pre-downloaded official tarball
set -euo pipefail
export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
WORK_DIR="$(pwd -P)"
JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"
TARBALL="${PG_TARBALL:-postgresql-16.15.tar.bz2}"
EXPECTED_SHA256="c1575341fa7bd40f5274ea465b34390f4dc64cdd0770af327005caaeb9f6b7ed"
PG_URL="https://ftp.postgresql.org/pub/source/v16.15/postgresql-16.15.tar.bz2"

if [[ ! -f "$TARBALL" ]]; then
    echo "[MigObs] Downloading official PostgreSQL 16.15 source tarball..."
    curl -fsSL "$PG_URL" -o "$TARBALL"
fi

echo "[MigObs] Verifying SHA-256 of $TARBALL..."
printf '%s  %s\n' "$EXPECTED_SHA256" "$TARBALL" | sha256sum -c -

rm -rf postgresql-16.15 build stock observe
mkdir -p build stock observe
tar -xf "$TARBALL"

echo "[MigObs] Building stock PostgreSQL 16.15 + pg_trgm + btree_gin..."
(
    cd build
    ../postgresql-16.15/configure \
        --prefix="$WORK_DIR/stock" \
        --without-icu --without-zlib --without-readline
    make -j"$JOBS"
    make -j"$JOBS" install
    for ext in pg_trgm btree_gin; do
        make -C "contrib/$ext" -j"$JOBS"
        make -C "contrib/$ext" install
    done
)

echo "[MigObs] Applying migobs/observe.patch and building MigObs binary..."
patch -d postgresql-16.15 -p1 < "$SCRIPT_DIR/observe.patch"
make -C build -j"$JOBS"

mkdir -p observe/bin
cp -p build/src/backend/postgres observe/bin/postgres
ln -s ../stock/lib observe/lib
ln -s ../stock/share observe/share

echo "[MigObs] Build complete:"
sha256sum stock/bin/postgres stock/bin/initdb stock/bin/pg_dump observe/bin/postgres "$SCRIPT_DIR/observe.patch"
