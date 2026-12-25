#include <httplib.h>
#include <sqlite3.h>
#include <nlohmann/json.hpp>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <ctime>
#include <mutex>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <charconv>
#include <cstdlib>
#include <utility>
#include <algorithm>
#include <vector>
#include <iostream>
#include <initializer_list>
#include <memory>
#include <map>
#include <set>
#include <string_view>
#include <stdexcept>
#include <string>

using json = nlohmann::json;
using namespace std;

namespace {
string lower_ascii(string s) {
    for (char &c : s) {
        if (c >= 'A' && c <= 'Z') {
            c += 'a' - 'A';
        }
    }
    return s;
}

string upper_ascii(string s) {
    for (char &c : s) {
        if (c >= 'a' && c <= 'z') {
            c -= 'a' - 'A';
        }
    }
    return s;
}

struct Database {
    unique_ptr<sqlite3, decltype(&sqlite3_close)> handle{nullptr, sqlite3_close};

    Database(const string &file, bool writable = false) {
        sqlite3 *db = nullptr;
        int flags = writable ? SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE : SQLITE_OPEN_READONLY;
        int rc = sqlite3_open_v2(file.c_str(), &db, flags, nullptr);
        handle.reset(db);
        if (rc != SQLITE_OK) {
            throw runtime_error(sqlite3_errmsg(db));
        }
        sqlite3_busy_timeout(db, 3000);
    }

    void exec(const char *sql) {
        if (sqlite3_exec(handle.get(), sql, nullptr, nullptr, nullptr) != SQLITE_OK) {
            throw runtime_error(sqlite3_errmsg(handle.get()));
        }
    }
};

class Statement {
    sqlite3 *db;
    sqlite3_stmt *stmt = nullptr;

    void check(int code) {
        if (code != SQLITE_OK) {
            throw runtime_error(sqlite3_errmsg(db));
        }
    }

public:
    Statement(Database &database, const char *sql) : db(database.handle.get()) {
        check(sqlite3_prepare_v2(db, sql, -1, &stmt, nullptr));
    }

    Statement(const Statement &) = delete;

    ~Statement() { sqlite3_finalize(stmt); }

    void bind(int i, const string &s) {
        check(sqlite3_bind_text(stmt, i, s.data(), static_cast<int>(s.size()), SQLITE_TRANSIENT));
    }

    void bind(int i, sqlite3_int64 n) { check(sqlite3_bind_int64(stmt, i, n)); }

    bool next() {
        int code = sqlite3_step(stmt);
        if (code == SQLITE_ROW) {
            return true;
        }
        if (code != SQLITE_DONE) {
            throw runtime_error(sqlite3_errmsg(db));
        }
        return false;
    }

    string text(int i) {
        auto p = sqlite3_column_text(stmt, i);
        if (!p) {
            throw runtime_error("Missing database value");
        }
        return string(reinterpret_cast<const char *>(p), sqlite3_column_bytes(stmt, i));
    }

    int integer(int i) { return sqlite3_column_int(stmt, i); }

    void reset() { check(sqlite3_reset(stmt)); }
};

struct BadRequest : runtime_error {
    using runtime_error::runtime_error;
};

using Request = httplib::Request;
using Response = httplib::Response;

void reply(Response &response, const json &body, int code = 200) {
    response.status = code;
    response.set_content(body.dump(), "application/json");
}

int number(const Request &request, const string &key, int fallback, int maxValue) {
    if (!request.has_param(key)) {
        return fallback;
    }
    auto s = request.get_param_value(key);
    int result = 0;
    auto end = s.data() + s.size();
    auto parsed = from_chars(s.data(), end, result);
    if (parsed.ec != errc{} || parsed.ptr != end || result < 0 || result > maxValue) {
        throw BadRequest("Invalid " + key);
    }
    return result;
}

string choice(const Request &request, const string &key, initializer_list<string> allowed) {
    string v = request.get_param_value(key);
    if (!v.empty() && find(allowed.begin(), allowed.end(), v) == allowed.end()) {
        throw BadRequest("Invalid " + key);
    }
    return v;
}

// Pack searchable text in primary-key order. A NUL separates HASH.TYPE from
// the path so a literal match cannot cross the two fields.
struct SearchBlock {
    string type;
    string text;
    vector<size_t> offsets{0};

