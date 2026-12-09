#ifndef K_BOOTSTRAP_CREDENTIALS_H
#define K_BOOTSTRAP_CREDENTIALS_H
// Standalone first-install helper. No password is printed or sent to logging.
#include <string>
#include <cerrno>
#include <cstdio>
#ifdef _WIN32
#include <windows.h>
#include <wincrypt.h>
#include <sddl.h>
#ifdef _MSC_VER
#pragma comment(lib, "advapi32.lib")
#endif
#else
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#endif
namespace kbootstrap {
static const char marker[] = "__KANGLE_INITIALIZE_ADMIN_PASSWORD__";
inline bool random_bytes(unsigned char* out, size_t size) {
#ifdef _WIN32
    HCRYPTPROV provider = 0;
    if (!CryptAcquireContext(&provider, NULL, NULL, PROV_RSA_FULL,
                             CRYPT_VERIFYCONTEXT | CRYPT_SILENT)) return false;
    bool ok = CryptGenRandom(provider, (DWORD)size, out) != 0;
    CryptReleaseContext(provider, 0);
    return ok;
#else
    int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return false;
    size_t done = 0;
    while (done < size) {
        ssize_t n = read(fd, out + done, size - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { close(fd); return false; }
        done += (size_t)n;
    }
    return close(fd) == 0;
#endif
}
inline bool password(std::string& value, bool (*rng)(unsigned char*, size_t) = random_bytes) {
    unsigned char bytes[32];
    value.clear();
    if (!rng(bytes, sizeof(bytes))) return false;
    const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(bytes); ++i) {
        value += hex[bytes[i] >> 4]; value += hex[bytes[i] & 15];
    }
    return true;
}
// Exclusive create: never truncate/follow an existing entry. The containing
// installation directory must be administrator-owned, not attacker-writable.
inline bool private_create(const std::string& path, const std::string& content) {
#ifdef _WIN32
    PSECURITY_DESCRIPTOR sd = NULL;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorA(
        "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)", SDDL_REVISION_1, &sd, NULL)) return false;
    SECURITY_ATTRIBUTES sa = { sizeof(sa), sd, FALSE };
    HANDLE fd = CreateFileA(path.c_str(), GENERIC_WRITE, 0, &sa, CREATE_NEW,
                            FILE_ATTRIBUTE_NORMAL, NULL);
    LocalFree(sd);
    if (fd == INVALID_HANDLE_VALUE) return false;
    DWORD done = 0;
    bool ok = WriteFile(fd, content.data(), (DWORD)content.size(), &done, NULL) &&
              done == content.size() && FlushFileBuffers(fd);
    ok = CloseHandle(fd) && ok;
    if (!ok) DeleteFileA(path.c_str());
    return ok;
#else
    int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return false;
    bool ok = fchmod(fd, 0600) == 0;
    size_t done = 0;
    while (ok && done < content.size()) {
        ssize_t n = write(fd, content.data() + done, content.size() - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { ok = false; break; }
        done += (size_t)n;
    }
    if (ok) ok = fsync(fd) == 0;
    if (close(fd) != 0) ok = false;
    if (!ok) unlink(path.c_str());
    return ok;
#endif
}
inline bool read_file(const std::string& path, std::string& text) {
    FILE* fp = fopen(path.c_str(), "rb");
    if (!fp) return false;
    text.clear();
    char buf[4096]; size_t n;
    while ((n = fread(buf, 1, sizeof(buf), fp)) != 0) {
        text.append(buf, n);
        if (text.size() > 16 * 1024 * 1024) { fclose(fp); return false; }
    }
    bool ok = !ferror(fp);
    return fclose(fp) == 0 && ok;
}
// The first-install password is random but it stays in a readable config file
// until an administrator replaces it. Record it next to that config so the
// server can force a browser session to rotate it before any other write. The
// file is exclusive 0600/private-DACL and holds the same secret the config file
// already contains; it adds no new exposure and is best-effort (a failure only
// loses the reminder, never the credential).
inline std::string pending_path(const std::string& config) {
    return config + ".bootstrap-pending";
}
inline bool write_pending(const std::string& config, const std::string& secret) {
    std::string path = pending_path(config);
    std::remove(path.c_str());
    return private_create(path, secret);
}
inline bool read_pending(const std::string& config, std::string& secret) {
    return read_file(pending_path(config), secret);
}
inline bool is_pending(const std::string& config, const std::string& password) {
    if (password.empty()) return false;
    std::string stored;
    if (!read_file(pending_path(config), stored)) return false;
    return stored == password;
}
inline void clear_pending(const std::string& config) {
    std::remove(pending_path(config).c_str());
}
// Returns false without installing any known fallback password on all errors.
// Existing explicit credentials (including old weak choices) are never reset.
inline bool prepare(const std::string& config, const std::string& sample,
                    bool (*rng)(unsigned char*, size_t) = random_bytes) {
    std::string text;
#ifdef _WIN32
    DWORD attrs = GetFileAttributesA(config.c_str());
    bool exists = attrs != INVALID_FILE_ATTRIBUTES;
    if (!exists && GetLastError() != ERROR_FILE_NOT_FOUND) return false;
    if (exists && (attrs & FILE_ATTRIBUTE_DIRECTORY)) return false;
#else
    struct stat st;
    bool exists = lstat(config.c_str(), &st) == 0;
    if (!exists && errno != ENOENT) return false;
    // Preserve legacy explicit-config symlinks: never rewrite them below.
#endif
    if (!read_file(exists ? config : sample, text)) return false;
    size_t pos = text.find(marker);
    if (pos == std::string::npos) {
        // Do not bootstrap from an obsolete template carrying a known password.
        return exists;
    }
#ifdef _WIN32
    if (exists && (attrs & FILE_ATTRIBUTE_REPARSE_POINT)) return false;
#else
    if (exists && (!S_ISREG(st.st_mode) || st.st_nlink != 1)) return false;
#endif
    // The shipped marker is deliberately an exact, single attribute value.
    if (text.find(marker, pos + sizeof(marker) - 1) != std::string::npos) return false;
    const std::string attr = std::string("password='") + marker + "'";
    size_t attr_pos = text.find(attr);
    if (attr_pos == std::string::npos || attr_pos + 10 != pos) return false;
    std::string secret;
    if (!password(secret, rng)) return false;
    text.replace(pos, sizeof(marker) - 1, secret);
    if (!exists) {
        std::string nonce;
        if (!password(nonce, rng)) return false;
        std::string tmp = config + ".bootstrap-" + nonce;
        if (!private_create(tmp, text)) return false;
#ifdef _WIN32
        bool published = MoveFileExA(tmp.c_str(), config.c_str(), MOVEFILE_WRITE_THROUGH) != 0;
        if (!published) DeleteFileA(tmp.c_str());
#else
        // link publishes the complete file atomically without replacing an
        // explicit config or a competing initializer's completed credentials.
        bool published = link(tmp.c_str(), config.c_str()) == 0;
        unlink(tmp.c_str());
#endif
        if (published) write_pending(config, secret);
        return published;
    }
    // Serialize cooperating initializers; never let a later initializer replace
    // credentials another process has just delivered. A stale lock fails closed.
    const std::string lock = config + ".bootstrap.lock";
    if (!private_create(lock, "")) return false;
    std::string current;
    bool unchanged = read_file(config, current) &&
        current.find(marker) == pos && current.size() == text.size() - secret.size() + sizeof(marker) - 1;
#ifdef _WIN32
    DWORD latest = GetFileAttributesA(config.c_str());
    unchanged = unchanged && latest != INVALID_FILE_ATTRIBUTES &&
        !(latest & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY));
#else
    struct stat latest;
    unchanged = unchanged && lstat(config.c_str(), &latest) == 0 &&
        latest.st_dev == st.st_dev && latest.st_ino == st.st_ino && S_ISREG(latest.st_mode);
#endif
    std::string original = text;
    original.replace(pos, secret.size(), marker);
    unchanged = unchanged && current == original;
    std::string nonce;
    if (!unchanged || !password(nonce, rng)) { std::remove(lock.c_str()); return false; }
    std::string tmp = config + ".bootstrap-" + nonce;
    if (!private_create(tmp, text)) { std::remove(lock.c_str()); return false; }
#ifdef _WIN32
    bool ok = MoveFileExA(tmp.c_str(), config.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH) != 0;
    if (!ok) DeleteFileA(tmp.c_str());
#else
    bool ok = rename(tmp.c_str(), config.c_str()) == 0;
    if (!ok) unlink(tmp.c_str());
#endif
    std::remove(lock.c_str());
    if (ok) write_pending(config, secret);
    return ok;
}
}
#endif
