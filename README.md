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

