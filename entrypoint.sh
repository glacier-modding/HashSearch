#!/bin/sh
set -eu
db="${HASHSEARCH_DB:-/data/site.db}"
if [ ! -r "$db" ] || [ ! -f "$db" ]; then
    echo "Missing or unreadable SQLite database at $db" >&2
    exit 1
fi
exec /app/hashsearch "$db" "${HOST:-0.0.0.0}" "${PORT:-8000}"
