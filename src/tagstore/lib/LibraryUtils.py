from pathlib import Path
import filecmp
import shutil
from turtle import update
import rustworkx as rx
from rustworkx.visualization import graphviz_draw
import b2sdk.v2 as b2
from tagstore.lib.TimeFormats import get_time
from tagstore.lib.FileSystemUtils import FileSystemUtils
from tagstudio.core.library.alchemy.fields import TextField
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.models import Tag
from tagstudio.core.constants import RESERVED_TAG_END
from datetime import datetime as dt
from tagstudio.core.library.alchemy.models import Entry
import more_itertools

# TODO: Add a mode to that applies tags as a set rather than a lineage (Squash)

# TODO: Flatten most of this code. There are way too many deep indentations.

# TODO: Standardize nomenclature for "host" vs "target" vs "source" libraries. The current code is inconsistent and confusing.
# TODO: Separate terms for graph and tagGraph.

class TagGraph:
    """
    Directed graph of tags with parent -> child edges, backed by a rustworkx PyDiGraph.

    Tags are addressed by tag id. Node indices are private.
    Built-in tags (id <= RESERVED_TAG_END) are excluded from graph operations.
    """

    def __init__(self) -> None:
        # Node data is the Tag itself
        self.graph: rx.PyDiGraph = rx.PyDiGraph(multigraph=False)
        self.map_ids: dict[int, int] = {} # maps TagGraph IDs to PyDiGraph node IDs
        self.reserved_parents: dict[int, set[int]] = {} # maps TagGraph IDs to their reserved tag parents

    @staticmethod
    def from_library(lib: Library) -> "TagGraph":
        tagGraph = TagGraph()
        tags: list[Tag] = []
        for tag in lib.tags:
            if tag.id > RESERVED_TAG_END:
                tags.append(tag)
        for tag in tags:
            tagGraph.add_tag(tag)
        for tag in tags:
            for parent in tag.parent_tags:
                tagGraph.add_edge(parent.id, tag.id)
        return tagGraph

    def get_tag(self, tag_id: int) -> Tag:
        return self.graph[self.map_ids[tag_id]]

    def get_tagIds(self) -> list[int]:
        return list(self.map_ids)

    def get_roots(self) -> list[int]:
        roots: list[int] = []
        for node in self.graph.node_indices():
            if self.graph.in_degree(node) == 0:
                roots.append(self.graph[node].id)
        return roots

    def get_rootByName(self, name: str) -> int | None:
        matches: list[int] = []
        for tag_id in self.get_roots():
            if self.get_tag(tag_id).name == name:
                matches.append(tag_id)
        return more_itertools.only(matches, too_long=ValueError(f"Several root tags are named '{name}'"))

    def get_childByName(self, parent_id: int, name: str) -> int | None:
        matches: list[int] = []
        for tag_id in self.get_children(parent_id):
            if self.get_tag(tag_id).name == name:
                matches.append(tag_id)
        return more_itertools.only(matches, too_long=ValueError(f"Tag {parent_id} has several children named '{name}'"))

    def add_tag(self, tag: Tag) -> None:
        if tag.id in self.map_ids:
            return
        self.map_ids[tag.id] = self.graph.add_node(tag)
        self.reserved_parents[tag.id] = set()

    def add_edge(self, parent_id: int, child_id: int) -> None:
        if parent_id <= RESERVED_TAG_END:
            self.reserved_parents[child_id].add(parent_id)
        else:
            self.graph.add_edge(self.map_ids[parent_id], self.map_ids[child_id], None)

    def has_edge(self, parent_id: int, child_id: int) -> bool:
        if parent_id <= RESERVED_TAG_END:
            return parent_id in self.reserved_parents[child_id]
        return self.graph.has_edge(self.map_ids[parent_id], self.map_ids[child_id])

    def get_parents(self, tag_id: int) -> list[int]:
        parents: list[int] = []
        for node in self.graph.predecessor_indices(self.map_ids[tag_id]):
            parents.append(self.graph[node].id)
        return parents

    def get_children(self, tag_id: int) -> list[int]:
        children: list[int] = []
        for node in self.graph.successor_indices(self.map_ids[tag_id]):
            children.append(self.graph[node].id)
        return children

    def get_components(self) -> list["TagGraph"]:
        """Split into weakly-connected subgraphs."""
        graphs: list[TagGraph] = []
        for nodes in rx.weakly_connected_components(self.graph):
            graph = TagGraph()
            # subgraph() renumbers nodes, so rebuild map_ids from the Tags it carries
            graph.graph = self.graph.subgraph(list(nodes))
            for node in graph.graph.node_indices():
                tag_id = graph.graph[node].id
                graph.map_ids[tag_id] = node
                graph.reserved_parents[tag_id] = set(self.reserved_parents[tag_id])
            graphs.append(graph)
        return graphs

    def draw(self, path: Path) -> None:
        """Render the graph to an image with Graphviz; the format follows the file suffix."""
        def get_nodeAttributes(tag: Tag) -> dict[str, str]:
            return {"label": tag.name}

        graphviz_draw(
            self.graph,
            node_attr_fn=get_nodeAttributes,
            filename=str(path),
            image_type=path.suffix.lstrip(".") or None,
        )

    def map_to(self, host: Library, host_graph: "TagGraph", source: Library) -> dict[int, int]:
        """
        Map every tag of this graph to a host tag id, creating host tags as needed.

        For each weakly-connected tag graph with a root tag, as many of the tags from the root-down are mapped to the host library.
        If a child already exists under a previously mapped parent, it is mapped to that existing tag. If a child does not exist under the mapped parent, it is created in the host library and mapped to that new tag.

        If a tag graph does not have a root tag, its tags are duplicated into the host library without any attempt to map to the host tags.

        Tags that cannot be reached from a root (e.g. a cycle with no root above it) are also duplicated.
        host_graph is updated with every created tag and link.
        """
        tag_map: dict[int, int] = {}

        reachable: set[int] = set()
        for root_id in self.get_roots():
            reachable.add(root_id)
            for node in rx.descendants(self.graph, self.map_ids[root_id]):
                reachable.add(self.graph[node].id)


        # Collapse SCC into nodes, then use topological ordering to search roots and parents first
        condensed = rx.condensation(self.graph)
        for component in rx.topological_sort(condensed):
            members: set[int] = set()
            for tag in condensed[component]:
                members.add(tag.id)
            if members.isdisjoint(reachable):
                continue

            # BFS walk the current SCC, entering from some parent.
            queue: list[int] = []
            if len(members) == 1: queue = list(members)
            else:
                for tag_id in members:
                    if self._has_mapped_parent(tag_id, tag_map):
                        queue.append(tag_id)
            queued = set(queue)
            while queue:
                tag_id = queue.pop(0)
                self._map_tag(host, host_graph, source, tag_id, tag_map)
                for child_id in self.get_children(tag_id):
                    if child_id in members and child_id not in queued:
                        queued.add(child_id)
                        queue.append(child_id)

        unreachable: list[int] = []
        for tag_id in self.get_tagIds():
            if tag_id not in tag_map:
                unreachable.append(tag_id)
        for tag_id in unreachable:
            tag_map[tag_id] = self._copy_tag(host, host_graph, source, tag_id)
        for tag_id in unreachable:
            self._link_parents(host, host_graph, tag_id, tag_map)

        # Links to parents mapped after their child (cycles) are added now
        for tag_id in self.get_tagIds():
            self._link_parents(host, host_graph, tag_id, tag_map)

        return tag_map

    # TODO
    # absorb(self, other: "TagGraph") -> None:
    #     """Add all tags and edges from another TagGraph into this one."""
    #     for all t in tags in other from roots down:
    #         if t into self is clean, kill t
    #         else create t
    #     update self
    #     return self.dirtyTags()

    # TODO
    # unionChildren(self, tag, name) -> None:
    #     """combine all children of tag with the name `name` into a single child with aggregated properties (children, aliases)"""
    #     childrenChildren = []
    #     for all c in children(tag) where c.name == name:
    #         childrenChildren += children(c)
    #         deleteTag(c)
    #     newChild = add_child(tag, name, childrenChildren)

    # TODO
    # unionParents(self, tag, name) -> None:
    #     """combine all parents of tag with the name `name` into a single parent with aggregated properties (parents, children, aliases)"""
    #     parentsParents = []
    #     parentsChildren = []
    #     for all p in parents(tag) where p.name == name:
    #         parentsParents += parents(p)
    #         parentsChildren += children(p)
    #         deleteTag(p)
    #     newParent = add_parent(tag, name, parentsParents, parentsChildren)

    def _has_mapped_parent(self, tag_id: int, tag_map: dict[int, int]) -> bool:
        for parent_id in self.get_parents(tag_id):
            if parent_id in tag_map:
                return True
        return False

    def _map_tag(self, host: Library, host_graph: "TagGraph", source: Library, tag_id: int, tag_map: dict[int, int]) -> None:
        name = self.get_tag(tag_id).name
        mapped_parents: list[int] = []
        for parent_id in self.get_parents(tag_id):
            if parent_id in tag_map:
                mapped_parents.append(tag_map[parent_id])

        if mapped_parents:
            # Parents can share one child, so only distinct host tags count as separate matches
            matches: set[int] = set()
            for host_parent_id in mapped_parents:
                host_child_id = host_graph.get_childByName(host_parent_id, name)
                if host_child_id is not None:
                    matches.add(host_child_id)
            match = more_itertools.only(matches, too_long=ValueError(f"Tag '{name}' matches several host tags under its parents"))
        else:
            match = host_graph.get_rootByName(name)

        if match is not None: tag_map[tag_id] = match
        else: tag_map[tag_id] = self._copy_tag(host, host_graph, source, tag_id)

        # Link before mapping children so siblings can match against this tag
        self._link_parents(host, host_graph, tag_id, tag_map)

    def _link_parents(self, host: Library, host_graph: "TagGraph", tag_id: int, tag_map: dict[int, int]) -> None:
        host_id = tag_map[tag_id]
        host_parent_ids: list[int] = []
        for parent_id in self.get_parents(tag_id):
            if parent_id in tag_map:
                host_parent_ids.append(tag_map[parent_id])
        host_parent_ids.extend(self.reserved_parents[tag_id])

        for host_parent_id in host_parent_ids:
            if host_parent_id == host_id or host_graph.has_edge(host_parent_id, host_id):
                continue
            if host.add_parent_tag(host_parent_id, host_id):
                host_graph.add_edge(host_parent_id, host_id)

    def _copy_tag(self, host: Library, host_graph: "TagGraph", source: Library, tag_id: int) -> int:
        # source.tags does not load aliases, so fetch the full tag
        tag = source.get_tag(tag_id) or self.get_tag(tag_id)
        has_color = tag.color_slug is not None and host.get_tag_color(tag.color_slug, tag.color_namespace) is not None
        new_tag = host.add_tag(Tag(
            name=tag.name,
            shorthand=tag.shorthand,
            icon=tag.icon,
            color_namespace=tag.color_namespace if has_color else None,
            color_slug=tag.color_slug if has_color else None,
            is_category=tag.is_category,
            is_hidden=tag.is_hidden,
        ))
        if new_tag is None:
            raise RuntimeError(f"Failed to create tag '{tag.name}' in host library")
        # add_tag(aliases=...) inserts them before they have a tag id, so add them afterwards
        for alias in tag.aliases:
            host.add_alias(alias.name, new_tag.id)
        host_graph.add_tag(new_tag)
        print(f"created tag '{tag.name}' in host library")
        return new_tag.id

