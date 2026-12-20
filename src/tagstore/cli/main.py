import hashlib
import shutil
from pathlib import Path
from tagstore.lib.LibraryUtils import HashIndex, LibUtils, TagGraph, MergeResult
from tagstore.lib.FileSystemUtils import FileSystemUtils
from tagstore.lib import B2S3Utils
from tagstudio.core.library.alchemy.enums import BrowsingState
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.constants import IGNORE_NAME, RESERVED_TAG_END, TS_FOLDER_NAME
import filecmp
import time
from datetime import datetime


from botocore.exceptions import BotoCoreError, ClientError
import click

# TODO Consider implementing a function to copy TagStudio entries from another .TagStudio directory if it exists in the target

class ExceptionHandlingGroup(click.Group):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (click.exceptions.Exit, click.Abort, click.ClickException):
            raise
        except Exception as e:
            click.echo(f"Error: {e}", err=True)
            ctx.exit(1)

# An unset shell variable (e.g. --library-dir=$TYPO) arrives as "", which Path() silently turns into "."
EMPTY_ARG_MESSAGE = "must not be empty (is the shell variable you passed set?)"

class NonEmptyText(click.ParamType):
    name = "text"

    def convert(self, value, param, ctx):
        if(not str(value).strip()):
            self.fail(EMPTY_ARG_MESSAGE, param, ctx)
        return str(value)

class NonEmptyPath(click.Path):
    def convert(self, value, param, ctx):
        if(not str(value).strip()):
            self.fail(EMPTY_ARG_MESSAGE, param, ctx)
        return super().convert(value, param, ctx)

# Resolved to absolute paths so the overlap checks in copyFilesToLibrary compare like with like
NEW_OR_EXISTING_DIR = NonEmptyPath(file_okay=False, resolve_path=True)
EXISTING_DIR = NonEmptyPath(exists=True, file_okay=False, resolve_path=True)
EXISTING_FILE = NonEmptyPath(exists=True, dir_okay=False, resolve_path=True)

@click.group(cls=ExceptionHandlingGroup)
def cli():
    pass

@cli.command
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
def verifyLibrary(library_dir: str):
    """Check that every file of the local library is in the bucket with the same SHA-1."""
    library_dir = Path(library_dir)
    if(not library_dir.exists() or not library_dir.is_dir()):
        raise FileNotFoundError(f"Library path does not exist or is not a directory: {library_dir}")
    db_path = library_dir / TS_FOLDER_NAME / "ts_library.sqlite"
    if(not db_path.is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no {TS_FOLDER_NAME}/ts_library.sqlite): {library_dir}")

    # Keys are library-relative POSIX paths, the same keys backupLibrary uploads under.
    # The library's own file_hash field is SHA-256, so SHA-1 is computed here to match the bucket.
    map_keysToSHA1: dict[str, str] = {}
    # Hashed before opening, since opening the library may write to its database
    for path in (db_path, library_dir / TS_FOLDER_NAME / IGNORE_NAME):
        if path.is_file():
            map_keysToSHA1[path.relative_to(library_dir).as_posix()] = FileSystemUtils.hash_file(path, "sha1")

    missing_locally: list[str] = []
    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        for entry in lib.all_entries():
            key = entry.path.as_posix()
            file = library_dir / entry.path
            if file.is_file():
                map_keysToSHA1[key] = FileSystemUtils.hash_file(file, "sha1")
            else:
                missing_locally.append(key)
    finally:
        lib.close()

    client, bucket = _connect()
    try:
        print("beginning verification by comparing hashes")
        result = B2S3Utils.check_hashes(bucket=bucket, map_keysToSHA1=map_keysToSHA1, client=client)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Checking hashes against '{bucket}' failed: {exc}") from exc

    for key in missing_locally:
        click.echo(f"MISSING LOCALLY: {key}")
    for key in result.missing:
        click.echo(f"MISSING IN BUCKET: {key}")
    for key in result.mismatched:
        click.echo(f"HASH MISMATCH: {key}")
    for key in result.unverifiable:
        click.echo(f"NO REMOTE SHA-1: {key}")

    click.echo(
        f"{len(result.matched)} matched, {len(result.mismatched)} mismatched, {len(result.missing)} missing in bucket, "
        f"{len(result.unverifiable)} without a remote SHA-1, {len(missing_locally)} missing locally"
    )
    if missing_locally or not result.is_ok():
        raise RuntimeError(f"Library '{library_dir}' does not match bucket '{bucket}'.")
    click.echo(f"OK: every file of '{library_dir}' is in '{bucket}' with the same SHA-1")