    explicit SearchBlock(string key) : type(move(key)) {}

    string_view row(size_t i) const {
        return string_view(text).substr(offsets[i], offsets[i + 1] - offsets[i]);
    }
};

struct Index {
    vector<SearchBlock> blocks;
    json catalog;
    vector<vector<int>> members;
    vector<bool> shared;
    int packages;
    int total = 0;

    explicit Index(Database &db) {
        Statement version(db, "PRAGMA user_version");
        if (!version.next() || version.integer(0) != 3) {
            throw runtime_error("Expected HitmanDB site schema 3");
        }

        Statement info(db, "SELECT name,value FROM catalog");
        while (info.next()) {
            catalog[info.text(0)] = json::parse(info.text(1));
        }

        Statement flags(db, "SELECT count(*) FROM resources WHERE dynamic=1");
        flags.next();
        catalog["dynamicCount"] = flags.integer(0);
        packages = static_cast<int>(catalog.at("packages").size());
        for (auto &stat : catalog.at("stats")) {
            total += stat.at(0).get<int>();
        }

        // Keep this optional for memory-constrained deployments.
        if (!getenv("HASHSEARCH_DISABLE_TEXT_CACHE")) {
            Statement rows(db, "SELECT type, lower(hash||'.'||type||char(0)||path) "
                               "FROM resources WHERE type<>'DEL' ORDER BY type,hash");
            while (rows.next()) {
                auto type = rows.text(0);
                if (blocks.empty() || blocks.back().type != type ||
                    blocks.back().text.size() >= 1024 * 1024) {
                    blocks.emplace_back(type);
                }
                auto &block = blocks.back();
                block.text += rows.text(1);
                block.offsets.push_back(block.text.size());
            }
        }

        Statement sets(db, "SELECT id,members,shared FROM package_sets ORDER BY id");
        while (sets.next()) {
            if (sets.integer(0) != static_cast<int>(members.size())) {
                throw runtime_error("Broken set index");
            }
            members.push_back(json::parse(sets.text(1)).get<vector<int>>());
            shared.push_back(sets.integer(2) != 0);
        }
        if (members.empty() || !packages) {
            throw runtime_error("Empty metadata");
        }
    }
};

struct Where {
    string sql = " WHERE 1";
    vector<string> args;

    bool empty() const { return sql == " WHERE 1"; }

    void match(const string &condition, const string &value) {
        sql += " AND " + condition;
        args.push_back(value);
    }

    void values(const Request &request, const string &key, const string &column) {
        auto range = request.params.equal_range(key);
        string marks;
        for (auto it = range.first; it != range.second; ++it) {
            if (it->second.empty()) {
                continue;
            }
            if (!marks.empty()) {
                marks += ",";
            }
            marks += "?";
            args.push_back(it->second);
        }
        if (!marks.empty()) {
            sql += " AND " + column + " IN (" + marks + ")";
        }
    }

