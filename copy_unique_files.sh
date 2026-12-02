#!/usr/bin/env bash
# Copy every file listed in a file (one path per line) into a new directory.
#
# Usage: copy_unique_files.sh LIST_FILE DEST_DIR [BASE_DIR]
#   LIST_FILE  file with one absolute path per line (e.g. unique_files.txt)
#   DEST_DIR   directory to copy into; it must not exist yet
#   BASE_DIR   directory the listed files' folders are kept relative to, so
#              BASE_DIR/a/b/file.jpg is copied to DEST_DIR/a/b/file.jpg
#              (default: the deepest directory shared by every listed file)
#
# Folders are kept so copyfilestolibrary --tag-directories can still tag by them.
# Files are copied with their timestamps; the originals are not touched.
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
    echo "Usage: $0 LIST_FILE DEST_DIR [BASE_DIR]" >&2
    exit 2
fi
LIST="$1"
DEST="$2"
BASE="${3:-}"

if [[ ! -f "$LIST" ]]; then
    echo "Error: list file not found: $LIST" >&2
    exit 1
fi
if [[ -e "$DEST" ]]; then
    echo "Error: destination already exists: $DEST" >&2
    exit 1
fi

# Default base: the deepest directory shared by every listed file
if [[ -z "$BASE" ]]; then
    while IFS= read -r file; do
        [[ -z "$file" ]] && continue
        dir="$(dirname "$file")"
        if [[ -z "$BASE" ]]; then
            BASE="$dir"
        fi
        while [[ "$dir/" != "$BASE/"* ]]; do
            BASE="$(dirname "$BASE")"
        done
    done < "$LIST"
fi
BASE="${BASE%/}"
echo "base dir: $BASE"

mkdir -p "$DEST"
copied=0
missing=0
outside=0
while IFS= read -r file; do
    [[ -z "$file" ]] && continue
    if [[ ! -f "$file" ]]; then
        echo "MISSING: $file" >&2
        missing=$((missing + 1))
        continue
    fi
    if [[ "$file" != "$BASE/"* ]]; then
        echo "OUTSIDE BASE DIR: $file" >&2
        outside=$((outside + 1))
        continue
    fi
    target="$DEST/${file#"$BASE/"}"
    mkdir -p "$(dirname "$target")"
    cp -p -- "$file" "$target"
    copied=$((copied + 1))
done < "$LIST"

echo "copied $copied file(s) to $DEST; $missing missing, $outside outside the base dir"
if (( missing > 0 || outside > 0 )); then
    exit 1
fi
