#!/usr/bin/env bash
# merge_library: host and target libraries share some tags and one file.
#
# Checks that the merge:
#   - reuses host tags under the same root and parent (Photos > 2024, Photos > 2024 > Summer)
#   - adds new children under a reused parent (Photos > 2025) and new roots (Docs, Archive)
#   - keeps same-named tags under different parents apart (Photos > 2024 vs Music > 2024)
#   - merges a byte-identical file into the existing entry instead of copying it
#   - merges two byte-identical target entries (dup1, dup2) into one host entry
#
# Usage: test_merge_overlap.sh [work_dir]
#   work_dir defaults to a new temporary directory; it is deleted first if it already exists.
#   Override the tools with TAGSTORE=/path/to/tagstore-cli and PYTHON=/path/to/python.
set -euo pipefail

VENV="${VENV:-/home/simon/repos/.venv}"
TAGSTORE="${TAGSTORE:-$VENV/bin/tagstore-cli}"
PYTHON="${PYTHON:-$VENV/bin/python}"
WORK="${1:-$(mktemp -d)}"
LOG="$WORK/log.txt"

rm -rf "$WORK"
mkdir -p "$WORK"
echo "work dir: $WORK"

# --- Test directories: folder names become tags ---------------------------------
# host:   Photos > 2024, Photos > 2024 > Summer, Music > Rock
# target: Photos > 2024, Photos > 2024 > Summer, Photos > 2025, Music > 2024, Docs > Work, Archive
mkdir -p "$WORK/src_host/Photos/2024/Summer" "$WORK/src_host/Music/Rock"
mkdir -p "$WORK/src_target/Photos/2024/Summer" "$WORK/src_target/Photos/2025" \
         "$WORK/src_target/Music/2024" "$WORK/src_target/Docs/Work" "$WORK/src_target/Archive"
echo "host a"     > "$WORK/src_host/Photos/2024/a.txt"
echo "host b"     > "$WORK/src_host/Photos/2024/Summer/b.txt"
echo "same bytes" > "$WORK/src_host/Music/Rock/shared.txt"
echo "target c"   > "$WORK/src_target/Photos/2024/c.txt"
echo "target d"   > "$WORK/src_target/Photos/2025/d.txt"
echo "target e"   > "$WORK/src_target/Photos/2024/Summer/e.txt"
echo "target f"   > "$WORK/src_target/Music/2024/f.txt"
echo "target g"   > "$WORK/src_target/Docs/Work/g.txt"
echo "same bytes" > "$WORK/src_target/Archive/shared.txt"

# Byte-identical files placed straight in the target library: add_untracked_files keeps them as two entries
mkdir -p "$WORK/target/Archive" "$WORK/target/Docs/Work"
echo "twin bytes" > "$WORK/target/Archive/dup1.txt"
echo "twin bytes" > "$WORK/target/Docs/Work/dup2.txt"

# --- TagStudio libraries ----------------------------------------------------------
"$TAGSTORE" copyfilestolibrary --library-dir "$WORK/host"   --files-dir "$WORK/src_host" --tag-directories   >>"$LOG" 2>&1
"$TAGSTORE" copyfilestolibrary --library-dir "$WORK/target" --files-dir "$WORK/src_target" --tag-directories >>"$LOG" 2>&1

# --- Merge twice: the second run must change nothing -----------------------------
first=$("$TAGSTORE" mergelibraries --host-library "$WORK/host" --target-library "$WORK/target" 2>>"$LOG" | tee -a "$LOG" | grep "^OK:")
echo "$first"
if [[ "$first" != *": 6 copied, 2 already present, 0 missing"* ]]; then
    echo "FAIL: first merge should copy 6 files and merge 2 duplicates (log: $LOG)"
    exit 1
fi
second=$("$TAGSTORE" mergelibraries --host-library "$WORK/host" --target-library "$WORK/target" 2>>"$LOG" | tee -a "$LOG" | grep "^OK:")
echo "$second"
if [[ "$second" != *": 0 copied, 8 already present, 0 missing"* ]]; then
    echo "FAIL: second merge was not idempotent (log: $LOG)"
    exit 1
fi

# --- Check the host ----------------------------------------------------------------
# TagStudio logs to stdout, so its lines are filtered out of the check's output
"$PYTHON" - "$WORK/host" 2>>"$LOG" <<'EOF' | grep -v "\[info" || { echo "FAIL: see $LOG"; exit 1; }
import sys
from pathlib import Path
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.constants import RESERVED_TAG_END

expected_tags = {
    "Photos", "Photos > 2024", "Photos > 2024 > Summer", "Photos > 2025",
    "Music", "Music > Rock", "Music > 2024",
    "Docs", "Docs > Work",
    "Archive",
}
# entry name field(s) -> tag paths on that entry (directory hierarchies tag the deepest folder)
expected_entries = {
    "a": {"Photos > 2024"},
    "b": {"Photos > 2024 > Summer"},
    "shared": {"Music > Rock", "Archive"},
    "c": {"Photos > 2024"},
    "d": {"Photos > 2025"},
    "e": {"Photos > 2024 > Summer"},
    "f": {"Music > 2024"},
    "g": {"Docs > Work"},
    # Each target entry brings its own name field
    "dup1/dup2": {"Archive", "Docs > Work"},
}

lib = Library()
lib.open_library(Path(sys.argv[1]))
tags = {}
for tag in lib.tags:
    if tag.id > RESERVED_TAG_END:
        tags[tag.id] = tag

def tag_path(tag_id: int) -> str:
    tag = tags[tag_id]
    parents = []
    for parent in tag.parent_tags:
        if parent.id > RESERVED_TAG_END:
            parents.append(parent.id)
    if len(parents) > 1:
        raise AssertionError(f"tag '{tag.name}' has several parents: {parents}")
    if parents:
        return tag_path(parents[0]) + " > " + tag.name
    return tag.name

actual_tags = []
for tag_id in tags:
    actual_tags.append(tag_path(tag_id))

actual_entries = {}
for entry in lib.all_entries(with_joins=True):
    # Every "name" field is kept, so a field duplicated by the merge shows up as "x/x"
    names = []
    for field in entry.fields:
        if field.name == "name":
            names.append(field.value)
    name = "/".join(sorted(names))
    entry_tags = set()
    for tag in entry.tags:
        entry_tags.add(tag_path(tag.id))
    if name in actual_entries:
        raise AssertionError(f"several entries are named '{name}'")
    actual_entries[name] = entry_tags
lib.close()

failed = False
if len(actual_tags) != len(set(actual_tags)):
    print(f"FAIL: duplicated tags: {sorted(actual_tags)}")
    failed = True
if set(actual_tags) != expected_tags:
    print(f"FAIL: tags\n  expected {sorted(expected_tags)}\n  actual   {sorted(actual_tags)}")
    failed = True
if actual_entries != expected_entries:
    print(f"FAIL: entries\n  expected {expected_entries}\n  actual   {actual_entries}")
    failed = True
if failed:
    sys.exit(1)
print(f"PASS: {len(actual_tags)} tags, {len(actual_entries)} entries")
EOF