@cli.command()
@click.option("--library-dir", required=True, type=NEW_OR_EXISTING_DIR, help="Path to the library directory")
@click.option(
    "--override-existing",
    is_flag=True,
    default=False,
    help="Override existing files in the target.",
)
def cloneLibrary(library_dir: str, override_existing: bool):
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True)
    if(not library_dir.exists() or not library_dir.is_dir()):
        raise FileNotFoundError(f"Library path does not exist or is not a directory: {library_dir}")
    if(library_dir / ".TagStudio" / "ts_library.sqlite").exists() and not override_existing:
        raise FileExistsError(f"Library path already contains a TagStudio library: {library_dir}")

    client, bucket = _connect()

    # Pull cloud library to local library
    object_keys = B2S3Utils.list_object_keys(bucket, client)
    if not object_keys:
        raise FileNotFoundError(f"Bucket '{bucket}' is empty; nothing to clone.")
    for key in object_keys:
        B2S3Utils.download_file(bucket, key, library_dir / key, client)

    # Reconstruct tagstudio library
    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library after clone: {status.message}")
    finally:
        lib.close()

    # TODO Verify that thumbnails are regenerated
        # If not, create a new method to do so

    click.echo(f"OK: cloned {len(object_keys)} object(s) from '{bucket}' into '{library_dir}'")

