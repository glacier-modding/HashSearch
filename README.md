# HashSearch

HashSearch serves the API for [HitmanDB](https://github.com/glacier-modding/hitmandb.glaciermodding.org)
using C++17, cpp-httplib and a read-only SQLite database.

Originally written by 2kpr. See [LICENSE](LICENSE) for licensing information.
Third-party notices are copied to `build/licenses/` and to `/app/licenses/` in Docker.

## Build the database

Clone glacier-modding/Hitman-Hashes and glacier-modding/Hitman-Metadata
alongside HashSearch. Run from the HashSearch root with Python 3.9+.

    python build_database.py --metadata ../Hitman-Metadata --hashes ../Hitman-Hashes --output site.db

Regular and dynamic membership come from `resources/` and `dynamic/resources/`.
Paths are joined by type and hash from Hitman-Hashes. With the dynamic catalog
present, archive membership determines the dynamic flag. Older inputs without
that folder fall back to the path flag. A missing path stays unknown.
New archive members require an update to Hitman-Metadata. Builds can link
to multiple releases. Release target IDs index the elusive_targets array.
The generator checks archive totals and SQLite integrity before replacing
the output. Stop a running local instance before replacing its database.
Keep the generated database out of Git.

### HITMAPS image refresh

HashSearch serves the bundled URLs immediately and refreshes the HITMAN 2 and
HITMAN 3 directory listings in the background at startup and every six hours.
It fetches filenames using curl, without downloading images or writing to SQLite.
Keep curl and CA certificates available at runtime. The Docker image includes both.

Set `HASHSEARCH_MEDIA_REFRESH_SECONDS` to override the interval (minimum 60 seconds).
Set it to `0` to run offline with only bundled URLs. A cycle with no successful
listings or no matching paths retries within five minutes. Failed or empty
directories keep their previous entries. Successful directory listings replace
older entries. HITMAN 3 takes priority for a path present in both games.

The refresh is in memory. Each request sees one consistent index, including
image filters, result counts, details and comparisons. On restart the server
starts again with the bundled URLs. To seed them, run
`python index_media.py media.json` and pass `--media media.json` to the builder.
CI performs this step. An empty seed does not prevent runtime indexing.

Check `/health` for `mediaPaths` (matched image paths), `mediaDirectories`
(nonempty directories in the last successful cycle) and `mediaLastRefresh`
(Unix seconds, zero before the first successful cycle). Reload an open
HitmanDB tab to pick up a new catalog and thumbnails.

## Build from source

CMake 3.20+, a C/C++ compiler, Python 3.9+ for generation and tests.
The first configure needs network access. CMake FetchContent downloads
cpp-httplib 0.72.0, SQLite 3.55.0 (extension loading disabled) and
nlohmann/json 3.9.1, verifies SHA-256 checksums and caches sources under
build/_deps/. The runtime container needs no dependency downloads.

    cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
    cmake --build build --config Release --parallel 2
    ctest --test-dir build -C Release --output-on-failure
    ./build/hashsearch site.db 127.0.0.1 8047

On Visual Studio generators the executable is build/Release/hashsearch.exe.
The service expects site schema 4. A legacy text list or the previous
compatibility database does not contain the required archive relationships.

## HTTP API

GET /api/tree accepts the search filters and returns immediate folders
and files. Pass a returned folder token as the URL-encoded folder parameter
to expand it. The token unknown selects unassigned paths. Folder counts and
total cover all matching descendants. The same offset and limit apply to
folders and results independently. Continue until both folderCount and
fileCount are exhausted.


GET /health returns a status and the indexed row count. GET /api/catalog
returns the small metadata needed for navigation and controls. Individual
sections are available at /api/versions, /api/linked, /api/releases, /api/builds, /api/chunks,
/api/locations, /api/packages, /api/targets and /api/stats. Versions are
executable groups. The linked array maps each build index to its applicable
release records. /api/resources/ASEB/00004DB5952C2F4B returns one resource.
DEL is reserved for untyped patch deletions.

    GET /api/search?game=h3&version=3.300.0&location=Dartmoor&type=TEMP&known=no
    GET /api/compare?a=39&b=11&mode=add
    GET /api/export?game=h2&location=Miami&type=TEMP
    GET /api/export?format=json&a=39&b=11&mode=add
    GET /api/repository/export?snapshot=0&format=json
    GET /api/repository/export?snapshot=0&format=json&view=full
    GET /api/repository/export?snapshot=0&image=available&format=csv

Search and compare return total, offset, limit and results. Page size defaults
to 50 and caps at 250. The offset is zero-based. The export endpoint streams
all matching records, ignoring pagination. Use the same query including
a, b and mode to export comparisons. The previous POST /search is retired.

Both export routes accept `format=csv` (default) or `format=json` and stream a
single attachment. Resource CSV columns are `hash,type,path,packageSetId`.
Resource JSON defaults to `view=summary`, an array with `hash`, `type`, `path` and `resourcePackageCount`.
Use `format=json&view=full` on `/api/export` to stream the same resource objects
as search or comparison results, including `markedDynamic`, `packageSetId` and
`resourcePackages`. For example, `/api/export?format=json&view=full&type=TEMP`.

Repository exports require `snapshot` and accept the same filters as
`/api/repository/entries`. JSON defaults to `view=summary` with entry summaries
and image URLs. Use `format=json&view=full` for an array of original entry objects
including `ID_` and nested properties, without the API summary or image mappings.
CSV supports summaries only and contains `GUID,Name,Category`. Empty results produce an empty
JSON array or just the CSV header.

- q matches hash.type or path with ASCII case-insensitive literal substrings.
  A 16-digit hex query is an exact hash lookup. Partial text searches can scan
  the full index. The browser waits 300 ms after typing and cancels stale queries.
- type, game, version, location, release, store, archive and location_key support
  repeated values. Values within a filter are alternatives. Different filters
  must match together. Use release=h1%201.1.2%20(hotfix%202) to scope a version
  to its game. Use build or package for an individual zero-based record ID.
- known=yes|no, dynamic=yes|no, exclusive=one|multi, kind=base|patch|dlc|language|dynamic,
  status=present|DEL. Use kind=dynamic to restrict archive membership and
  dynamic=yes to find resources present in any dynamic archive. A resource
  shared across archive types has a single result with both sets of packages.
- et matches a normalized codename in known paths, not confirmed ownership.
  Locations identify archives, including shared content. This is historical
  membership, not a reconstruction of patch precedence or live ET availability.
- a and b identify packages. mode=add, lost, same or del selects only B,
  only A, both or explicit hash deletions in B, respectively.
- tests/api.py builds a fixture and exercises HTTP on localhost.

## Dynamic archives

Rebuild the database for schema 4 to include source ORES hashes. The catalog appends dynamic records
after regular builds and packages. `dynamicBuildStart` and `dynamicPackageStart`
give the first appended indexes. Dynamic builds include `dynamicBuildId`,
`serverVersion`, `storefront: "dynamic"` and global `resourcePackages` IDs.
Use the linked release labels for client versions. Server-only records use
a server label. Filter search, tree and export by `serverVersion=7.3.446` or
`kind=dynamic`. Pass global package IDs to the existing comparison endpoint.

## Repository API

Snapshot IDs are zero-based within a database build. Fetch the catalog and
snapshots together after a rebuild. A snapshot identifies a build and archive,
while `content` groups snapshots with the same extracted payload.

| GET route under `/api/repository/` | Parameters and response |
| --- | --- |
| `snapshots` | Array with id, build, package, archive, content, game and source. Filter by game, archive, build or source (regular or dynamic). |
| `categories?snapshot=0` | Category names mapped to counts. |
| `entries?snapshot=0` | Page with results, total, offset and limit (default 50, maximum 250). |
| `entries/{guid}?snapshot=0` | Original entry JSON, revision, label, category, images, ORES mappings and resolved resource paths. |
| `entries/{guid}/references?snapshot=0` | Incoming and outgoing entries in that snapshot. Supports q and category. |
| `entries/{guid}/history` | Snapshot and revision pairs. Filter by game, source or archive. Use catalog dates for chronological ordering. |
| `entries/{guid}/compare?before=0&after=1` | Both details and an RFC 6902 patch. An absent side is null. Both absent returns 404. |

Entry lists accept repeated `category`, `q` (literal text, up to 512 bytes) and
`field=name|json|gfxi|all`. Name search covers GUIDs, labels and categories.
The default searches these and JSON, plus exact 16-digit GFXI hashes. JSON
search scans the selected content. Debounce queries in the client.
For each image path, HashSearch checks the selected archive, earlier patches
of the same archive in descending numeric order, then the base RPKG. It skips
newer patches of that archive. If none match, it checks other archive families
in the same build in filename order. The first matching archive supplies all
distinct mappings for that path. The `archive` field identifies the ORES source.
The optional `oresHash` identifies the exact ORES resource in that archive.
If absent, use the archive and build to browse ORES resources. When the source
resource has a known path, the mapping also includes `oresPath`.
Entry details, comparisons, GFXI searches and filtered exports use this order.

Category priority follows [GlacierKit](https://github.com/atampy25/glacierkit/blob/main/src-tauri/src/event_handling/repository_patch.rs)
with additional rules for earlier builds and thumbnails.

`image=any` requires an image path, `none` selects entries without one,
`available` requires an indexed URL and `unavailable` requires paths with
no indexed URL. Check `repositoryMediaIndexed` in the catalog first.
URLs reflect the latest indexed filenames. The API does not request individual images.
Mappings are scoped to the selected build. Dynamic archives have no ORES files
and do not inherit speculative mappings from client releases.

## Search performance

At startup the server packs lowercase hashes, types and paths into a shared
read-only memory cache. Plain substring searches on `/api/search` with optional
`type`, `limit` and `offset` scan this cache in result order. SQLite supplies
the full records for the requested page. Exact hashes, advanced filters,
comparisons, exports and tree queries continue to use SQLite directly.

The cache added about 280 MiB to the working set in a local test with 1.66 million
non-deletion records. Memory use varies with the size of the indexed paths.
For a smaller footprint set `HASHSEARCH_DISABLE_TEXT_CACHE=1` before starting
the server. Leave the variable unset to enable the cache. This requires no
database migration or client changes.

## Docker and GHCR

Generate site.db first for local builds.

    docker build -t hashsearch .
    docker run --rm --read-only -p 127.0.0.1:8047:8000 hashsearch

Check http://127.0.0.1:8047/health. The root returns 404. The container includes
/data/site.db. Remove any old database bind mount when switching to this
image. HASHSEARCH_DB, HOST and PORT override the default settings.

The workflow checks out the two public data repositories, generates SQLite,
builds the image and checks the running service. Pull requests only test.
Main publishes ghcr.io/glacier-modding/hashsearch:latest and a tag derived
from all three Git revisions. Each build reads the latest default branches of both data repositories.
After a data update, run the HashSearch workflow manually on main to refresh the image.
Publishing does not restart an existing deployment. Pull the new image and
recreate the container on the host. The previous POST /search is retired.

Deploy the frontend separately. On the website host, replace the old
FastCGI search route with an HTTP reverse proxy. Preserve the /api/ prefix.
For Nginx on the same host with the port mapping above:

    location /api/ {
        proxy_pass http://127.0.0.1:8047;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

Keep the website root on the static host. The backend only serves
/api/* and /health. Coordinate the frontend and API rollout.
