#ifndef K_SETTINGS_JOURNAL_H
#define K_SETTINGS_JOURNAL_H

#include "KBootstrapCredentials.h"
#include "KConfigTree.h"
#include <string_view>
#include <vector>
#include <zlib.h>

namespace kconfig {
// A single writer holds the configuration lock. A published journal means
// roll back, even if the process stopped just before removing the journal.
class KSettingsJournal {
    static constexpr size_t max_files = 8;
    static constexpr size_t max_name = 1024;
    static constexpr size_t max_size = 12 + max_files * (16 + max_name + max_file_size);
    std::string path;

    // CRCs detect accidental damage and intervening edits, not authenticity.
    static uint32_t checksum(std::string_view bytes) {
        return (uint32_t)crc32(0, (const Bytef*)bytes.data(), (uInt)bytes.size());
    }
    static void append(std::string& out, uint32_t value) {
        for (int i = 0; i < 4; ++i) out.push_back((char)(value >> (8 * i)));
    }
    static uint32_t take(std::string_view& in) {
        uint32_t value = 0;
        for (int i = 0; i < 4; ++i) value |= (uint32_t)(unsigned char)in[i] << (8 * i);
        in.remove_prefix(4);
        return value;
    }
public:
    struct Entry {
        std::string name, original;
        uint32_t new_size = 0, new_crc = 0;
        bool capture(KConfigFile* file, std::string_view updated) {
            name.assign(file->get_name()->data, file->get_name()->len);
            new_size = (uint32_t)updated.size();
            new_crc = checksum(updated);
            return name.size() <= max_name && kbootstrap::read_file(file->get_filename()->data, original, max_file_size);
        }
        bool matches_update(const std::string& current) const {
            return current.size() == new_size && checksum(current) == new_crc;
        }
    };
    std::vector<Entry> entries;
    explicit KSettingsJournal(const char* config) : path(std::string(config) + ".settings-txn") {}

    bool publish() const {
        if (entries.size() < 2 || entries.size() > max_files) return false;
        std::string bytes = "KST1";
        append(bytes, (uint32_t)entries.size());
        for (const auto& entry : entries) {
            append(bytes, (uint32_t)entry.name.size());
            append(bytes, (uint32_t)entry.original.size());
            append(bytes, entry.new_size);
            append(bytes, entry.new_crc);
            bytes += entry.name;
            bytes += entry.original;
        }
        append(bytes, checksum(bytes));
        const auto tmp = path + ".tmp";
        if (!kbootstrap::private_create(tmp, bytes)) return false;
#ifdef _WIN32
        if (MoveFileExA(tmp.c_str(), path.c_str(), MOVEFILE_WRITE_THROUGH)) return true;
        DeleteFileA(tmp.c_str());
        return false;
#else
        bool ok = link(tmp.c_str(), path.c_str()) == 0;
        unlink(tmp.c_str());
        return ok;
#endif
    }
    bool finish() const { return unlink(path.c_str()) == 0; }

    bool load() {
        // A crash before publication leaves no changes to the originals.
        if (unlink((path + ".tmp").c_str()) != 0 && errno != ENOENT) return false;
#ifdef _WIN32
        DWORD attr = GetFileAttributesA(path.c_str());
        if (attr == INVALID_FILE_ATTRIBUTES) return GetLastError() == ERROR_FILE_NOT_FOUND;
        if (attr & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)) return false;
#else
        struct stat st;
        if (lstat(path.c_str(), &st) != 0) return errno == ENOENT;
        if (!S_ISREG(st.st_mode) || (st.st_mode & 077)) return false;
#endif
        std::string bytes;
        if (!kbootstrap::read_file(path, bytes, max_size) || bytes.size() < 12) return false;
        std::string_view in(bytes);
        auto tail = in.substr(in.size() - 4);
        in.remove_suffix(4);
        if (in.substr(0, 4) != "KST1" || checksum(in) != take(tail)) return false;
        in.remove_prefix(4);
        uint32_t count = take(in);
        if (count < 2 || count > max_files) return false;
        for (uint32_t i = 0; i < count; ++i) {
            if (in.size() < 16) return false;
            uint32_t name_len = take(in), size = take(in);
            Entry entry;
            entry.new_size = take(in);
            entry.new_crc = take(in);
            if (!name_len || name_len > max_name || size > max_file_size ||
                entry.new_size > max_file_size || in.size() < name_len + size) return false;
            entry.name.assign(in.data(), name_len);
            in.remove_prefix(name_len);
            for (const auto& prior : entries) if (prior.name == entry.name) return false;
            entry.original.assign(in.data(), size);
            in.remove_prefix(size);
            entries.push_back(std::move(entry));
        }
        return in.empty();
    }
};
}
#endif