    void apply(Statement &statement) const {
        int i = 1;
        for (auto &s : args) {
            statement.bind(i++, s);
        }
    }
};

string compact(string s) {
    s = lower_ascii(s);
    s.erase(remove_if(
                s.begin(), s.end(),
                [](unsigned char c) { return !(c >= 'a' && c <= 'z') && !(c >= '0' && c <= '9'); }),
            s.end());
    return s;
}

#include "media.h"

string csv_quote(const string &value, bool protect = false) {
    string field = "\"";
    const auto first = value.find_first_not_of(" \t\n\r\f\v");
    if (protect && first != string::npos && string_view("=+-@").find(value[first]) != string_view::npos) {
        field += '\'';
    }
    for (char c : value) {
        if (c == '"') field += '"';
        field += c;
    }
    return field + '"';
}

// cpp-httplib invokes the provider after the route handler returns. Finalize the
// cursor before releasing its connection and any SQLite filter state.
struct ExportCursor {
    shared_ptr<void> owner;
    unique_ptr<Statement> rows;
    bool first = true;
};

template <typename Encode>
void stream_export(Response &response, const Request &request, const string &name,
                   const string &header, shared_ptr<void> owner, unique_ptr<Statement> rows,
                   Encode encode) {
    const bool as_json = choice(request, "format", {"csv", "json"}) == "json";
    auto cursor = make_shared<ExportCursor>(ExportCursor{move(owner), move(rows)});
    response.set_header("Content-Disposition", "attachment; filename=" + name +
                        (as_json ? ".json" : ".csv"));
    response.set_chunked_content_provider(
        as_json ? "application/json" : "text/csv; charset=utf-8",
        [cursor, header, as_json, encode](size_t offset, httplib::DataSink &sink) {
            try {
                string chunk;
                if (!offset) chunk = as_json ? "[" : header + "\r\n";
                while (cursor->rows->next()) {
                    auto record = encode(*cursor->rows, as_json);
                    if (record.empty()) continue;
                    if (as_json && !cursor->first) chunk += ",\n";
                    cursor->first = false;
                    chunk += record;
                    if (!as_json) chunk += "\r\n";
                    if (chunk.size() >= 65536) return sink.write(chunk.data(), chunk.size());
                }
                if (as_json) chunk += "]\n";
                if (!chunk.empty() && !sink.write(chunk.data(), chunk.size())) return false;
                sink.done();
                return true;
            } catch (const exception &error) {
                cerr << "Export failed: " << error.what() << endl;
                return false;
            }
        });
}

#include "repository_api.h"

struct Query {
    const Index &index;
    vector<unsigned char> mask;
    Where rows;
    bool unfiltered;
    bool textSearch = false;
    Database db; // destroyed before the membership mask used by SQLite

    Query(const Index &index, const string &file, const Request &request) : index(index), db(file) {
        if (request.params.size() > 300) {
            throw BadRequest("Too many filters");
        }

        const auto scopes = scope_filters(request);
        string exclusive = choice(request, "exclusive", {"one", "multi"});
        string mode = choice(request, "mode", {"add", "lost", "same", "del"});

        filter_packages(request, scopes, exclusive, mode);
        filter_resources(request, mode);
        filter_target(request);
        filter_search(request);
        unfiltered = rows.sql == " WHERE 1 AND type<>'DEL'";
    }

private:
    static Where scope_filters(const Request &request) {
        Where scopes;
        for (string key : {"game", "store", "version", "location", "archive", "location_key"}) {
            scopes.values(request, key, key);
        }
        scopes.values(request, "release", "(game||' '||version)");
        for (string key : {"build", "package"}) {
            if (request.has_param(key)) {
                scopes.match(key + "=?", to_string(number(request, key, 0, 10000000)));
            }
        }

        string kind = choice(request, "kind", {"base", "patch", "dlc", "language", "dynamic"});
        if (kind == "dynamic") {
            scopes.sql += " AND store='dynamic'";
        }
        scopes.values(request, "serverVersion", "server_version");
        if (kind == "base") {
            scopes.sql += " AND (archive GLOB 'chunk[0-9]*.rpkg' "
                          "OR archive GLOB '*.pc_package') "
                          "AND archive NOT LIKE '%lang%' AND archive NOT LIKE '%patch%'";
        }
        if (kind == "patch") {
            scopes.sql += " AND archive LIKE '%patch%'";
        }
        if (kind == "dlc") {
            scopes.sql += " AND archive LIKE 'dlc%'";
        }
        if (kind == "language") {
            scopes.sql += " AND archive LIKE '%lang%'";
        }

        return scopes;
    }

    vector<bool> selected_packages(const Where &scopes) {
        vector<bool> selected(index.packages, true);
        if (scopes.empty()) {
            return selected;
        }

        fill(selected.begin(), selected.end(), false);
        string sql = "SELECT DISTINCT package FROM scope" + scopes.sql;
        Statement statement(db, sql.c_str());
        scopes.apply(statement);
        while (statement.next()) {
            selected.at(statement.integer(0)) = true;
        }

        return selected;
    }

