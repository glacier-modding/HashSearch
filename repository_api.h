// Included inside the server's private namespace, after the SQLite and HTTP helpers.
namespace repository_api {
// Compute once at startup. Different archives can contain identical revision sets.
json statistics(Database &db) {
    json result = json::object();
    Statement games(db, "SELECT DISTINCT game FROM snapshots");
    Statement contents(db, "SELECT DISTINCT content FROM snapshots WHERE game=?");
    Statement members(db, "SELECT revision,guid FROM membership WHERE content=? ORDER BY guid");
    while (games.next()) {
        const string game = games.text(0);
        unordered_set<string> ids;
        unordered_set<int> revisions;
        set<vector<int>> snapshots;
        contents.bind(1, game);
        while (contents.next()) {
            vector<int> snapshot;
            members.bind(1, contents.integer(0));
            while (members.next()) {
                const int revision = members.integer(0);
                snapshot.push_back(revision);
                if (revisions.insert(revision).second) {
                    ids.insert(members.text(1));
                }
            }
            members.reset();
            snapshots.insert(move(snapshot));
        }
        contents.reset();
        result[game] = {{"uniqueIds", ids.size()}, {"revisions", revisions.size()},
                        {"snapshots", snapshots.size()}};
    }
    return result;
}

struct Snapshot {
    int id;
    int content;
    int build;
    string archive;
};

Snapshot snapshot(Database &db, const Request &request, const string &key) {
    int id = number(request, key, -1, 10000000);
    Statement row(db, "SELECT content,build,archive FROM snapshots WHERE id=?");
    row.bind(1, id);
    if (!row.next()) {
        throw BadRequest("Missing or invalid " + key);
    }
    return {id, row.integer(0), row.integer(1), row.text(2)};
}

json snapshots(Database &db, const Request &request) {
    Where where;
    for (string key : {"game", "source", "archive"}) {
        where.values(request, key, key);
    }
    if (request.has_param("build")) {
        where.match("build=?", to_string(number(request, "build", 0, 10000000)));
    }
    string sql = "SELECT id,build,package,game,source,archive,content FROM snapshots" +
                 where.sql + " ORDER BY id";
    Statement rows(db, sql.c_str());
    where.apply(rows);
    json result = json::array();
    while (rows.next()) {
        result.push_back({{"id", rows.integer(0)}, {"build", rows.integer(1)},
                          {"package", rows.integer(2)}, {"game", rows.text(3)},
                          {"source", rows.text(4)}, {"archive", rows.text(5)},
                          {"content", rows.integer(6)}});
    }
    return result;
}

json summary(Statement &row) {
    return {{"id", row.text(0)}, {"name", row.text(1)}, {"category", row.text(2)},
            {"revision", row.integer(3)}};
}

string image_filter(const Request &request) {
    return choice(request, "image", {"available", "unavailable", "none", "any"});
}

bool matches_image(Statement &row, const string &image, const media::Snapshot &images) {
    if (image != "available" && image != "unavailable") return true;
    return (images.available.count(row.integer(3)) != 0) == (image == "available");
}

json entry(Statement &row, const media::Snapshot &images) {
    auto item = summary(row);
    item["images"] = images.resolve(row.text(4));
    return item;
}

struct ArchiveVersion {
    string_view family;
    int patch = -1;
};

ArchiveVersion archive_version(string_view name) {
    if (name.size() < 6 || name.substr(name.size() - 5) != ".rpkg") return {name};
    name.remove_suffix(5);
    const auto pos = name.rfind("patch");
    if (pos == string_view::npos || pos == 0) return {name};
    const auto digits = name.substr(pos + 5);
    int patch = 0;
    const auto end = digits.data() + digits.size();
    const auto parsed = from_chars(digits.data(), end, patch);
    if (parsed.ec != errc{} || parsed.ptr != end || patch < 0) return {name};
    return {name.substr(0, pos), patch};
}

// A NULL rank excludes newer patches, including when the base is selected.
void mapping_rank(sqlite3_context *ctx, int, sqlite3_value **args) {
    const auto name = reinterpret_cast<const char *>(sqlite3_value_text(args[0]));
    const auto selected = reinterpret_cast<const char *>(sqlite3_value_text(args[1]));
    if (!name || !selected) return;
    const auto candidate = archive_version(name);
    const auto current = archive_version(selected);
    if (string_view(name) == selected) {
        sqlite3_result_int64(ctx, 1LL << 32);
    } else if (candidate.family != current.family) {
        sqlite3_result_int(ctx, 0);
    } else if (candidate.patch < current.patch) {
        sqlite3_result_int64(ctx, 2LL + candidate.patch);
    }
}

void register_mapping_rank(Database &db) {
    if (sqlite3_create_function(db.handle.get(), "mapping_rank", 2, SQLITE_UTF8 | SQLITE_DETERMINISTIC,
                                nullptr, mapping_rank, nullptr, nullptr) != SQLITE_OK) {
        throw runtime_error(sqlite3_errmsg(db.handle.get()));
    }
}

// Select one source for each path before filtering by GFXI hash.
const string preferred_mapping =
    " AND g.archive=(SELECT m.archive FROM mappings m WHERE m.build=g.build AND m.path=g.path "
    "AND mapping_rank(m.archive,?) IS NOT NULL "
    "ORDER BY mapping_rank(m.archive,?) DESC,m.archive LIMIT 1)";

unique_ptr<Statement> entry_rows(Database &db, const Request &request, Snapshot snap,
                                 const string &image, bool full = false) {
    string term = lower_ascii(request.get_param_value("q"));
    if (term.size() > 512) {
        throw BadRequest("Search term too long");
    }
    string field = choice(request, "field", {"name", "json", "gfxi", "all"});
    Where where;
    where.match("m.content=?", to_string(snap.content));
    where.values(request, "category", "r.category");
    if (!image.empty()) {
        if (image == "none") {
            where.sql += " AND r.images='{}'";
        } else {
            where.sql += " AND r.images<>'{}'";
        }
    }

    if (!term.empty()) {
        bool hash = term.size() == 16 && term.find_first_not_of("0123456789abcdef") == string::npos;
        string predicate;
        if (field != "gfxi") {
            predicate = "instr(r.summary,?)";
            where.args.push_back(term);
            if (field != "name") {
                predicate += " OR instr(lower(r.body),?)";
                where.args.push_back(term);
            }
        }
        if (field == "gfxi" || (hash && field != "name" && field != "json")) {
            if (!hash) {
                throw BadRequest("Expected a 16-digit GFXI hash");
            }
            if (!predicate.empty()) {
                predicate += " OR ";
            }
            predicate += "EXISTS (SELECT 1 FROM json_each(r.images) img "
                         "JOIN mappings g ON g.path=img.key WHERE g.build=? AND g.hash=?" +
                         preferred_mapping + ")";
            where.args.push_back(to_string(snap.build));
            where.args.push_back(upper_ascii(term));
            where.args.push_back(snap.archive);
            where.args.push_back(snap.archive);
        }
        where.sql += " AND (" + predicate + ")";
    }

    string sql = "SELECT r.guid,r.name,r.category,r.id,";
    sql += full ? "r.body" : "r.images";
    sql += " FROM membership m JOIN revisions r ON r.id=m.revision" + where.sql + " ORDER BY m.guid";
    auto rows = make_unique<Statement>(db, sql.c_str());
    where.apply(*rows);
    return rows;
}

json entries(Database &db, const Request &request, Snapshot snap,
             const media::Snapshot &images) {
    int limit = number(request, "limit", 50, 250);
    int offset = number(request, "offset", 0, 2147483647);
    const auto image = image_filter(request);
    auto rows = entry_rows(db, request, snap, image);
    json results = json::array();
    int total = 0;
    while (rows->next()) {
        if (!matches_image(*rows, image, images)) continue;
        if (total++ < offset || static_cast<int>(results.size()) >= limit) continue;
        results.push_back(entry(*rows, images));
    }
    return {{"results", results}, {"total", total}, {"limit", limit}, {"offset", offset}};
}

void export_entries(const string &file, const Request &request, Response &response,
                    shared_ptr<const media::Snapshot> images) {
    auto db = make_shared<Database>(file);
    register_mapping_rank(*db);
    const auto snap = snapshot(*db, request, "snapshot");
    const auto image = image_filter(request);
    const bool full = choice(request, "view", {"summary", "full"}) == "full";
    if (full && request.get_param_value("format") != "json") {
        throw BadRequest("Full entries require format=json");
    }
    auto rows = entry_rows(*db, request, snap, image, full);
    const auto filename = "repository-" + to_string(snap.id) + (full ? "-full" : "");
    stream_export(response, request, filename, "GUID,Name,Category",
                  db, move(rows), [images, image, full](Statement &row, bool as_json) -> string {
        if (!matches_image(row, image, *images)) return {};
        if (full) return row.text(4);
        if (as_json) return entry(row, *images).dump();
        return csv_quote(row.text(0), true) + "," + csv_quote(row.text(1), true) +
               "," + csv_quote(row.text(2), true);
    });
}

json detail(Database &db, Snapshot snap, const string &guid, const media::Snapshot &images) {
    Statement row(db, "SELECT r.guid,r.name,r.category,r.id,r.body,r.images,r.hashes "
                      "FROM membership m JOIN revisions r ON r.id=m.revision "
                      "WHERE m.content=? AND m.guid=?");
    row.bind(1, snap.content);
    row.bind(2, guid);
    if (!row.next()) {
        return nullptr;
    }
    auto result = summary(row);
    result["snapshot"] = snap.id;
    result["entry"] = json::parse(row.text(4));
    result["images"] = images.resolve(row.text(5));
    result["mappings"] = json::array();
    const string sql = "SELECT g.hash,g.gfxi,g.archive,coalesce(g.ores_hash,''),coalesce(o.path,'') "
                       "FROM mappings g LEFT JOIN resources o ON o.type='ORES' AND o.hash=g.ores_hash "
                       "WHERE g.build=? AND g.path=?" + preferred_mapping +
                       " ORDER BY g.hash,g.gfxi";
    Statement maps(db, sql.c_str());
    maps.bind(1, snap.build);
    maps.bind(3, snap.archive);
    maps.bind(4, snap.archive);
    for (auto it = result["images"].begin(); it != result["images"].end(); ++it) {
        maps.bind(2, it.key());
        while (maps.next()) {
            json mapping = {{"image", it.key()}, {"hash", maps.text(0)},
                            {"path", maps.text(1)}, {"archive", maps.text(2)}};
            const auto source = maps.text(3);
            if (!source.empty()) mapping["oresHash"] = source;
            const auto source_path = maps.text(4);
            if (!source_path.empty()) mapping["oresPath"] = source_path;
            result["mappings"].push_back(move(mapping));
        }
        maps.reset();
    }
    result["resources"] = json::array();
    Statement lookup(db, "SELECT hash,type,path FROM resources WHERE hash=? AND type<>'DEL'");
    auto hashes = json::parse(row.text(6));
    for (auto &key : hashes) {
        lookup.bind(1, key.get<string>());
        while (lookup.next()) {
            result["resources"].push_back({{"hash", lookup.text(0)}, {"type", lookup.text(1)},
                                           {"path", lookup.text(2)}});
        }
        lookup.reset();
    }
    return result;
}

json references(Database &db, const Request &request, Snapshot snap, const string &guid) {
    Statement selected(db, "SELECT revision FROM membership WHERE content=? AND guid=?");
    selected.bind(1, snap.content);
    selected.bind(2, guid);
    if (!selected.next()) {
        return nullptr;
    }

    json result;
    for (bool incoming : {false, true}) {
        Where where;
        where.match("m.content=?", to_string(snap.content));
        if (incoming) {
            where.match("f.target=?", guid);
        } else {
            where.match("f.revision=?", to_string(selected.integer(0)));
        }
        where.values(request, "category", "r.category");
        where.match("instr(r.summary,?)", lower_ascii(request.get_param_value("q")));
        string sql = "SELECT r.guid,r.name,r.category,r.id FROM refs f JOIN membership m ON ";
        sql += incoming ? "m.revision=f.revision" : "m.guid=f.target";
        sql += " JOIN revisions r ON r.id=m.revision" + where.sql + " ORDER BY r.name,m.guid";
        Statement rows(db, sql.c_str());
        where.apply(rows);
        auto &items = result[incoming ? "incoming" : "outgoing"];
        items = json::array();
        while (rows.next()) {
            items.push_back(summary(rows));
        }
    }
    return result;
}

json history(Database &db, const Request &request, const string &guid) {
    Where where;
    where.match("m.guid=?", guid);
    for (string key : {"game", "source", "archive"}) {
        where.values(request, key, key);
    }
    string sql = "SELECT s.id,m.revision FROM membership m JOIN snapshots s "
                 "ON s.content=m.content" + where.sql + " ORDER BY s.id";
    Statement rows(db, sql.c_str());
    where.apply(rows);
    json result = json::array();
    while (rows.next()) {
        result.push_back({{"snapshot", rows.integer(0)}, {"revision", rows.integer(1)}});
    }
    return result;
}

void handle(const string &file, const Request &request, Response &response,
            const media::Snapshot &images) {
    if (request.params.size() > 300) {
        throw BadRequest("Too many filters");
    }
    Database db(file);
    register_mapping_rank(db);
    sqlite3_progress_handler(db.handle.get(), 50000, [](void *p) -> int {
        return static_cast<const Request *>(p)->is_connection_closed() ? 1 : 0;
    }, const_cast<Request *>(&request));

    json result;
    if (request.path == "/api/repository/snapshots") {
        result = snapshots(db, request);
    } else if (request.path == "/api/repository/entries") {
        result = entries(db, request, snapshot(db, request, "snapshot"), images);
    } else if (request.path == "/api/repository/categories") {
        auto snap = snapshot(db, request, "snapshot");
        Statement rows(db, "SELECT category,count(*) FROM membership m JOIN revisions r "
                           "ON r.id=m.revision WHERE content=? GROUP BY category");
        rows.bind(1, snap.content);
        result = json::object();
        while (rows.next()) {
            result[rows.text(0)] = rows.integer(1);
        }
    } else {
        auto guid = lower_ascii(request.matches[1].str());
        auto action = request.matches[2].str();
        if (action == "history") {
            result = history(db, request, guid);
        } else if (action == "compare") {
            auto before = detail(db, snapshot(db, request, "before"), guid, images);
            auto after = detail(db, snapshot(db, request, "after"), guid, images);
            if (!before.is_null() || !after.is_null()) {
                result = {{"before", before}, {"after", after},
                          {"changes", json::diff(
                              before.is_null() ? json(nullptr) : before.at("entry"),
                              after.is_null() ? json(nullptr) : after.at("entry"))}};
            }
        } else {
            auto snap = snapshot(db, request, "snapshot");
            result = action == "references" ? references(db, request, snap, guid)
                                             : detail(db, snap, guid, images);
        }
    }
    if (result.is_null()) {
        reply(response, {{"error", "Entry not found"}}, 404);
    } else {
        reply(response, result);
    }
}
} // namespace repository_api
