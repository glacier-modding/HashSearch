// HITMAPS metadata only. Readers retain one immutable index for an entire request.
namespace media {
using Listings = map<string, vector<string>>;

string image_url(const string &path) {
    static constexpr char hex[] = "0123456789ABCDEF";
    string url = "https://media.hitmaps.com/";
    for (unsigned char c : path) {
        if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
            c == '/' || c == '-' || c == '.' || c == '_' || c == '~') {
            url += c;
        } else {
            url += '%';
            url += hex[c >> 4];
            url += hex[c & 15];
        }
    }
    return url;
}

struct Snapshot {
    unordered_map<string, string> urls;
    unordered_set<int> available;
    string catalog;
    time_t refreshed = 0;
    int directories = 0;

    json resolve(const string &stored) const {
        auto result = json::parse(stored);
        for (auto it = result.begin(); it != result.end(); ++it) {
            auto url = urls.find(it.key());
            if (url == urls.end()) {
                it.value() = nullptr;
            } else {
                it.value() = url->second;
            }
        }
        return result;
    }
};

// Commands use fixed directory names only. No request or database values reach the shell.
vector<string> listing(const string &folder) {
    const string command = "curl -q -fsS --connect-timeout 4 --max-time 12 "
                           "--max-filesize 16777216 "
                           "\"https://mediaapi.hitmaps.com/api/files?path=" + folder + "\"";
#ifdef _WIN32
    auto close_pipe = _pclose;
    FILE *pipe = _popen(command.c_str(), "rb");
#else
    auto close_pipe = pclose;
    FILE *pipe = popen(command.c_str(), "r");
#endif
    if (!pipe) {
        throw runtime_error("Cannot start curl");
    }
    unique_ptr<FILE, decltype(close_pipe)> stream(pipe, close_pipe);
    string body;
    char buffer[16384];
    while (size_t size = fread(buffer, 1, sizeof(buffer), pipe)) {
        if (body.size() + size > 16777216) {
            throw runtime_error("Listing too large");
        }
        body.append(buffer, size);
    }
    if (ferror(pipe) || close_pipe(stream.release()) != 0) {
        throw runtime_error("Download failed");
    }
    const auto data = json::parse(body);
    if (!data.is_array()) {
        throw runtime_error("Expected a file listing");
    }
    const string prefix = "img/" + folder + "/";
    vector<string> files;
    for (const auto &item : data) {
        auto path = item.at("fullPath").get<string>();
        if (path.compare(0, prefix.size(), prefix) == 0 &&
            path.find('/', prefix.size()) == string::npos && path.size() > prefix.size()) {
            files.push_back(move(path));
        }
    }
    return files;
}

class Refresh {
    const json &catalog;
    unordered_map<string, vector<int>> revisions;
    unordered_map<string, string> seed;
    shared_ptr<const Snapshot> current;
    mutex lock;
    condition_variable wake;
    atomic<bool> stopping{false};
    thread worker;

    void publish(const Listings &folders, int successful) {
        auto next = make_shared<Snapshot>();
        next->urls = seed;
        // Use a bundled URL until its specific folder has refreshed successfully.
        for (auto it = next->urls.begin(); it != next->urls.end();) {
            const string &url = it->second;
            const string prefix = "https://media.hitmaps.com/img/";
            auto end = url.rfind('/');
            if (url.find(prefix) == 0 && end > prefix.size() &&
                folders.count(url.substr(prefix.size(), end - prefix.size()))) {
                it = next->urls.erase(it);
            } else {
                ++it;
            }
        }
        for (const auto &[folder, paths] : folders) {
            const bool h3 = folder.find("hitman3/") == 0;
            for (const string &path : paths) {
                const string key = "images/" + lower_ascii(path.substr(path.find('/', 4) + 1));
                if (revisions.count(key) && (h3 || !next->urls.count(key))) {
                    next->urls[key] = image_url(path);
                }
            }
        }
        for (const auto &[path, url] : next->urls) {
            const auto &ids = revisions.at(path);
            next->available.insert(ids.begin(), ids.end());
        }
        auto metadata = catalog;
        metadata["repositoryMediaIndexed"] = !next->urls.empty();
        next->catalog = metadata.dump();
        next->refreshed = successful ? time(nullptr) : 0;
        next->directories = successful;
        atomic_store(&current, shared_ptr<const Snapshot>(move(next)));
    }

    void run(int seconds) {
        Listings folders;
        while (!stopping) {
            int successful = 0;
            for (const string game : {"hitman3", "hitman2"}) {
                for (const string name : {"actors", "unlockables", "unlockables_override",
                        "entrances", "stashpoints", "evergreen/mastery",
                        "unlockables_override_transparent", "contracts/escalation",
                        "challenges"}) {
                    if (game == "hitman2" && name == "evergreen/mastery") {
                        continue;
                    }
                    if (stopping) {
                        return;
                    }
                    const string folder = game + "/" + name;
                    try {
                        auto files = listing(folder);
                        if (!files.empty()) {
                            folders[folder] = move(files);
                            ++successful;
                        }
                    } catch (const exception &e) {
                        cerr << "HITMAPS " << folder << ": " << e.what() << endl;
                    }
                }
            }
            if (successful) {
                publish(folders, successful);
            }
            cerr << "HITMAPS: " << successful << " directories refreshed, "
                 << get()->urls.size() << " indexed paths" << endl;
            unique_lock<mutex> guard(lock);
            int delay = successful && !get()->urls.empty() ? seconds : min(seconds, 300);
            wake.wait_for(guard, chrono::seconds(delay),
                          [this] { return stopping.load(); });
        }
    }

public:
    Refresh(Database &db, const json &metadata) : catalog(metadata) {
        Statement rows(db, "SELECT id,images FROM revisions WHERE images<>'{}'");
        while (rows.next()) {
            auto images = json::parse(rows.text(1));
            for (auto it = images.begin(); it != images.end(); ++it) {
                revisions[it.key()].push_back(rows.integer(0));
                if (it.value().is_string()) {
                    seed[it.key()] = it.value().get<string>();
                }
            }
        }
        publish({}, 0);
        int seconds = 21600;
        if (auto value = getenv("HASHSEARCH_MEDIA_REFRESH_SECONDS")) {
            auto end = value + string_view(value).size();
            auto parsed = from_chars(value, end, seconds);
            if (parsed.ec != errc{} || parsed.ptr != end || seconds < 0) {
                throw runtime_error("Invalid HASHSEARCH_MEDIA_REFRESH_SECONDS");
            }
        }
        if (seconds && !revisions.empty()) {
            worker = thread([this, seconds] { run(max(seconds, 60)); });
        }
    }

    shared_ptr<const Snapshot> get() const { return atomic_load(&current); }

    ~Refresh() {
        {
            lock_guard<mutex> guard(lock);
            stopping = true;
        }
        wake.notify_one();
        if (worker.joinable()) {
            worker.join();
        }
    }
};
} // namespace media