    static bool matches_comparison(const string &mode, bool inA, bool inB) {
        if (mode.empty()) {
            return true;
        }
        if (mode == "add") {
            return inB && !inA;
        }
        if (mode == "lost") {
            return inA && !inB;
        }
        if (mode == "same") {
            return inA && inB;
        }
        return mode == "del" && inB;
    }

    void filter_packages(const Request &request, const Where &scopes, const string &exclusive,
                         const string &mode) {
        const int packageA = number(request, "a", -1, index.packages - 1);
        const int packageB = number(request, "b", -1, index.packages - 1);
        if (!mode.empty() && (packageA < 0 || packageB < 0)) {
            throw BadRequest("Comparison needs packages a and b");
        }
        if (scopes.empty() && exclusive.empty() && mode.empty()) {
            return;
        }

        const auto selected = selected_packages(scopes);
        mask.resize(index.members.size());
        for (size_t setId = 0; setId < mask.size(); ++setId) {
            if (!exclusive.empty() && index.shared[setId] != (exclusive == "multi")) {
                continue;
            }
            bool hasSelectedPackage = false, inA = false, inB = false;
            for (int packageId : index.members[setId]) {
                hasSelectedPackage |= selected.at(packageId);
                inA |= packageId == packageA;
                inB |= packageId == packageB;
            }

            mask[setId] = hasSelectedPackage && matches_comparison(mode, inA, inB);
        }

        apply_package_mask();
    }

    void apply_package_mask() {
        if (count_if(mask.begin(), mask.end(), [](int v) { return v != 0; }) <= 256) {
            // Small comparisons can seek the set index directly.
            string ids = "-1";
            for (size_t i = 0; i < mask.size(); ++i) {
                if (mask[i]) {
                    ids += "," + to_string(i);
                }
            }
            rows.sql += " AND sid IN (" + ids + ")";

            return;
        }

        // Share a compact membership predicate between count, page and export.
        int rc = sqlite3_create_function(
            db.handle.get(), "accepted", 1, SQLITE_UTF8 | SQLITE_DETERMINISTIC, this,
            [](sqlite3_context *ctx, int, sqlite3_value **v) {
                auto &bits = static_cast<Query *>(sqlite3_user_data(ctx))->mask;
                auto id = static_cast<size_t>(sqlite3_value_int(v[0]));
                sqlite3_result_int(ctx, id < bits.size() && bits[id]);
            },
            nullptr, nullptr);
        if (rc != SQLITE_OK) {
            throw runtime_error("Cannot create set predicate");
        }
        rows.sql += " AND accepted(sid)";
    }

    void filter_resources(const Request &request, const string &mode) {
        bool deleted = choice(request, "status", {"DEL", "present"}) == "DEL" || mode == "del";
        rows.sql += deleted ? " AND type='DEL'" : " AND type<>'DEL'";
        if (!deleted) {
            rows.values(request, "type", "type");
        }

        auto known = choice(request, "known", {"yes", "no"});
        if (known == "yes") {
            rows.sql += " AND path<>''";
        }
        if (known == "no") {
            rows.sql += " AND path=''";
        }

        auto dynamic = choice(request, "dynamic", {"yes", "no"});
        if (!dynamic.empty()) {
            rows.sql += dynamic == "yes" ? " AND dynamic=1" : " AND dynamic=0";
        }
    }

    void filter_target(const Request &request) {
        auto target = compact(request.get_param_value("et"));
        if (!target.empty()) {
            textSearch = true;
            sqlite3_create_function(
                db.handle.get(), "normalized", 1, SQLITE_UTF8 | SQLITE_DETERMINISTIC, nullptr,
                [](sqlite3_context *ctx, int, sqlite3_value **v) {
                    auto p = sqlite3_value_text(v[0]);
                    if (!p) {
                        sqlite3_result_null(ctx);
                        return;
                    }
                    try {
                        auto text = compact(reinterpret_cast<const char *>(p));
                        sqlite3_result_text(ctx, text.c_str(), -1, SQLITE_TRANSIENT);
                    } catch (...) {
                        sqlite3_result_error_nomem(ctx);
                    }
                },
                nullptr, nullptr);
            rows.match("instr(normalized(path),?)>0", target);
        }
    }

