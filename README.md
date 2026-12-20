# tagstore
Service utilizing tagstudio to allow file uploads to a library hosted on an arbitrary flat filesystem.

Core restricting assumptions for librarys
- A root tag is a tag with no parents
- All the parents of a tag must have unique names
- All the children of a tag must have unique names
- All root tags must be unique

Effects of this dogma
- When merging libraries, only tag structures with one or more roots may be automatically merged
    - Structures without a root are not necessarily unique
- A directory structure is converted into a tag structure with a single root

## Usage

Administration is done with two utilities:
- The TagStudio GUI: Open your library and manipuilate tags manually
- The TagStore CLI: Backup and bulk operations that aren't supported in TagStudio (at the time of writing)

Ordinary users use the TagStore API:
- Guests: Limited read-access
- Viewers: Universal read-access
- Editors: Upload access and universal read-access

To protect the `.env` file with your bucket credentials:
```bash
# TODO: check/fix
chmod 600 .env
chown .env $service_user
```

## Staging

Is it possible for a TagGraph to become out of sync with its library? Certainly. This is why I should set up strict operating procedures for how the Graph is created, updated, operated on, and destroyed.
- It is only ever initialized from a library. That library is kept as an internal property.
- Whenever a method creates a TagGraph, it should not update that graph's library until all operations are complete.
    - There should be an update() method to refresh the graph with the new library.
- 

- Files that compose a library: (flat file system, .TagStudio/ts_library.sqlite, and .TagStudio/ts_ignore)

# Personal deployment

Geological redundancy handled by B2 Backblaze. Working file system is local to my personal PC. 