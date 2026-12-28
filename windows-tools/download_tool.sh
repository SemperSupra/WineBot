#!/usr/bin/env bash
set -euo pipefail

TOOL_NAME="${1:-}"
TOOL_URL="${2:-}"
TOOL_SHA256="${3:-}"
DEST_DIR="${4:-}"

if [ "$#" -ne 4 ] || [ -z "$TOOL_NAME" ] || [ -z "$TOOL_URL" ] || [ -z "$DEST_DIR" ] ||
   ! [[ "$TOOL_SHA256" =~ ^[0-9a-fA-F]{64}$ ]]; then
    echo "Usage: $0 <name> <url> <sha256> <dest_dir>"
    exit 1
fi

parent_dir="$(dirname -- "$DEST_DIR")"
if [ ! -d "$parent_dir" ] || [ -e "$DEST_DIR" ] || [ -L "$DEST_DIR" ]; then
    echo "ERROR: installation requires an existing parent and a fresh destination" >&2
    exit 1
fi

work_dir="$(mktemp -d -- "$parent_dir/.winebot-tool-install.XXXXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT
temp_zip="$work_dir/package.zip"
bundle="$work_dir/bundle"

echo "Downloading $TOOL_NAME..."
if ! curl --fail --show-error --silent --location --retry 2 \
    --retry-delay 1 --connect-timeout 15 --max-time 120 \
    --max-filesize 67108864 \
    --output "$temp_zip" "$TOOL_URL"; then
    echo "ERROR: download failed for $TOOL_NAME" >&2
    exit 1
fi

echo "Verifying integrity of $TOOL_NAME..."
printf '%s  %s\n' "$TOOL_SHA256" "$temp_zip" | sha256sum --check --status || {
    echo "ERROR: Checksum mismatch for $TOOL_NAME" >&2
    exit 1
}

mkdir -- "$bundle"
python3 - "$temp_zip" "$bundle" <<'PY'
import shutil
import stat
import sys
import zipfile
import zlib
from pathlib import Path

archive, bundle = map(Path, sys.argv[1:])
try:
    with zipfile.ZipFile(archive) as source:
        members = source.infolist()
        if not any(not member.is_dir() for member in members):
            raise SystemExit("ERROR: tool archive contains no files")
        if (len(members) > 8192
                or any(member.file_size > 32 * 1024**2 for member in members)
                or sum(member.file_size for member in members) > 128 * 1024**2):
            raise SystemExit("ERROR: tool archive exceeds extraction limits")

        for member in members:
            name = member.orig_filename.removesuffix("/")
            parts = name.split("/")
            if (any(part in {"", ".", ".."} for part in parts)
                    or "\\" in name or ":" in name
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)):
                raise SystemExit("ERROR: tool archive contains an invalid entry path")
            mode = member.external_attr >> 16
            expected_type = stat.S_IFDIR if member.is_dir() else stat.S_IFREG
            if stat.S_IFMT(mode) not in {0, expected_type} or (member.is_dir() and member.file_size):
                raise SystemExit("ERROR: tool archive contains an unsupported entry type")

            target = bundle.joinpath(*parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(member) as original, target.open("xb") as output:
                shutil.copyfileobj(original, output)
            default_mode = 0o444 if member.external_attr & 1 else 0o644
            safe_mode = mode & 0o755 if member.create_system == 3 and mode & 0o777 else default_mode
            target.chmod(safe_mode)
except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error):
    raise SystemExit("ERROR: tool archive could not be extracted") from None
PY

# Custom handling
if [ "$TOOL_NAME" = "AutoIt" ] && [ -d "$bundle/install" ]; then
    for entry in "$bundle/install"/*; do
        target="$bundle/${entry##*/}"
        if [ -e "$target" ] || [ -L "$target" ]; then
            echo "ERROR: AutoIt flattening would replace an existing entry" >&2
            exit 1
        fi
    done
    mv -- "$bundle/install"/* "$bundle/"
    rmdir -- "$bundle/install"
fi

# Enable site for embedded python
if [ "$TOOL_NAME" = "Python" ]; then
    shopt -s nullglob
    pth_files=("$bundle"/python*._pth)
    shopt -u nullglob
    if [ "${#pth_files[@]}" -gt 1 ]; then
        echo "ERROR: ambiguous Python path configuration" >&2
        exit 1
    fi
    if [ "${#pth_files[@]}" -eq 1 ]; then
        if [ ! -f "${pth_files[0]}" ] || [ -L "${pth_files[0]}" ]; then
            echo "ERROR: Python path configuration is not a regular file" >&2
            exit 1
        fi
        sed -i 's/^#import site/import site/' "${pth_files[0]}"
    fi
fi

if ! mv --no-copy --no-clobber --no-target-directory -- "$bundle" "$DEST_DIR" || [ -e "$bundle" ]; then
    echo "ERROR: could not publish tool to a fresh destination" >&2
    exit 1
fi

echo "$TOOL_NAME installed to $DEST_DIR"
