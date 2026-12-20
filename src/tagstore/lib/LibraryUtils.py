from pathlib import Path
from dataclasses import dataclass, field
import filecmp
import json
import shutil
import zipfile
import rustworkx as rx
from rustworkx.visualization import graphviz_draw
import b2sdk.v2 as b2
from tagstore.lib.TimeFormats import get_time
from tagstore.lib.FileSystemUtils import FileSystemUtils
from tagstudio.core.library.alchemy.fields import DatetimeField, TextField
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.models import Tag
from tagstudio.core.constants import RESERVED_TAG_END
from datetime import datetime as dt
from tagstudio.core.library.alchemy.models import Entry
import more_itertools
from sqlalchemy import delete as sql_delete, select, update as sql_update
from sqlalchemy.orm import Session
from tagstudio.core.library.alchemy.joins import TagEntry

# TODO: Add a mode to that applies tags as a set rather than a lineage (Squash)

# TODO: Flatten most of this code. There are way too many deep indentations.

# TODO: Standardize nomenclature for "host" vs "target" vs "source" libraries. The current code is inconsistent and confusing.
# TODO: Separate terms for graph and tagGraph.

# TODO: Create a methods section just for operations that require SQL calls

@dataclass
class DirtyTags:
    """Uniqueness violations in a TagGraph, as the arguments unionChildren/unionParents take."""
    children: set[tuple[int, str]] = field(default_factory=set) # (parent id, name shared by several of its children)
    parents: set[tuple[int, str]] = field(default_factory=set) # (child id, name shared by several of its parents)
    roots: set[str] = field(default_factory=set) # names shared by several roots; no union can merge these

    def is_clean(self) -> bool:
        return not (self.children or self.parents or self.roots)

@dataclass
class MergeResult:
    copied: list[Path] = field(default_factory=list)
    deduplicated: list[Path] = field(default_factory=list)
    missing: list[Path] = field(default_factory=list)