# TODO? Keep a ledger of all changes; only push affected files
# TODO? Parallelize uploads/downloads with threads
@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option(
    "--override-existing",
    is_flag=True,
    default=False,
    help="Override existing files in the target.",
)
@click.option(
    "--clear-bucket",
    is_flag=True,
    default=False,
    help="Clear the bucket before uploading.",
)
@click.option(
    "--time-cutoff",
    default=None,
    type=click.DateTime(),
    help="Do not upload files last modified before this local date and time (e.g. 2026-11-30 or 2026-11-30T18:00:00).",
)
def backupLibrary(library_dir: str, override_existing: bool, clear_bucket: bool, time_cutoff: datetime):

    # backupStarted_unixTime = int(time.time())

    library_dir = Path(library_dir)
    if(not library_dir.exists() or not library_dir.is_dir()):
        raise FileNotFoundError(f"Library path does not exist or is not a directory: {library_dir}")
    if(clear_bucket and time_cutoff is not None):
        raise ValueError("--clear-bucket and --time-cutoff cannot be combined: files older than the cutoff would be deleted from the bucket and not uploaded again.")

    client, bucket = _connect()

    object_keys = set(B2S3Utils.list_object_keys(bucket, client))
    if(clear_bucket):
        for key in object_keys:
            B2S3Utils.delete_object(bucket, key, client)
        click.echo(f"OK: cleared {len(object_keys)} object(s) from '{bucket}'")
        object_keys = []

    # Push local library to the cloud bucket
    thumbs_dir = library_dir / ".TagStudio" / "thumbs"
    files = [
        file for file in library_dir.rglob("*")
        if file.is_file() and not file.is_relative_to(thumbs_dir)  
    ]

    skipped: list[Path] = []
    for file in files:
        key = file.relative_to(library_dir).as_posix()
        file_datetime = datetime.fromtimestamp(file.stat().st_mtime)
        is_db_file = ".TagStudio" in file.relative_to(library_dir).parts
        if not is_db_file and time_cutoff is not None and file_datetime < time_cutoff:
            print(f"skipping file {key}: last modified {file_datetime:%Y-%m-%d %H:%M:%S}, before the cutoff")
            skipped.append(file)
            continue
        if not is_db_file and not override_existing and key in object_keys:
            print(f"skipping file {key}: file already exists in the backup")
            skipped.append(file)
            continue
        print(f"uploading file {key}")
        # Hashed in chunks, so large files are not read into memory at once
        file_hash_sha1 = FileSystemUtils.hash_file(file, "sha1")
        B2S3Utils.upload_file(bucket, key, file, client, file_hash_sha1=file_hash_sha1)

    click.echo(f"OK: backed up {len(files) - len(skipped)} file(s) from '{library_dir}' to '{bucket}'; skipped {len(skipped)}")

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--files-dir", required=True, type=EXISTING_DIR, help="Path to the files directory")
@click.option("--strict", is_flag=True, default=False, help="Check file contents, not just hashes")
@click.option("--duplicates-file", default=None, type=NonEmptyPath(dir_okay=False, resolve_path=True), help="Write the paths of files already in the library to this file, one per line (overwritten)")
@click.option("--uniques-file", default=None, type=NonEmptyPath(dir_okay=False, resolve_path=True), help="Write the paths of files not in the library to this file, one per line (overwritten)")
def checkFiles(library_dir: str, files_dir: str, strict: bool, duplicates_file: str | None, uniques_file: str | None) -> None:
    library_dir: Path = Path(library_dir)
    files_dir: Path = Path(files_dir)

    if(not library_dir.exists() or not library_dir.is_dir()):
        raise FileNotFoundError(f"Library path does not exist or is not a directory: {library_dir}")
    if(not files_dir.exists() or not files_dir.is_dir()):
        raise FileNotFoundError(f"Files path does not exist or is not a directory: {files_dir}")
    if(library_dir == files_dir):
        raise ValueError("Library path and files path cannot be the same.")
    if(library_dir in files_dir.parents):
        raise ValueError("Library path cannot be a parent of files path.")
    if(files_dir in library_dir.parents):
        raise ValueError("Files path cannot be a parent of library path.")

    duplicates = []
    uniques = []

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")

        # Read the library once: every file hash and the entries holding it
        hashIndex = HashIndex.from_library(lib)

        for file in files_dir.rglob("*"):

            if file.is_file() and ".TagStudio" not in file.parts:
                file_hash = FileSystemUtils.hash_file(file)

                entryPath: Path | None = None
                for candidate in hashIndex.get(file_hash):
                    # Distinct files can share a hash, so --strict also compares the file bytestreams
                    colliding_path = lib.library_dir / candidate.path
                    if not strict or (colliding_path.exists() and filecmp.cmp(file, colliding_path, shallow=False)):
                        entryPath = candidate.path
                        break

                if entryPath is not None: 
                    click.echo(f"File {file} is a duplicate of the library file {entryPath}")
                    duplicates.append(file)
                else:
                    click.echo(f"File {file} is not a duplicate of any library file")
                    uniques.append(file)
    finally:
        lib.close()
        print("Library closed successfully.")

    print(f"{len(duplicates)} files duplicated. {len(uniques)} files unique.")

    # Written only once every file has been checked, so a failed run leaves the previous lists in place
    for output, paths in ((duplicates_file, duplicates), (uniques_file, uniques)):
        if output is None:
            continue
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w") as f:
            for path in paths:
                f.write(f"{path}\n")
        click.echo(f"OK: wrote {len(paths)} path(s) to '{output}'")