    void filter_search(const Request &request) {
        auto searchText = lower_ascii(request.get_param_value("q"));
        if (searchText.size() > 2048) {
            throw BadRequest("Query too long");
        }
        if (searchText.size() == 16 &&
            searchText.find_first_not_of("0123456789abcdef") == string::npos) {
            rows.match("hash=?", upper_ascii(searchText));
        } else if (!searchText.empty()) {
            textSearch = true;
            string pattern = "%";
            for (char c : searchText) {
                if (c == '%' || c == '_' || c == '!') {
                    pattern += '!';
                }
                pattern += c;
            }
            rows.match("(path LIKE ? ESCAPE '!' OR (hash||'.'||type) LIKE ? ESCAPE '!')",
                       pattern + "%");
            rows.args.push_back(pattern + "%");
        }
    }

public:
    int count() {
        if (unfiltered) {
            return index.total - index.catalog.at("stats").at("DEL").at(0).get<int>();
        }
        string sql = "SELECT count(*) FROM resources" + rows.sql;
        Statement statement(db, sql.c_str());
        rows.apply(statement);
        statement.next();
        return statement.integer(0);
    }

    unique_ptr<Statement> select(int limit = -1, int offset = 0) {
        string sql =
            "SELECT hash,type,path,sid,dynamic FROM resources" + rows.sql + " ORDER BY type,hash";
        if (limit >= 0) {
            sql += " LIMIT " + to_string(limit) + " OFFSET " + to_string(offset);
        }
        auto statement = make_unique<Statement>(db, sql.c_str());
        rows.apply(*statement);
        return statement;
    }
};

json resource(const Index &index, Statement &statement) {
    int sid = statement.integer(3);
    return {{"hash", statement.text(0)},
            {"type", statement.text(1)},
            {"path", statement.text(2)},
            {"packageSetId", sid},
            {"resourcePackages", index.members.at(sid)},
            {"markedDynamic", statement.integer(4) != 0}};
}

// Return immediate children only. Count descendants before paginating either list.
json tree_page(Query &query, const Request &request, int limit, int offset) {
    const auto folder = request.get_param_value("folder");
    const bool unknown = folder == "unknown";
    if (!folder.empty() && !unknown && (folder.back() != '/' || folder.find(']') != string::npos)) {
        throw BadRequest("Invalid folder");
    }

    if (unknown) {
        query.rows.sql += " AND path=''";
    }

    map<string, int, less<>> counts;
    int total = 0;
    int fileCount = 0;
    auto files = json::array();
    auto statement = query.select();
    while (statement->next()) {
        const auto rawPath = statement->text(2);
        string_view path(rawPath);
        // Nested paths like [[assembly:/...].fx] share the same folder hierarchy.
        while (!path.empty() && path.front() == '[') {
            path.remove_prefix(1);
        }
        if (!unknown && path.substr(0, folder.size()) != folder) {
            continue;
        }
        ++total;
        if (!unknown) {
            if (rawPath.empty()) {
                ++counts["unknown"];
                continue;
            }

            // Ignore slashes in parameters after the first closing bracket.
            const auto slash = path.find('/', folder.size());
            if (slash < path.find(']')) {
                auto child = path.substr(0, slash + 1);
                auto it = counts.find(child);
                if (it == counts.end()) {
                    counts.emplace(string(child), 1);
                } else {
                    ++it->second;
                }
                continue;
            }
        }

        if (fileCount++ >= offset && files.size() < static_cast<size_t>(limit)) {
            files.push_back(resource(query.index, *statement));
        }
    }

    auto folders = json::array();
    int position = 0;
    for (const auto &[prefix, count] : counts) {
        if (position++ < offset) {
            continue;
        }
        if (folders.size() >= static_cast<size_t>(limit)) {
            break;
        }

        string name = prefix == "unknown" ? "Unknown paths" : prefix.substr(folder.size());
        if (prefix != "unknown") {
            name.pop_back();
            if (name.empty()) {
                name = "/";
            }
        }
        folders.push_back({{"name", name}, {"folder", prefix}, {"count", count}});
    }

    return {{"total", total}, {"folderCount", counts.size()}, {"fileCount", fileCount},
            {"folders", folders}, {"results", files}, {"offset", offset}, {"limit", limit}};
}

void resource_export(Response &response, const Request &request, shared_ptr<Query> query) {
    const auto &index = query->index;
    const bool full = choice(request, "view", {"summary", "full"}) == "full";
    if (full && request.get_param_value("format") != "json") {
        throw BadRequest("Full resources require format=json");
    }
    stream_export(response, request, full ? "hitmandb-full" : "hitmandb", "hash,type,path,packageSetId",
                  query, query->select(), [&index, full](Statement &row, bool as_json) -> string {
        if (full) return resource(index, row).dump();
        if (as_json) {
            return json{{"hash", row.text(0)}, {"type", row.text(1)}, {"path", row.text(2)},
                        {"resourcePackageCount", index.members.at(row.integer(3)).size()}}.dump();
        }
        return row.text(0) + "," + row.text(1) + "," + csv_quote(row.text(2)) + "," + row.text(3);
    });
}

void handle_resource(const string &file, const Index &index, const Request &request,
                     Response &response) {
    Database conn(file);
    Statement statement(conn,
                        "SELECT hash,type,path,sid,dynamic FROM resources WHERE type=? AND hash=?");
    statement.bind(1, upper_ascii(request.matches[1].str()));
    statement.bind(2, upper_ascii(request.matches[2].str()));
    if (statement.next()) {
        reply(response, resource(index, statement));
    } else {
        reply(response, {{"error", "Resource not found"}}, 404);
    }
}

// Only use the packed scan for simple searches. All other filters, exact
// hashes and non-search endpoints use the original SQLite query.
bool simple_search(const Request &request, const Query &query) {
    if (!query.textSearch || query.index.blocks.empty() ||
        request.get_param_value("q").find('\0') != string::npos) {
        return false;
    }
    for (const auto &[key, value] : request.params) {
        if (key != "q" && key != "type" && key != "limit" && key != "offset") {
            return false;
        }
    }
    return true;
}

json search_page(Query &query, const Request &request, int limit, int offset) {
    const string needle = lower_ascii(request.get_param_value("q"));
    vector<string> types;
    for (const auto &[key, value] : request.params) {
        if (key == "type" && !value.empty()) {
            types.push_back(value);
        }
    }

    Statement lookup(query.db,
                     "SELECT hash,type,path,sid,dynamic FROM resources WHERE type=? AND hash=?");
    auto results = json::array();
    int total = 0;
    for (const auto &block : query.index.blocks) {
        if (!types.empty() && find(types.begin(), types.end(), block.type) == types.end()) {
            continue;
        }
        if (request.is_connection_closed()) {
            return nullptr;
        }

        for (size_t i = 0; i + 1 < block.offsets.size(); ++i) {
            const auto row = block.row(i);
            if (row.find(needle) == string_view::npos) {
                continue;
            }
            // Continue counting after the page fills, without reading SQLite.
            if (total++ < offset || results.size() >= static_cast<size_t>(limit)) {
                continue;
            }
            lookup.bind(1, block.type);
            lookup.bind(2, upper_ascii(string(row.substr(0, 16))));
            if (!lookup.next()) {
                throw runtime_error("Missing indexed resource");
            }
            results.push_back(resource(query.index, lookup));
            lookup.reset();
        }
    }
    return {{"total", total}, {"offset", offset}, {"limit", limit}, {"results", results}};
}

void handle_query(const string &file, const Index &index, const Request &request,
                  Response &response) {
    auto route = request.matches[1].str();
    if (route == "compare" && request.get_param_value("mode").empty()) {
        throw BadRequest("Specify comparison mode");
    }
    auto query = make_shared<Query>(index, file, request);
    if (route == "export") {
        resource_export(response, request, query);
        return;
    }

    int limit = number(request, "limit", 50, 250),
        offset = number(request, "offset", 0, 2147483647);
    sqlite3_progress_handler(
        query->db.handle.get(), 50000,
        [](void *context) -> int {
            return static_cast<const Request *>(context)->is_connection_closed() ? 1 : 0;
        },
        const_cast<Request *>(&request));

    if (route == "search" && simple_search(request, *query)) {
        reply(response, search_page(*query, request, limit, offset));
        return;
    }

    if (route == "tree") {
        reply(response, tree_page(*query, request, limit, offset));
        return;
    }

    int count = query->textSearch ? 0 : query->count();
    auto data = json::array();
    if (query->textSearch) {
        // Count and collect a page in one pass for unindexed substring searches.
        auto statement = query->select();
        while (statement->next()) {
            if (count >= offset && data.size() < static_cast<size_t>(limit)) {
                data.push_back(resource(index, *statement));
            }
            ++count;
        }
    } else if (offset < count && limit) {
        auto statement = query->select(limit, offset);
        while (statement->next()) {
            data.push_back(resource(index, *statement));
        }
    }

    reply(response, {{"total", count}, {"offset", offset}, {"limit", limit}, {"results", data}});
}

void register_routes(httplib::Server &server, const string &file, const Index &index,
                     const media::Refresh &images) {
    auto repository = [&](const Request &request, Response &response) {
        repository_api::handle(file, request, response, *images.get());
    };
    server.Get("/api/repository/export", [&](const Request &request, Response &response) {
        repository_api::export_entries(file, request, response, images.get());
    });
    server.Get(R"(/api/repository/(snapshots|entries|categories))", repository);
    server.Get(R"(/api/repository/entries/([a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})(?:/(references|history|compare))?)",
               repository);

    server.Get("/health", [&](const Request &, Response &response) {
        auto state = images.get();
        reply(response, {{"status", "ok"}, {"schema", 3}, {"entries", index.total},
                         {"mediaPaths", state->urls.size()}, {"mediaLastRefresh", state->refreshed},
                         {"mediaDirectories", state->directories}});
    });

    server.Get("/api/catalog", [&](const Request &, Response &response) {
        response.set_content(images.get()->catalog, "application/json");
    });
    server.Get(R"(/api/(versions|builds|chunks|packages|locations|stats|targets|linked|releases))",
               [&](const Request &request, Response &response) {
                   reply(response, index.catalog.at(request.matches[1].str()));
               });

    server.Get(R"(/api/resources/([A-Za-z0-9]{3,4})/([A-Fa-f0-9]{16}))",
               [&](const Request &request, Response &response) {
                   handle_resource(file, index, request, response);
               });

    server.Get(R"(/api/(search|compare|export|tree))", [&](const Request &request, Response &response) {
        handle_query(file, index, request, response);
    });
}

int main_server(const string &file, const string &host, int port) {
    Database db(file);
    Index index(db);
    index.catalog["repositoryStats"] = repository_api::statistics(db);
    media::Refresh images(db, index.catalog);

    httplib::Server server;
    server.new_task_queue = [] { return new httplib::ThreadPool(4, 4, 64); };
    server.set_payload_max_length(65536);
    server.set_exception_handler([](const Request &, Response &response, exception_ptr error) {
        try {
            rethrow_exception(error);
        } catch (const BadRequest &e) {
            reply(response, {{"error", e.what()}}, 400);
        } catch (const exception &e) {
            cerr << e.what() << endl;
            reply(response, {{"error", "Database request failed"}}, 500);
        }
    });

    register_routes(server, file, index, images);

    cout << "HashSearch http://" << host << ":" << port << "/health (" << index.total << " entries)"
         << endl;
    return server.listen(host, port) ? 0 : 1;
}
} // namespace

int main(int argc, char **argv) {
    try {
        int port = argc > 3 ? stoi(argv[3]) : 8000;
        if (port < 1 || port > 65535) {
            throw runtime_error("Invalid port");
        }
        return main_server(argc > 1 ? argv[1] : "site.db", argc > 2 ? argv[2] : "127.0.0.1", port);
    } catch (const exception &e) {
        cerr << e.what() << endl;
        return 1;
    }
}