class TagGraph:
    """
    Directed graph of tags with parent -> child edges, backed by a rustworkx PyDiGraph.

    Tags are addressed by tag id. Node indices are private.
    Built-in tags (id <= RESERVED_TAG_END) are excluded from graph operations.
    """

    def __init__(self) -> None:
        self.lib: Library | None = None # The source of truth
        self.graph: rx.PyDiGraph = rx.PyDiGraph(multigraph=False) # PyDiGraph used for graph operations on the library
        self.idMap_libToGraph: dict[int, int] = {} # maps library tag IDs to PyDiGraph node IDs
        self.reserved_parents: dict[int, set[int]] = {} # maps TagGraph IDs to their reserved tag parents

    @staticmethod
    def from_library(lib: Library) -> "TagGraph":
        tagGraph = TagGraph()
        tagGraph.lib = lib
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

    # Static methods

    @staticmethod
    def _get_sharedProperties(tags: list[Tag]) -> dict:
        """Properties every tag agrees on; raises ValueError naming any they disagree on."""
        properties: dict = {}
        conflicts: list[str] = []
        for property_name in ("shorthand", "icon", "color_namespace", "color_slug", "is_category", "is_hidden"):
            values: set = set()
            for tag in tags:
                values.add(getattr(tag, property_name))
            if len(values) > 1:
                conflicts.append(property_name)
            else:
                properties[property_name] = values.pop()
        if conflicts:
            raise ValueError(f"Cannot union tags named '{tags[0].name}': they disagree on {', '.join(conflicts)}")
        return properties

    # Getters that assume a clean graph

    def get_rootByName(self, name: str) -> int | None:
        matches = self._get_rootsByName(name)
        return more_itertools.only(matches, too_long=ValueError(f"Several root tags are named '{name}'"))

    def get_childByName(self, parent_id: int, name: str) -> int | None:
        matches = self._get_childrenByName(parent_id, name)
        return more_itertools.only(matches, too_long=ValueError(f"Tag {parent_id} has several children named '{name}'"))

    # Getters that can operate on a dirty graph

    def get_library(self) -> Library:
        if self.lib is None:
            raise RuntimeError("This TagGraph is not backed by a library; build it with TagGraph.from_library()")
        return self.lib

    def get_tag(self, tag_id: int) -> Tag:
        return self.graph[self.idMap_libToGraph[tag_id]]

    def get_tagIds(self) -> list[int]:
        return list(self.idMap_libToGraph.keys())

    def get_roots(self) -> list[int]:
        roots: list[int] = []
        for node in self.graph.node_indices():
            if self.graph.in_degree(node) == 0:
                roots.append(self.graph[node].id)
        return roots

    def _get_rootsByName(self, name: str) -> list[int]:
        matches: list[int] = []
        for tag_id in self.get_roots():
            if self.get_tag(tag_id).name == name:
                matches.append(tag_id)
        return matches

    def _get_childrenByName(self, parent_id: int, name: str) -> list[int]:
        matches: list[int] = []
        for tag_id in self.get_children(parent_id):
            if self.get_tag(tag_id).name == name:
                matches.append(tag_id)
        return matches

    def _get_parentsByName(self, child_id: int, name: str) -> list[int]:
        matches: list[int] = []
        for tag_id in self.get_parents(child_id):
            if self.get_tag(tag_id).name == name:
                matches.append(tag_id)
        return matches

    def get_parents(self, tag_id: int) -> list[int]:
        parents: list[int] = []
        graph_id: int = self.idMap_libToGraph[tag_id]
        for node in self.graph.predecessor_indices(graph_id):
            parents.append(self.graph[node].id)
        return parents

    def get_children(self, tag_id: int) -> list[int]:
        children: list[int] = []
        graph_id: int = self.idMap_libToGraph[tag_id]
        for node in self.graph.successor_indices(graph_id):
            children.append(self.graph[node].id)
        return children

    def get_descendants(self, tag_id: int) -> list[int]:
        """Get all the descendent tag IDs of the given tag"""
        descendants: list[int] = []
        graph_id = self.idMap_libToGraph[tag_id]
        for node in rx.descendants(self.graph, graph_id):
            descendants.append(self.graph[node].id)
        return descendants

    def get_tagPaths(self, tag_id: int) -> list[str]:
        """
        Get every path from a root down to the given tag, as "Root > ... > Tag", sorted.

        A tag with several parents has one path per parent chain.
        """
        name: str = self.get_tag(tag_id).name
        parents: list[int] = self.get_parents(tag_id)
        if not parents:
            return [name]
        paths: list[str] = []
        for parent_id in parents:
            for parent_path in self.get_tagPaths(parent_id):
                paths.append(f"{parent_path} > {name}")
        paths.sort()
        return paths

    def get_dirtyTags(self) -> DirtyTags:
        """List every place this graph violates parent-, child-, or root-uniqueness."""
        dirty = DirtyTags()
        for tag_id in self.get_tagIds():
            for name in self._get_repeatedNames(self.get_children(tag_id)):
                dirty.children.add((tag_id, name))
            for name in self._get_repeatedNames(self.get_parents(tag_id)):
                dirty.parents.add((tag_id, name))
        dirty.roots = self._get_repeatedNames(self.get_roots())
        return dirty

    def _get_repeatedNames(self, tag_ids: list[int]) -> set[str]:
        seen: set[str] = set()
        repeated: set[str] = set()
        for tag_id in tag_ids:
            name = self.get_tag(tag_id).name
            if name in seen: 
                repeated.add(name)
            else: 
                seen.add(name)
        return repeated

    # TODO: Is this considered a getter as well?

    def _has_mapped_parent(self, tag_id: int, idMap_selfToHost: dict[int, int]) -> bool:
        for parent_id in self.get_parents(tag_id):
            if parent_id in idMap_selfToHost:
                return True
        return False

    # Graph operations

    def add_tag(self, tag: Tag) -> None:
        if tag.id in self.idMap_libToGraph:
            return
        self.idMap_libToGraph[tag.id] = self.graph.add_node(tag)
        self.reserved_parents[tag.id] = set()

    def add_edge(self, parent_id: int, child_id: int) -> None:
        if parent_id <= RESERVED_TAG_END:
            self.reserved_parents[child_id].add(parent_id)
        else:
            self.graph.add_edge(self.idMap_libToGraph[parent_id], self.idMap_libToGraph[child_id], None)

    def has_edge(self, parent_id: int, child_id: int) -> bool:
        if parent_id <= RESERVED_TAG_END:
            return parent_id in self.reserved_parents[child_id]
        return self.graph.has_edge(self.idMap_libToGraph[parent_id], self.idMap_libToGraph[child_id])
    
    def get_components(self) -> list["TagGraph"]:
        """Split into weakly-connected subgraphs."""
        graphs: list[TagGraph] = []
        for nodes in rx.weakly_connected_components(self.graph):
            graph = TagGraph()
            graph.lib = self.lib
            # subgraph() renumbers nodes, so rebuild idMap_libToGraph from the Tags it carries
            graph.graph = self.graph.subgraph(list(nodes))
            for node in graph.graph.node_indices():
                tag_id = graph.graph[node].id
                graph.idMap_libToGraph[tag_id] = node
                graph.reserved_parents[tag_id] = set(self.reserved_parents[tag_id])
            graphs.append(graph)
        return graphs

    # visualization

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

    # two-graph methods

    def map_to(self, other: "TagGraph", strict: bool = True) -> dict[int, int]:
        """
        Map every tag of `other` to a tag id in this graph, creating tags in as needed. 
        
        Tags are kept updated gradually in `self.graph` and `self.lib`.

        Returns the map from other's tag ids to this graph's tag ids.

        For each weakly-connected tag graph with a root tag, as many of the tags from the root-down are mapped to the host library.
        If a child already exists under a previously mapped parent, it is mapped to that existing tag. If a child does not exist under the mapped parent, it is created in the host library and mapped to that new tag.

        Tags that cannot be reached from a root (e.g. a cycle with no root above it) are duplicated into the host library without any attempt to map to the host tags.

        strict: raise ValueError when a tag matches several tags here. Otherwise such a tag is created, leaving this graph dirty.
        - If this method is exits early, any number of the tags from `other` could be present in `self`. Fix the offending tags in `other`, then rerun this method.
        """
        idMap_otherToSelf: dict[int, int] = {}

        reachable: set[int] = set()
        for root_id in other.get_roots():
            reachable.add(root_id)
            for node in rx.descendants(other.graph, other.idMap_libToGraph[root_id]):
                reachable.add(other.graph[node].id)


        # Collapse SCC into nodes, then use topological ordering to search roots and parents first
        condensed = rx.condensation(other.graph)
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
                    if other._has_mapped_parent(tag_id, idMap_otherToSelf):
                        queue.append(tag_id)
            queued = set(queue)
            while queue:
                tag_id = queue.pop(0)
                self._map_tag(other, tag_id, idMap_otherToSelf, strict)
                for child_id in other.get_children(tag_id):
                    if child_id in members and child_id not in queued:
                        queued.add(child_id)
                        queue.append(child_id)

        # unreachable = set(other.get_tagIds()) - set(idMap_otherToSelf)
        unreachable: list[int] = []
        for tag_id in other.get_tagIds():
            if tag_id not in idMap_otherToSelf:
                unreachable.append(tag_id)
        for tag_id in unreachable:
            idMap_otherToSelf[tag_id] = self._copy_tag(other, tag_id)

        # Handle cycles: Add edges to parents mapped after their child
        for tag_id in other.get_tagIds():
            self._link_parents(other, tag_id, idMap_otherToSelf)

        return idMap_otherToSelf

    def absorb(self, other: "TagGraph") -> DirtyTags:
        """
        Add all tags and edges from another TagGraph into this one, writing them to this graph's library.

        Tags are walked root-down. A tag that matches exactly one tag here is merged into it; any other tag
        (no match, or several) is created. Uniqueness is not enforced, so the result may be dirty.
        Returns the uniqueness violations left behind, for unionChildren/unionParents to clean up.
        """
        for component in other.get_components():
            self.map_to(component, strict=False)
        return self.get_dirtyTags()

    # tag merging methods

    def unionChildren(self, tag_id: int, name: str) -> int | None:
        """
        Combine all children of tag_id named `name` into a single new child, in this graph and its library.
        Returns the new child's id, or None when fewer than two children have that name.
        """
        duplicates = self._get_childrenByName(tag_id, name)
        if len(duplicates) < 2:
            return None
        return self._union(duplicates)

    def unionParents(self, tag_id: int, name: str) -> int | None:
        """
        Combine all parents of tag_id named `name` into a single new parent, in this graph and its library.
        Returns the new parent's id, or None when fewer than two parents have that name.
        """
        duplicates = self._get_parentsByName(tag_id, name)
        if len(duplicates) < 2:
            return None
        return self._union(duplicates)

    def _union(self, tag_ids: list[int]) -> int:
        """
        Replace tag_ids with one new tag that has all of their parents, children, aliases, and entries.
        Other properties (shorthand, icon, color, flags) carry over only when every tag agrees on them.
        """
        lib = self.get_library()

        # Fetch Tags from the library to get all metadata (aliases)
        tags: list[Tag] = []
        for tag_id in tag_ids:
            tag = lib.get_tag(tag_id)
            if tag is None:
                raise RuntimeError(f"Tag {tag_id} is in the graph but not in its library")
            tags.append(tag)
        properties = self._get_sharedProperties(tags)

        # Fetch all parents, children, and aliases
        parent_ids: set[int] = set()
        child_ids: set[int] = set()
        alias_names: set[str] = set()
        for tag in tags:
            parent_ids.update(self.get_parents(tag.id))
            parent_ids.update(self.reserved_parents[tag.id])
            child_ids.update(self.get_children(tag.id))
            for alias in tag.aliases:
                alias_names.add(alias.name)
        # Links between the merged tags themselves would become a self-link
        parent_ids -= set(tag_ids)
        child_ids -= set(tag_ids)

        # Add the new tag and update the graph and library
        new_tag = lib.add_tag(Tag(name=tags[0].name, **properties))
        if new_tag is None:
            raise RuntimeError(f"Failed to create tag '{tags[0].name}'")
        self.add_tag(new_tag)
        for parent_id in parent_ids:
            if lib.add_parent_tag(parent_id, new_tag.id):
                self.add_edge(parent_id, new_tag.id)
        for child_id in child_ids:
            if lib.add_parent_tag(new_tag.id, child_id):
                self.add_edge(new_tag.id, child_id)
        for alias_name in alias_names:
            lib.add_alias(alias_name, new_tag.id)

        # Update the merged tag's disambiguation_id to point at the new tag, and copy all entries from the merged tags onto the new tag
        entry_ids: set[int]
        with Session(lib.engine) as session:
            entry_ids = set(session.scalars(select(TagEntry.entry_id).where(TagEntry.tag_id.in_(tag_ids))))
            # Tags disambiguated by a merged tag point at the new one instead
            session.execute(sql_update(Tag).where(Tag.disambiguation_id.in_(tag_ids)).values(disambiguation_id=new_tag.id))
            session.commit()
        if entry_ids:
            lib.add_tags_to_entries(entry_ids=list(entry_ids), tag_ids=new_tag.id)

        for tag_id in tag_ids:
            if not lib.remove_tag(tag_id):
                raise RuntimeError(f"Failed to remove tag {tag_id} after merging it into tag {new_tag.id}")
            self.graph.remove_node(self.idMap_libToGraph.pop(tag_id))
            del self.reserved_parents[tag_id]

        print(f"merged {len(tag_ids)} tags named '{new_tag.name}' into tag {new_tag.id}")
        return new_tag.id

    def _map_tag(self, other: "TagGraph", tag_id: int, idMap_otherToSelf: dict[int, int], strict: bool = True) -> None:
        """Map other's tag `tag_id` to a tag here, matching under its already mapped parents or creating it."""
        name = other.get_tag(tag_id).name
        mapped_parents: list[int] = []
        for parent_id in other.get_parents(tag_id):
            if parent_id in idMap_otherToSelf:
                mapped_parents.append(idMap_otherToSelf[parent_id])

        # Parents can share one child; the set ensures the same tag isn't counted as a match multiple times
        matches: set[int] = set()
        if mapped_parents:
            for self_parent_id in mapped_parents:
                matches.update(self._get_childrenByName(self_parent_id, name))
        else:
            matches.update(self._get_rootsByName(name))

        # A tag sharing its name with a sibling (or another root) in other is ambiguous too:
        # otherwise the first one would be created and the rest would merge into it
        other_ambiguous = False
        if other.get_parents(tag_id):
            for parent_id in other.get_parents(tag_id):
                if len(other._get_childrenByName(parent_id, name)) > 1:
                    other_ambiguous = True
        elif len(other._get_rootsByName(name)) > 1:
            other_ambiguous = True

        if other_ambiguous and strict:
            raise ValueError(f"Tag '{name}' shares its name with a sibling or another root in the library being merged")
        if other_ambiguous:
            match = None
        elif strict:
            match = more_itertools.only(matches, too_long=ValueError(f"Tag '{name}' matches several host tags"))
        elif len(matches) == 1:
            match = more_itertools.one(matches)
        else:
            # Ambiguous: create the tag rather than pick one
            match = None

        if match is not None: idMap_otherToSelf[tag_id] = match
        else: idMap_otherToSelf[tag_id] = self._copy_tag(other, tag_id)

        # Link before mapping children so siblings can match against this tag
        self._link_parents(other, tag_id, idMap_otherToSelf)

    def _link_parents(self, other: "TagGraph", tag_id: int, idMap_otherToSelf: dict[int, int]) -> None:
        """
        Add parents to the tag in `self.lib` corresponding to the tag in `other.lib` with id `tag_id`.
        Edges are made for the parents in `other.lib` that already exist in `self.lib`. 
        """
        lib = self.get_library()
        self_id = idMap_otherToSelf[tag_id]
        self_parent_ids: list[int] = []
        for parent_id in other.get_parents(tag_id):
            if parent_id in idMap_otherToSelf:
                self_parent_ids.append(idMap_otherToSelf[parent_id])
        self_parent_ids.extend(other.reserved_parents[tag_id])

        for self_parent_id in self_parent_ids:
            if self_parent_id == self_id or self.has_edge(self_parent_id, self_id):
                continue
            if lib.add_parent_tag(self_parent_id, self_id):
                self.add_edge(self_parent_id, self_id)

    def _copy_tag(self, other: "TagGraph", tag_id: int) -> int:
        """Create a copy of other's tag `tag_id` here and in this graph's library; returns the new tag's id."""
        lib = self.get_library()
        # other.lib.tags does not load aliases, so fetch the full tag
        tag = other.get_library().get_tag(tag_id) or other.get_tag(tag_id)
        has_color = tag.color_slug is not None and lib.get_tag_color(tag.color_slug, tag.color_namespace) is not None
        new_tag = lib.add_tag(Tag(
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
            lib.add_alias(alias.name, new_tag.id)
        self.add_tag(new_tag)
        print(f"created tag '{tag.name}' in host library")
        return new_tag.id

@dataclass
class EntryFields:
    entry_id: int = field(default_factory=int)
    path: Path = field(default_factory=Path)
    fields: set = field(default_factory=set)

@dataclass
class HashedEntry:
    entry_id: int
    path: Path # relative to the library directory

@dataclass
class HashIndex:
    """Every file hash in a library and the entries holding it. Distinct files can share a hash, so a hash maps to several entries."""
    entries: dict[str, list[HashedEntry]] = field(default_factory=dict)

    @staticmethod
    def from_library(lib: Library) -> "HashIndex":
        index = HashIndex()
        for entry in lib.all_entries():
            for file_hash in LibUtils.get_fieldValues(entry, "file_hash"):
                index.add(file_hash, entry.id, entry.path)
        return index

    def add(self, file_hash: str, entry_id: int, path: Path) -> None:
        self.entries.setdefault(file_hash, []).append(HashedEntry(entry_id=entry_id, path=path))

    def get(self, file_hash: str) -> list[HashedEntry]:
        return self.entries.get(file_hash, [])


class LibUtils:

    @staticmethod
    def add_directory_hierarchy(tagGraph: TagGraph, path: Path, entry_id: int) -> None:
        lib = tagGraph.get_library()
        directory_topToBottom = list(path.parent.parts)
        
        # Create a new tag for the top-level directory if it is not already a tag
        # For each subsequent directory, create a new tag if there is not a child tag with that name under the previous diretory's tag
        
        parts: list[str] = []
        for part in directory_topToBottom:
            if part not in (".", ""):
                parts.append(part)
        print(f"tagging entry {entry_id} with path {path} with directory hierarchy: {parts}")
        if not parts:
            return

        current_id = tagGraph.get_rootByName(parts[0])  # Check if the root tag exists
        if current_id is None:
            root_tag = lib.add_tag(Tag(name=parts[0]))
            if root_tag is None:
                raise RuntimeError(f"Failed to create root tag '{parts[0]}' for entry {entry_id}")
            tagGraph.add_tag(root_tag)
            current_id = root_tag.id
        # current_tag: Tag | None = LibUtils.get_or_create_tag(lib, parts[0], parent=None)  # Create the root tag if nonexistent
        # if current_tag is None:
            # raise RuntimeError(f"Failed to create or retrieve root tag '{parts[0]}' for entry {entry_id}")

        for part in parts[1:]:
            child_id = tagGraph.get_childByName(current_id, part)
            if child_id is None:
                child_tag = lib.add_tag(Tag(name=part), parent_ids={current_id})
                if child_tag is None:
                    raise RuntimeError(f"Failed to create tag '{part}' for entry {entry_id}")
                tagGraph.add_tag(child_tag)
                tagGraph.add_edge(current_id, child_tag.id)
                child_id = child_tag.id
            current_id = child_id

        lib.add_tags_to_entries(entry_ids=entry_id, tag_ids=current_id)

    @staticmethod
    def get_fieldValues(entry: Entry, field_name: str) -> list:
        """
        Get the values of every field on `entry` named `field_name`. An entry can hold several fields with the same name.

        Fields are lazy loaded, so the entry's session must still be open (e.g. inside a lib.all_entries() loop).
        """
        values = []
        for field in entry.fields:
            if field.name == field_name:
                values.append(field.value)
        return values

    @staticmethod
    def export_entries(tagGraph: TagGraph, entry_ids: list[int], output: Path) -> int:
        """
        Write the files of `entry_ids` to the ZIP file `output`, with a manifest.json of each entry's tags and fields.

        Each file is named from its entry's "name" field plus the library file's suffix.
        Nothing is written if an entry is missing, has no single name, has no file on disk, or would share a name in the ZIP.
        Returns the number of files written.
        """
        lib = tagGraph.get_library()

        # Check every entry before writing, so a bad entry leaves no partial ZIP behind
        manifest_entries: list[dict] = []
        map_archiveNameToEntryId: dict[str, int] = {}
        map_archiveNameToSource: dict[str, Path] = {}
        problems: list[str] = []
        found_ids: set[int] = set()
        for entry in lib.get_entries_full(entry_ids):
            found_ids.add(entry.id)
            source = lib.library_dir / entry.path
            names = set(LibUtils.get_fieldValues(entry, "name"))
            if len(names) != 1:
                problems.append(f"entry {entry.id} ({entry.path}) has {len(names)} distinct name fields: {sorted(names)}")
                continue
            if not source.is_file():
                problems.append(f"entry {entry.id} has no file on disk: {source}")
                continue
            archive_name = f"{names.pop()}{entry.path.suffix}"
            if archive_name in map_archiveNameToEntryId:
                problems.append(f"entries {map_archiveNameToEntryId[archive_name]} and {entry.id} would both be exported as '{archive_name}'")
                continue
            map_archiveNameToEntryId[archive_name] = entry.id
            map_archiveNameToSource[archive_name] = source

            tags: list[str] = []
            for tag in entry.tags:
                if tag.id <= RESERVED_TAG_END:
                    tags.append(tag.name)
                else:
                    tags.extend(tagGraph.get_tagPaths(tag.id))
            fields: list[dict] = []
            for field in entry.fields:
                fields.append({"name": field.name, "type": field.class_name, "value": field.value})
            manifest_entries.append({
                "file": archive_name,
                "entry_id": entry.id,
                "library_path": entry.path.as_posix(),
                "tags": sorted(tags),
                "fields": fields,
            })
        for entry_id in entry_ids:
            if entry_id not in found_ids:
                problems.append(f"entry {entry_id} does not exist in the library")
        if problems:
            raise ValueError("Nothing exported:\n  " + "\n  ".join(problems))

        manifest_entries.sort(key=lambda manifest_entry: manifest_entry["entry_id"])
        manifest = {
            "library": str(lib.library_dir),
            "exported": dt.now().isoformat(timespec="seconds"),
            "entries": manifest_entries,
        }

        # Written to a temporary file and renamed, so a failed export never leaves a truncated ZIP at `output`
        output.parent.mkdir(parents=True, exist_ok=True)
        partial = output.with_name(output.name + ".partial")
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for manifest_entry in manifest_entries:
                    archive_name = manifest_entry["file"]
                    archive.write(map_archiveNameToSource[archive_name], arcname=archive_name)
                archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
            partial.replace(output)
        finally:
            partial.unlink(missing_ok=True)
        return len(manifest_entries)

    @staticmethod
    def get_existingEntryIds(lib: Library, entry_ids: set[int]) -> set[int]:
        """Get the ids among `entry_ids` that belong to an entry in the library. Unlike Library.get_entries(), missing ids are not an error."""
        with Session(lib.engine) as session:
            return set(session.scalars(select(Entry.id).where(Entry.id.in_(entry_ids))))

    @staticmethod
    def get_taggedEntryIds(lib: Library, tag_ids: list[int]) -> list[int]:
        """Get the ids of every entry tagged with at least one of `tag_ids`."""
        with Session(lib.engine) as session:
            entry_ids: set[int] = set(session.scalars(select(TagEntry.entry_id).where(TagEntry.tag_id.in_(tag_ids))))
        return sorted(entry_ids)

    @staticmethod
    def delete_entries(lib: Library, entry_ids: list[int]) -> list[Path]:
        """
        Delete entries from the library, then delete their files from disk. Returns the deleted files.

        Library.remove_entries() only deletes the entry rows and leaves their tag links and fields behind,
        so those rows are deleted here in the same transaction.
        """
        paths: list[Path] = None
        with Session(lib.engine) as session:
            paths = list(session.scalars(select(Entry.path).where(Entry.id.in_(entry_ids))))
            session.execute(sql_delete(TagEntry).where(TagEntry.entry_id.in_(entry_ids)))
            session.execute(sql_delete(TextField).where(TextField.entry_id.in_(entry_ids)))
            session.execute(sql_delete(DatetimeField).where(DatetimeField.entry_id.in_(entry_ids)))
            session.execute(sql_delete(Entry).where(Entry.id.in_(entry_ids)))
            session.commit()

        # Files go after the commit: a file left behind by a failure can be re-added, a deleted file cannot be restored
        deleted: list[Path] = []
        for path in paths:
            file = lib.library_dir / path
            if file.is_file():
                file.unlink()
                deleted.append(file)
            else:
                print(f"Entry file does not exist: {file}")
        return deleted

    @staticmethod
    def add_untracked_files(lib: Library) -> None:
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
    def upload_file(tagGraph: TagGraph, hashIndex: HashIndex, files_dir: Path, uploaded_file: Path, tag_directories: bool) -> Path | None:
        """
        Copy `uploaded_file` into the library, or merge its tags onto an existing entry holding the same bytes.

        With `tag_directories`, the file's directories below `files_dir` become a tag hierarchy on its entry.
        Without it, the directory information is discarded; only the name, time, and hash are kept.

        `hashIndex` must index the library of `tagGraph`; the new entry is added to it so later uploads see it.
        """
        lib = tagGraph.get_library()
        relativePath_filesDir = uploaded_file.relative_to(files_dir)

        # Generate hash
        file_hash = FileSystemUtils.hash_file(uploaded_file)

        # Compare hash to existing files in the library
        # If the bytestreams are identical, copy new tags onto the existing file and inform the user
        for candidate in hashIndex.get(file_hash):
            colliding_path = lib.library_dir / candidate.path
            if colliding_path.exists() and filecmp.cmp(uploaded_file, colliding_path, shallow=False):
                if tag_directories:
                    LibUtils.add_directory_hierarchy(tagGraph, relativePath_filesDir, candidate.entry_id)
                    print(f"{uploaded_file} duplicates existing entry {colliding_path}; merged tags instead of adding a new entry.")
                else:
                    print(f"{uploaded_file} duplicates existing entry {colliding_path}; not added again.")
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
        fields: list[TextField] = [
            TextField(name="file_hash", value=file_hash, is_multiline=False),
            TextField(name="name", value=uploaded_file.stem, is_multiline=False),
        ]
        file_time = get_time(uploaded_file.stem)
        if file_time is not None:
            fields.append(TextField(name="filename_time", value=file_time, is_multiline=False))
        else:
            print(f"Warning: Could not extract time from filename {uploaded_file.stem}")
        for field in fields:
            lib.add_field_to_entries(entry_ids=entry_ids, field=field)
        hashIndex.add(file_hash, entry_ids[0], libFile_relativePath)

        if tag_directories:
            print(f"tagging file {uploaded_file} with tags based on its directory hierarchy")
            LibUtils.add_directory_hierarchy(tagGraph, relativePath_filesDir, entry_ids[0])
        # Return the new path of the file in the library after moving it to the root
        return libFile_fullPath

    # TODO: Determine what kind of library this should be run on. Libraries already processed? What about those that have gone out-of-sync? What's the workflow here supposed to be?
    @staticmethod
    def flatten_library(tagGraph: TagGraph) -> None:
        lib = tagGraph.get_library()
        for entry in lib.all_entries():
            entry_full_path = lib.library_dir / entry.path
            is_flat = entry_full_path.parent == lib.library_dir

            if (is_flat and LibUtils.get_fieldValues(entry, "file_hash")): continue

            if not entry_full_path.exists():
                print(f"Entry path does not exist: {entry_full_path}")
                continue
            
            file_time = get_time(entry.path.stem)

            # Create default fields; the name keeps the original stem since the file is renamed below
            fields: list[TextField] = []
            if not LibUtils.get_fieldValues(entry, "file_hash"):
                fields.append(TextField(name="file_hash", value=FileSystemUtils.hash_file(entry_full_path), is_multiline=False))
            if not LibUtils.get_fieldValues(entry, "name"):
                fields.append(TextField(name="name", value=entry.path.stem, is_multiline=False))
            if file_time is not None and not LibUtils.get_fieldValues(entry, "filename_time"):
                fields.append(TextField(name="filename_time", value=file_time, is_multiline=False))
            for field in fields:
                lib.add_field_to_entries(entry_ids=entry.id, field=field)

            if is_flat:
                new_path = entry.path
            else:
                LibUtils.add_directory_hierarchy(tagGraph, entry.path, entry.id)
                new_path = FileSystemUtils.find_new_path(lib.library_dir, entry.path.suffix)
                dest_path = Path(shutil.move(entry_full_path, lib.library_dir / new_path))
                if dest_path != lib.library_dir / new_path:
                    print(f"Move failed: {entry_full_path} -> {lib.library_dir / new_path}")
                    continue
            
            lib.update_entry_path(entry.id, new_path)

    @staticmethod
    def merge_library(host: Library, target: Library) -> MergeResult:
        """
        Copy every target entry (file, fields, tags) into host. This operation is idempotent for rooted tag graphs.

        Files already in host (same hash and bytes) are not copied again; the target's fields and tags are duplicated onto the existing entry instead.
        """
        mg: MergeResult = MergeResult()

        host_graph = TagGraph.from_library(host)
        # Filter out built-in tags
        idMap_targetToHost: dict[int, int] = {tag.id: tag.id for tag in target.tags if tag.id <= RESERVED_TAG_END}
        for component in TagGraph.from_library(target).get_components():
            idMap_targetToHost |= host_graph.map_to(component)

        # Create a map of all known hashes and their entries in the host library for detecting duplicates from  the target library
        map_hashToFields: dict[str, list[EntryFields]] = {}
        for entry in host.all_entries(with_joins=True):
            for field in entry.text_fields:
                if field.name == "file_hash" and field.value:
                    map_hashToFields.setdefault(field.value, []).append(EntryFields(
                        entry_id=entry.id,
                        path=entry.path,
                        fields=set(entry.fields)
                    ))

        for entry in target.all_entries(with_joins=True):
            source = target.library_dir / entry.path
            if not source.is_file():
                print(f"Entry path does not exist: {source}")
                mg.missing.append(source)
                continue

            file_hash = FileSystemUtils.hash_file(source)
            candidates: list[EntryFields] = map_hashToFields.setdefault(file_hash, [])
            host_entryFields = EntryFields()
            existing = next(
                # Distinct files can share a hash, so each candidate is compared byte-for-byte.
                (candidate for candidate in candidates
                    if (host.library_dir / candidate.path).is_file()
                    and filecmp.cmp(source, host.library_dir / candidate.path, shallow=False)
                ),
                None,
            )
            if existing is not None:
                host_entryFields = existing
                print(f"{source} duplicates existing entry {host.library_dir / host_entryFields.path}; merged tags and fields instead of adding a new entry.")
                mg.deduplicated.append(source)
            else:
                host_entryFields.path = FileSystemUtils.find_new_path(host.library_dir, source.suffix)
                shutil.copy2(source, host.library_dir / host_entryFields.path)
                FileSystemUtils.validate_file(source, host.library_dir / host_entryFields.path)
                host_entryFields.entry_id = host.add_entries([Entry(
                    path=host_entryFields.path,
                    folder=host.folder,
                    fields=[],
                    date_created=entry.date_created,
                    date_modified=entry.date_modified,
                    date_added=entry.date_added,
                )])[0]
                host_entryFields.fields = set()
                map_hashToFields[file_hash].append(host_entryFields)
                mg.copied.append(source)

            fields = list(entry.fields)
            if not any(field.name == "file_hash" for field in fields):
                fields.append(TextField(name="file_hash", value=file_hash, is_multiline=False))
            if not any(field.name == "name" for field in fields):
                fields.append(TextField(name="name", value=Path(entry.filename).stem, is_multiline=False))
            for field in fields:
                if field not in host_entryFields.fields:
                    host.add_field_to_entries(entry_ids=host_entryFields.entry_id, field=field)
                    host_entryFields.fields.add(field)

            host.add_tags_to_entries(entry_ids=host_entryFields.entry_id, tag_ids=[idMap_targetToHost[tag.id] for tag in entry.tags])
            if (target.library_dir / entry.path).parent != target.library_dir:
                LibUtils.add_directory_hierarchy(host_graph, entry.path, host_entryFields.entry_id)

        return mg