@cli.command()
@click.option("--library-dir", required=True, type=NEW_OR_EXISTING_DIR, help="Path to the library directory")
@click.option("--files-dir", required=True, type=EXISTING_DIR, help="Path to the files directory")
@click.option("--delete-source", is_flag=True, default=False, help="Delete source files after copying")
@click.option("--tag-directories", is_flag=True, default=False, help="Use the directory paths as tag heirarchies for each file within the files-dir directory")
def copyFilesToLibrary(library_dir: str, files_dir: str, delete_source: bool, tag_directories: bool) -> None:
    library_dir: Path = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True)
    files_dir: Path = Path(files_dir)

    if(not library_dir.exists() or not library_dir.is_dir()):
        raise FileNotFoundError(f"Library path does not exist or is not a directory: {library_dir}")
    if(not files_dir.exists() or not files_dir.is_dir()):
        raise FileNotFoundError(f"Files path does not exist or is not a directory: {files_dir}")
    if(library_dir == files_dir):
        raise ValueError("Library path and files path cannot be the same.")
    if(library_dir in files_dir.parents):
        raise ValueError("Library path cannot be a parent of files path.")
    if(files_dir in library_dir.parents):
        raise ValueError("Files path cannot be a parent of library path.")

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")

        lib_hash_initial = FileSystemUtils.hash_file(library_dir / ".TagStudio" / "ts_library.sqlite")

        LibUtils.add_untracked_files(lib)

        # Built once and kept current by the calls below, so it is not rebuilt for every file
        tagGraph = TagGraph.from_library(lib)

        LibUtils.flatten_library(tagGraph)

        # Built after flattening, which renames files, and kept current by upload_file
        hashIndex = HashIndex.from_library(lib)

        for file in files_dir.rglob("*"):
            # NOTE: This does not upload metadata files from other libraries
            if file.is_file() and ".TagStudio" not in file.parts:
                lib_file: Path = LibUtils.upload_file(tagGraph, hashIndex, files_dir, file, tag_directories)

                FileSystemUtils.validate_file(file, lib_file)
                if delete_source:
                    file.unlink(missing_ok=True)
    finally:
        lib.close()
    print("Library closed successfully.")

    FileSystemUtils.remove_empty_directories(library_dir)
    FileSystemUtils.remove_empty_directories(files_dir)

    lib_hash_final = FileSystemUtils.hash_file(library_dir / ".TagStudio" / "ts_library.sqlite")
    print(f"Library hash (initial): {lib_hash_initial}")
    print(f"Library hash (final): {lib_hash_final}")
    if(lib_hash_initial == lib_hash_final):
        print("Library operations were probably idempotent.")

# The --delete-all-children option is declared on the command, but removeTagFromLibrary(library_dir, tag_id) has no parameter for it and doesn't implement it. Without
#   the flag, the command removes only tag 1000 and leaves its children and entries alone.

#   If you want me to implement the flag, I need three answers, because the help text ("Delete all tags and entries that are children of the target tag") covers things
#   that can't be undone:
#   1. Tags: should it remove every descendant, or only the direct children? And what about a descendant that also has a parent outside tag 1000's tree?
#   2. Entries: should it delete the entries tagged with those tags from the library, or only remove the tags from them?
#   3. Files: if entries are deleted, should their files on disk be deleted too?