class fs_driver_local:
    # Implement local filesystem driver for uploading files to a local directory

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir

    def upload(self, local_path: Path, remote_path: str) -> None:
        destination = self.root_dir / remote_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, destination)

    def fetch_metadata(self) -> dict[str, dict]:
        metadata = {}
        for file in self.root_dir.rglob("*"):
            if file.is_file():
                metadata[file.relative_to(self.root_dir).as_posix()] = {
                    "size": file.stat().st_size,
                    "modified_time": file.stat().st_mtime,
                }
        return metadata

class fs_driver_B2:
    # Implement Backblaze B2 driver for uploading files to B2 cloud storage

    def __init__(self, key_id: str, app_key: str, bucket_name: str) -> None:
        self.key_id = key_id
        self.app_key = app_key
        self.bucket_name = bucket_name
        self.bucket: b2.Bucket | None = None
        self.metadata_cache: dict[str, b2.FileVersion] = {}

    def auth(self) -> b2.Bucket:
        info = b2.InMemoryAccountInfo()
        api = b2.B2Api(info)
        api.authorize_account("production", self.key_id, self.app_key)
        self.bucket = api.get_bucket_by_name(self.bucket_name)
        return self.bucket

    def upload(self, local_path: Path, remote_path: str) -> None:
        if self.bucket is None:
            raise RuntimeError("Not authenticated; call auth() first.")

        # TODO: Handle large files, retries, and progress reporting as needed.
        self.bucket.upload_local_file(local_file=str(local_path), file_name=remote_path)

    def fetch_metadata(self, force_refresh: bool = False) -> dict[str, b2.FileVersion]:
        if self.bucket is None:
            raise RuntimeError("Not authenticated; call auth() first.")

        if self.metadata_cache and not force_refresh:
            return self.metadata_cache

        # TODO: Narrow this down to whatever metadata fields are actually needed downstream.
        for file_version, _ in self.bucket.ls(latest_only=True):
            self.metadata_cache[file_version.file_name] = file_version

        return self.metadata_cache

    # TODO Decide how you want the backup to work and what its responsibilities are

    # Clones the .TagStore directory from the backup
    # TODO def fetch_library

