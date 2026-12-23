# HashSearch

C++17, cpp-httplib and read-only SQLite, serving the API for [HitmanDB](https://github.com/glacier-modding/hitmandb.glaciermodding.org).
Based on glacier-modding/HashSearch 4711a7d22ab295693a6e69362701039d6c5d254c,
originally written by 2kpr. See LICENSE. Third-party notices are copied to build/licenses/ and /app/licenses/ in Docker.

## Build the database

Clone glacier-modding/Hitman-Hashes and glacier-modding/Hitman-Metadata
alongside HashSearch. Run from the HashSearch root with Python 3.9+.

    python build_database.py --metadata ../Hitman-Metadata --hashes ../Hitman-Hashes --output site.db

Resource membership comes from resources/*.json. Paths and dynamic flags
are joined by type and hash from paths/*.json. A missing path stays unknown.
New archive members require an update to Hitman-Metadata. Builds can link
to multiple releases. Release target IDs index the elusive_targets array.
The generator checks archive totals and SQLite integrity before replacing
the output. Stop a running local instance before replacing its database.
Keep the generated database out of Git.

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
The service expects site schema 2. A legacy text list or the previous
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

Search and compare return total, offset, limit and results. Page size defaults
to 50 and caps at 250. The offset is zero-based. The export endpoint streams
all matching records, ignoring pagination. Use the same query including
a, b and mode to export comparisons. The previous POST /search is retired.

- q matches hash.type or path with ASCII case-insensitive literal substrings.
  A 16-digit hex query is an exact hash lookup. Partial text searches can scan
  the full index. The browser waits 300 ms after typing and cancels stale queries.
- type, game, version, location, release, store, archive and location_key support
  repeated values. Values within a filter are alternatives. Different filters
  must match together. Use release=h1%201.1.2%20(hotfix%202) to scope a version
  to its game. Use build or package for an individual zero-based record ID.
- known=yes|no, dynamic=yes|no, exclusive=one|multi, kind=base|patch|dlc|language,
  status=present|DEL. A missing dynamic flag means unmarked. The UI disables
  distribution filtering if no source entry is marked.
- et matches a normalized codename in known paths, not confirmed ownership.
  Locations identify archives, including shared content. This is historical
  membership, not a reconstruction of patch precedence or live ET availability.
- a and b identify packages. mode=add, lost, same or del selects only B,
  only A, both or explicit hash deletions in B, respectively.
- tests/api.py builds a fixture and exercises HTTP on localhost.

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