@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--tag-id", required=True, type=int, help="ID of the tag to remove (see listalltags)")
@click.option(
    "--delete-all-children",
    is_flag=True,
    default=False,
    help="Delete all tags and entries that are children of the target tag",
)
def removeTagFromLibrary(library_dir: str, tag_id: int, delete_all_children: bool) -> None:
    """
    Remove a tag from the library and all of its entries and files.
    
    With delete_all_children, the same operation is performed on each child tag.
    """
    library_dir = Path(library_dir)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")
    if(tag_id <= RESERVED_TAG_END):
        raise ValueError(f"Tag ID {tag_id} is a built-in tag and cannot be removed.")

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")

        tag = lib.get_tag(tag_id)
        if tag is None:
            raise ValueError(f"Tag with ID {tag_id} does not exist in the library.")

        tag_ids: list[int] = [tag_id]
        if(delete_all_children):
            # Every descendant goes, including ones that also have parents outside this tag's tree
            tag_ids.extend(sorted(TagGraph.from_library(lib).get_descendants(tag_id)))

        # Collect the entries before the tags are removed, since removing a tag also removes its entry links
        entry_ids = LibUtils.get_taggedEntryIds(lib, tag_ids)
        deleted_files = LibUtils.delete_entries(lib, entry_ids)

        for remove_id in tag_ids:
            # TODO?: Maybe make a TagGraph method for removing a tag if deletion is required in other methods so this logic isn't repeated
            # Also drops the tag's aliases and parent/child links
            if not lib.remove_tag(remove_id):
                raise RuntimeError(f"Failed to remove tag ID {remove_id}.")
    finally:
        lib.close()

    click.echo(
        f"OK: removed tag '{tag.name}' (ID {tag_id}) and {len(tag_ids) - 1} descendant tag(s); "
        f"deleted {len(entry_ids)} entries and {len(deleted_files)} files."
    )

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
def listAllTags(library_dir: str) -> None:
    library_dir = Path(library_dir)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        for tag in lib.tags:
            click.echo(f"{tag.name}: {tag.id}")
    finally:
        lib.close()

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--query", required=True, type=NonEmptyText(), help="TagStudio search query, as typed in TagStudio's search bar (e.g. 'Photos and not 2024')")
@click.option("--output", required=True, type=NonEmptyPath(dir_okay=False, resolve_path=True), help="File of entry IDs, one per line; IDs already in it are kept")
@click.option("--include-hidden", is_flag=True, default=False, help="Also match entries with a hidden tag (TagStudio leaves them out by default)")
def searchEntries(library_dir: str, query: str, output: str, include_hidden: bool) -> None:
    """Add the IDs of every entry matching a TagStudio search to a file of entry IDs (the format exportentries reads)."""
    library_dir = Path(library_dir)
    output = Path(output)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")

    # Read the existing IDs first, so a malformed file is reported before the library is searched
    entry_ids: set[int] = set()
    if output.exists():
        for line_number, line in enumerate(output.read_text().splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            if not line.isdigit():
                raise ValueError(f"{output}, line {line_number}: not an entry ID: '{line}'")
            entry_ids.add(int(line))
    existing_count = len(entry_ids)

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        search = BrowsingState.from_search_query(query)
        search.show_hidden_entries = include_hidden
        # page_size=None returns every match instead of one page
        result = lib.search_library(search, page_size=None)
    finally:
        lib.close()

    entry_ids.update(result.ids)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w") as f:
        for entry_id in sorted(entry_ids):
            f.write(f"{entry_id}\n")

    click.echo(
        f"OK: {len(result.ids)} entries match '{query}'; {len(entry_ids) - existing_count} new. "
        f"'{output}' now lists {len(entry_ids)} entries."
    )

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--entry-ids-file", required=True, type=EXISTING_FILE, help="File of entry IDs, one per line; rewritten in place")
def cleanEntryIds(library_dir: str, entry_ids_file: str) -> None:
    """
    Clean a file of entry IDs: drop lines that are not IDs, repeated IDs, and IDs of entries not in the library.

    The file is rewritten sorted, one ID per line. Every dropped line is printed.
    """
    library_dir = Path(library_dir)
    entry_ids_file = Path(entry_ids_file)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")

    entry_ids: set[int] = set()
    not_ids = 0
    for line_number, line in enumerate(entry_ids_file.read_text().splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if not line.isdigit():
            click.echo(f"dropped line {line_number}: not an entry ID: '{line}'")
            not_ids += 1
            continue
        entry_ids.add(int(line))

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        existing_ids = LibUtils.get_existingEntryIds(lib, entry_ids)
    finally:
        lib.close()

    for entry_id in sorted(entry_ids - existing_ids):
        click.echo(f"dropped entry ID {entry_id}: not in the library")

    with entry_ids_file.open("w") as f:
        for entry_id in sorted(existing_ids):
            f.write(f"{entry_id}\n")

    click.echo(
        f"OK: '{entry_ids_file}' now lists {len(existing_ids)} entries; dropped {len(entry_ids - existing_ids)} not in the library "
        f"and {not_ids} lines that were not IDs."
    )

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--entry-ids-file", required=True, type=EXISTING_FILE, help="File with one entry ID per line; blank lines are ignored")
@click.option("--output", required=True, type=NonEmptyPath(dir_okay=False, resolve_path=True), help="ZIP file to write")
@click.option("--override-existing", is_flag=True, default=False, help="Overwrite the ZIP file if it already exists")
def exportEntries(library_dir: str, entry_ids_file: str, output: str, override_existing: bool) -> None:
    """
    Export entries' files to a ZIP file, named by their "name" field, with a manifest.json of their tags and fields.

    Nothing is written if any entry is missing, has no file, or would share a name with another in the ZIP.
    """
    library_dir = Path(library_dir)
    output = Path(output)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")
    if(output.exists() and not override_existing):
        raise FileExistsError(f"Output file already exists: {output}. Use --override-existing to overwrite it.")
    if(output.is_relative_to(library_dir)):
        raise ValueError("Output file cannot be inside the library.")

    # Read the IDs in file order; an ID listed twice is exported once
    entry_ids: list[int] = []
    for line_number, line in enumerate(Path(entry_ids_file).read_text().splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if not line.isdigit():
            raise ValueError(f"{entry_ids_file}, line {line_number}: not an entry ID: '{line}'")
        if int(line) not in entry_ids:
            entry_ids.append(int(line))
    if not entry_ids:
        raise ValueError(f"No entry IDs in {entry_ids_file}.")

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        exported = LibUtils.export_entries(TagGraph.from_library(lib), entry_ids, output)
    finally:
        lib.close()

    click.echo(f"OK: exported {exported} entries from '{library_dir}' to '{output}'")

@cli.command()
@click.option("--library-dir", required=True, type=EXISTING_DIR, help="Path to the library directory")
@click.option("--output", required=True, type=NonEmptyPath(dir_okay=False, resolve_path=True), help="Image file to write; the format comes from the suffix (e.g. .svg, .png)")
def drawTagGraph(library_dir: str, output: str) -> None:
    """Render the library's tag graph to an image with Graphviz."""
    library_dir = Path(library_dir)
    output = Path(output)
    if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
        raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")
    if(shutil.which("dot") is None):
        raise FileNotFoundError("Graphviz is not installed (no 'dot' command on PATH).")

    lib = Library()
    try:
        status = lib.open_library(library_dir)
        if not status.success:
            raise RuntimeError(f"Failed to open library: {status.message}")
        graph = TagGraph.from_library(lib)
    finally:
        lib.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    graph.draw(output)
    click.echo(f"OK: drew {len(graph.get_tagIds())} tag(s) from '{library_dir}' to '{output}'")


# TODO: Declare as a local filesystem operation
@cli.command()
@click.option("--host-library", required=True, type=EXISTING_DIR, help="Path to the library that receives the merge")
@click.option("--target-library", required=True, type=EXISTING_DIR, help="Path to the library merged into the host")
@click.option(
    "--delete-target",
    is_flag=True,
    default=False,
    help="Delete the target library once all of its entries are in the host.",
)
def mergeLibraries(host_library: str, target_library: str, delete_target: bool) -> None:
    """Merge the target library's files, fields, and tags into the host library."""
    host_dir = Path(host_library)
    target_dir = Path(target_library)

    if(host_dir == target_dir):
        raise ValueError("Host library and target library cannot be the same.")
    if(host_dir in target_dir.parents):
        raise ValueError("Host library cannot be a parent of target library.")
    if(target_dir in host_dir.parents):
        raise ValueError("Target library cannot be a parent of host library.")
    # Library.open_library() creates a new library when none exists; only merge real ones
    for library_dir in (host_dir, target_dir):
        if(not (library_dir / ".TagStudio" / "ts_library.sqlite").is_file()):
            raise FileNotFoundError(f"Not a TagStudio library (no .TagStudio/ts_library.sqlite): {library_dir}")

    host = Library()
    target = Library()

    try:
        for lib, library_dir in ((host, host_dir), (target, target_dir)):
            status = lib.open_library(library_dir)
            if not status.success:
                raise RuntimeError(f"Failed to open library {library_dir}: {status.message}")

        mergeResult: MergeResult = LibUtils.merge_library(host, target)
    finally:
        host.close()
        target.close()

    click.echo(
        f"OK: merged '{target_dir}' into '{host_dir}': {len(mergeResult.copied)} copied, "
        f"{len(mergeResult.deduplicated)} already present, {len(mergeResult.missing)} missing on disk"
    )

    if not delete_target:
        return
    if mergeResult.missing:
        raise RuntimeError(
            f"Not deleting target: {len(mergeResult.missing)} entries had no file on disk, so their tags and fields would be lost. Fix or remove them in '{target_dir}' first."
        )

    for file in mergeResult.copied + mergeResult.deduplicated:
        file.unlink()
    shutil.rmtree(target_dir / ".TagStudio")
    FileSystemUtils.remove_empty_directories(target_dir)

    leftovers = list(target_dir.rglob("*"))
    if leftovers:
        click.echo(f"Kept '{target_dir}': {len(leftovers)} non-library item(s) remain (e.g. {leftovers[0]})")
    else:
        target_dir.rmdir()
        click.echo(f"OK: deleted target library '{target_dir}'")


# ---------------------------------------------------------------------------
# Backblaze B2 (S3-compatible API) operations
#
# Adapted from https://github.com/backblaze-b2-samples/b2-python-s3-sample/
# All configuration is read from the .env file (see ./.env) - no CLI options:
#   BUCKET_ENDPOINT, KEY_ID, APPLICATION_KEY, BUCKET_NAME
# ---------------------------------------------------------------------------


def _connect():
    """Return (client, bucket_name) built entirely from the .env file."""
    creds = B2S3Utils.B2Credentials.from_env()
    bucket = B2S3Utils.bucket_from_env()
    return B2S3Utils.get_b2_client(creds), bucket


@cli.group()
def b2() -> None:
    """Authenticate to and sync against the Backblaze B2 bucket from .env."""


@b2.command("auth")
def b2_auth() -> None:
    """Verify the .env credentials can reach the configured bucket."""
    creds = B2S3Utils.B2Credentials.from_env()
    bucket = B2S3Utils.bucket_from_env()
    try:
        B2S3Utils.authenticate(bucket, creds)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Authentication to '{bucket}' failed: {exc}") from exc
    click.echo(f"OK: authenticated to '{bucket}' via {creds.endpoint}")


@b2.command("list")
def b2_list() -> None:
    """List object keys with size / mtime / md5 for the configured bucket."""
    client, bucket = _connect()
    try:
        rows = B2S3Utils.list_object_metadata(bucket, client)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Listing '{bucket}' failed: {exc}") from exc
    print(f"{'Last Modified':<20}  {'Size':>12}  {'MD5':<32}  Key")
    print("-" * 80)
    # TODO: Fixed-size print
    for row in rows:
        click.echo(f"{row.last_modified:%Y-%m-%d %H:%M:%S}  {row.size:>12d}  {row.md5}  {row.key}")
    click.echo(f"\n{bucket}: {len(rows)} object(s)", err=True)

@b2.command("upload")
@click.option("--file-path", required=True, type=EXISTING_FILE, help="Path to the file to upload")
@click.option(
    "--replace-all-versions",
    is_flag=True,
    default=False,
    help="After uploading, permanently delete every other version of this key.",
)
def b2_upload(file_path: str, replace_all_versions: bool) -> None:
    """Upload a file to the configured bucket."""

    client, bucket = _connect()
    try:
        result = B2S3Utils.upload_file(
            bucket=bucket,
            key=Path(file_path).name,
            src=Path(file_path),
            client=client,
            content_type=None, # TODO: Maybe pull from tagstudio's set of known content types?
            file_hash_sha1=hashlib.sha1(Path(file_path).read_bytes()).hexdigest(),
            metadata=None,
            prune_old_versions=replace_all_versions,
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Uploading '{file_path}' to '{bucket}' failed: {exc}") from exc
    click.echo(f"OK: uploaded '{file_path}' to '{bucket}' (version {result.version_id})")

@b2.command("delete")
@click.option("--key", required=True, type=NonEmptyText(), help="Key of the file to delete")
def b2_delete(key: str) -> None:
    """Delete a file from the configured bucket.

    On a versioned bucket (B2's default) this hides the current version behind
    a delete marker rather than erasing history - see "delete-all-versions" to
    remove every version permanently.
    """

    client, bucket = _connect()
    try:
        B2S3Utils.delete_object(
            bucket=bucket,
            key=key,
            client=client
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Deleting '{key}' from '{bucket}' failed: {exc}") from exc
    click.echo(f"OK: deleted '{key}' from '{bucket}'")

@b2.command("versions")
@click.option("--key", default=None, type=NonEmptyText(), help="Only show versions of this exact key (default: every key).")
def b2_versions(key: str | None) -> None:
    """List every stored version (and delete marker) of objects in the bucket."""

    client, bucket = _connect()
    try:
        versions = B2S3Utils.list_object_versions(bucket, client, prefix=key or "")
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Listing versions in '{bucket}' failed: {exc}") from exc
    if key:
        versions = [v for v in versions if v.key == key]
    print(f"{'Last Modified':<20}  {'Latest':<6}  {'Size':>12}  {'MD5':<32}  {'Version ID':<40}  Key")
    print("-" * 130)
    for v in versions:
        size = f"{v.size:>12d}" if v.size is not None else f"{'(deleted)':>12}"
        click.echo(
            f"{v.last_modified:%Y-%m-%d %H:%M:%S}  {'yes' if v.is_latest else 'no':<6}  "
            f"{size}  {(v.md5 or ''):<32}  {v.version_id:<40}  {v.key}"
        )
    click.echo(f"\n{bucket}: {len(versions)} version(s)", err=True)

@b2.command("delete-version")
@click.option("--key", required=True, type=NonEmptyText(), help="Key of the object")
@click.option("--version-id", required=True, type=NonEmptyText(), help="Specific version id to delete (see 'b2 versions')")
def b2_delete_version(key: str, version_id: str) -> None:
    """Permanently delete one specific version of an object."""

    client, bucket = _connect()
    try:
        B2S3Utils.delete_object_version(bucket=bucket, key=key, version_id=version_id, client=client)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(
            f"Deleting version '{version_id}' of '{key}' from '{bucket}' failed: {exc}"
        ) from exc
    click.echo(f"OK: deleted version '{version_id}' of '{key}' from '{bucket}'")

@b2.command("delete-all-versions")
@click.option("--key", required=True, type=NonEmptyText(), help="Key of the object to remove completely")
def b2_delete_all_versions(key: str) -> None:
    """Permanently delete every version and delete marker of an object."""

    client, bucket = _connect()
    try:
        count = B2S3Utils.delete_all_versions(bucket=bucket, key=key, client=client)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Deleting all versions of '{key}' from '{bucket}' failed: {exc}") from exc
    click.echo(f"OK: deleted {count} version(s) of '{key}' from '{bucket}'")