# TODO: Convert to fs_driver_local
class LibUtils:
    tag_cache: dict[tuple[Library, str], Tag] = {}

    @staticmethod
    def get_tag(lib: Library, name: str) -> Tag | None:
        cached = LibUtils.tag_cache.get((lib, name))
        if cached is not None:
            return cached

        tag = lib.get_tag_by_name(name)
        if tag is not None:
            LibUtils.tag_cache[(lib, name)] = tag
            return tag

        return None

    @staticmethod
    def create_tag(lib: Library, name: str, parent: Tag | None) -> Tag:
        parent_ids = {parent.id} if parent is not None else set()
        new_tag = lib.add_tag(Tag(name=name), parent_ids=parent_ids)
        if new_tag is None:
            raise RuntimeError(f"Failed to create tag '{name}'")
        LibUtils.tag_cache[(lib, name)] = new_tag
        return new_tag

    # Tuple[0] = Tag, Tuple[1] = bool (True if created, False if already existed)
    @staticmethod
    def get_or_create_tag(lib: Library, name: str, parent: Tag | None) -> Tag:
        cached = LibUtils.tag_cache.get((lib, name))
        if cached is not None:
            return cached
    
        tag = lib.get_tag_by_name(name)
        if tag is not None:
            LibUtils.tag_cache[(lib, name)] = tag
            return tag

        parent_ids = {parent.id} if parent is not None else set()
        new_tag = lib.add_tag(Tag(name=name), parent_ids=parent_ids)
        if new_tag is None:
            raise RuntimeError(f"Failed to create tag '{name}'")
        LibUtils.tag_cache[(lib, name)] = new_tag
        return new_tag

    @staticmethod
    def tag_directory_hierarchy(lib: Library, path: Path, entry_id: int) -> None:
        directory_topToBottom = list(path.parent.parts).__reversed__()
        
        # Create a new tag for the top-level directory if it is not already a tag
        # For each subsequent directory, create a new tag if there is not a child tag with that name under the previous diretory's tag
        
        parts = [part for part in directory_topToBottom if part not in (".", "")]
        print(f"tagging entry {entry_id} with path {path} with directory hierarchy: {parts}")
        if not parts:
            return

        current_tag: Tag | None = LibUtils.get_or_create_tag(lib, parts[0], parent=None)  # Create the root tag if nonexistent
        if current_tag is None:
            raise RuntimeError(f"Failed to create or retrieve root tag '{parts[0]}' for entry {entry_id}")

        for part in parts[1:]:

            if part in current_tag.children:
                current_tag = current_tag.children[part]
            else:
                current_tag = LibUtils.create_tag(lib, part, current_tag) 

            if current_tag is None:
                raise RuntimeError(f"Current tag is None while processing part '{part}' for entry {entry_id}")

        lib.add_tags_to_entries(entry_ids=entry_id, tag_ids=current_tag.id)

    @staticmethod
    def add_all_files_to_library(lib: Library) -> None:
        for file in lib.library_dir.rglob("*"):
            if file.is_file() and ".TagStudio" not in file.parts:
                relative = file.relative_to(lib.library_dir)
                if not lib.has_entry_with_path(relative):
                    lib.add_entries([Entry(
                        path=relative,
                        folder=lib.folder,
                        fields=[],
                        date_added=dt.now(),
                    )])

    @staticmethod
    def upload_file(lib: Library, files_dir: Path, uploaded_file: Path) -> Path | None:
    
        relative = uploaded_file.relative_to(files_dir)

        # Generate hash
        file_hash = FileSystemUtils.hash_file(uploaded_file)

        # Compare hash to existing files in the library
        for entry in lib.all_entries():
            if not any(
                field.name == "file_hash"
                and field.value == file_hash for field in entry.fields
            ):
                continue

            # Distinct files can share a hash, so compare file bytestreams of every entry with that hash
            colliding_path = lib.library_dir / entry.path
            if colliding_path.exists() and filecmp.cmp(uploaded_file, colliding_path, shallow=False):
                # If the bytestreams are identical, copy new tags onto the existing file and inform the user
                LibUtils.tag_directory_hierarchy(lib, relative, entry.id)
                print(f"{uploaded_file} duplicates existing entry {colliding_path}; merged tags instead of adding a new entry.")
                return colliding_path

        # Copy file to library root with a new unique name
        libFile_relativePath = FileSystemUtils.find_new_path(lib.library_dir, uploaded_file.suffix)
        libFile_fullPath = Path(shutil.copy2(uploaded_file, lib.library_dir / libFile_relativePath))
        if libFile_fullPath != lib.library_dir / libFile_relativePath:
            print(f"Copy failed: {uploaded_file} -> {lib.library_dir / libFile_relativePath}")
            return None

        # Create default tags
        entry_ids = lib.add_entries([Entry(
            path=libFile_relativePath,
            folder=lib.folder,
            fields=[],
            date_added=dt.now(),
        )])
        lib.add_field_to_entries(
            entry_ids=entry_ids,
            field=TextField(name="file_hash", value=file_hash, is_multiline=False),
        )
        lib.add_field_to_entries(
            entry_ids=entry_ids,
            field=TextField(name="name", value=uploaded_file.stem, is_multiline=False),
        )

        file_time = get_time(uploaded_file.stem)        
        if file_time is not None:
            lib.add_field_to_entries(
                entry_ids=entry_ids,
                field=TextField(name="filename_time", value=file_time, is_multiline=False),
            )
        else:
            print(f"Warning: Could not extract time from filename {uploaded_file.stem}")

        print(f"tagging file {uploaded_file} with tags based on its directory hierarchy")
        LibUtils.tag_directory_hierarchy(lib, relative, entry_ids[0])
        # Return the new path of the file in the library after moving it to the root
        return libFile_fullPath

    @staticmethod
    def flatten_library(lib: Library) -> None:
        LibUtils.tag_cache.clear()
        for entry in lib.all_entries():
            if any(field.name == "filename_time" for field in entry.fields):
                continue

            entry_full_path = lib.library_dir / entry.path
            if not entry_full_path.exists():
                print(f"Entry path does not exist: {entry_full_path}")
                continue
            
            file_time = get_time(entry.path.stem)
            
            if file_time is not None:
                lib.add_field_to_entries(
                    entry_ids=entry.id,
                    field=TextField(name="filename_time", value=file_time, is_multiline=False),
                )

            if entry.path.parent == Path(".") and file_time is None:
                new_path = entry.path
            else:
                LibUtils.tag_directory_hierarchy(lib, entry.path, entry.id)
                new_path = FileSystemUtils.find_new_path(lib.library_dir, entry.path.suffix)
                dest_path = Path(shutil.move(entry_full_path, lib.library_dir / new_path))
                if dest_path != lib.library_dir / new_path:
                    print(f"Move failed: {entry_full_path} -> {lib.library_dir / new_path}")
                    continue
            
            lib.update_entry_path(entry.id, new_path)

    @staticmethod
    def merge_library(host: Library, target: Library) -> tuple[list[Path], list[Path], list[Path]]:
        """
        Copy every target entry (file, fields, tags) into host. This operation is idempotent for rooted tag graphs.

        Files already in host (same hash and bytes) are not copied again; the target's fields and tags are duplicated onto the existing entry instead.
        
        Returns (copied, deduplicated, missing) lists of target file paths.
        """
        LibUtils.tag_cache.clear()
        host_graph = TagGraph.from_library(host)
        # Built-in tags (Archived, Favorite, Meta, ...) have the same ids in every library
        # TODO: Does the tag_map include parents?
        tag_map: dict[int, int] = {tag.id: tag.id for tag in target.tags if tag.id <= RESERVED_TAG_END}
        for component in TagGraph.from_library(target).get_components():
            tag_map |= component.map_to(host, host_graph, target)

        # file_hash -> every (host entry id, host path, fields already on that entry) with that hash.
        # Distinct files can share a hash, so each candidate is compared byte-for-byte.
        host_hashes: dict[str, list[tuple[int, Path, set]]] = {}
        for entry in host.all_entries(with_joins=True):
            for field in entry.text_fields:
                if field.name == "file_hash" and field.value:
                    host_hashes.setdefault(field.value, []).append((entry.id, entry.path, set(entry.fields)))

        copied: list[Path] = []
        deduplicated: list[Path] = []
        missing: list[Path] = []
        for entry in target.all_entries(with_joins=True):
            source = target.library_dir / entry.path
            if not source.is_file():
                print(f"Entry path does not exist: {source}")
                missing.append(source)
                continue

            file_hash = FileSystemUtils.hash_file(source)
            candidates = host_hashes.setdefault(file_hash, [])
            existing = next(
                (candidate for candidate in candidates
                 if (host.library_dir / candidate[1]).is_file()
                 and filecmp.cmp(source, host.library_dir / candidate[1], shallow=False)),
                None,
            )
            if existing is not None:
                entry_id, host_path, host_fields = existing
                print(f"{source} duplicates existing entry {host.library_dir / host_path}; merged tags and fields instead of adding a new entry.")
                deduplicated.append(source)
            else:
                # TODO For new tags, this handle copying tags, like parents, from the target library?
                new_path = FileSystemUtils.find_new_path(host.library_dir, source.suffix)
                shutil.copy2(source, host.library_dir / new_path)
                FileSystemUtils.validate_file(source, host.library_dir / new_path)
                entry_id = host.add_entries([Entry(
                    path=new_path,
                    folder=host.folder,
                    fields=[],
                    date_created=entry.date_created,
                    date_modified=entry.date_modified,
                    date_added=entry.date_added,
                )])[0]
                host_fields = set()
                candidates.append((entry_id, new_path, host_fields))
                copied.append(source)

            fields = list(entry.fields)
            if not any(field.name == "file_hash" for field in fields):
                fields.append(TextField(name="file_hash", value=file_hash, is_multiline=False))
            if not any(field.name == "name" for field in fields):
                fields.append(TextField(name="name", value=Path(entry.filename).stem, is_multiline=False))
            for field in fields:
                if field not in host_fields:
                    host.add_field_to_entries(entry_ids=entry_id, field=field)
                    host_fields.add(field)

            host.add_tags_to_entries(entry_ids=entry_id, tag_ids=[tag_map[tag.id] for tag in entry.tags])
            if entry.path.parent != Path("."):
                LibUtils.tag_directory_hierarchy(host, entry.path, entry_id)

        return copied, deduplicated, missing
