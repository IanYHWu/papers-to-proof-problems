#!/bin/sh
# Pi tools start with a sanitized environment, so Lean's public library search
# path must be restored at the executable boundary rather than inherited.
set -eu
export LEAN_SYSROOT=/opt/lean
export LEAN_PATH=/opt/checker:/opt/mathlib/.lake/build/lib/lean:/opt/mathlib/.lake/packages/batteries/.lake/build/lib/lean:/opt/mathlib/.lake/packages/Qq/.lake/build/lib/lean:/opt/mathlib/.lake/packages/aesop/.lake/build/lib/lean:/opt/mathlib/.lake/packages/proofwidgets/.lake/build/lib/lean:/opt/mathlib/.lake/packages/importGraph/.lake/build/lib/lean:/opt/mathlib/.lake/packages/LeanSearchClient/.lake/build/lib/lean:/opt/mathlib/.lake/packages/plausible/.lake/build/lib/lean:/opt/mathlib/.lake/packages/Cli/.lake/build/lib/lean
launcher_directory=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$launcher_directory/lean.real" "$@"
