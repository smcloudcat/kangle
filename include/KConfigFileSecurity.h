#ifndef K_CONFIG_FILE_SECURITY_H
#define K_CONFIG_FILE_SECURITY_H

#include "KBootstrapCredentials.h"
#include <cstring>
#include <string_view>
#include <vector>
#ifdef _WIN32
#include <aclapi.h>
#elif defined(__linux__)
#include <sys/xattr.h>
#elif defined(__APPLE__)
#include <copyfile.h>
#include <sys/acl.h>
#endif

namespace kconfig_security {
#ifdef _WIN32
struct Descriptor {
    PSECURITY_DESCRIPTOR value = nullptr;
    ~Descriptor() { if (value) LocalFree(value); }
};
struct File {
    HANDLE value = INVALID_HANDLE_VALUE;
    ~File() { if (value != INVALID_HANDLE_VALUE) CloseHandle(value); }
    bool close() {
        HANDLE handle = value;
        value = INVALID_HANDLE_VALUE;
        return CloseHandle(handle) != 0;
    }
};
inline bool same_acl(PACL a, PACL b) {
    if (!a || !b) return a == b;
    if (a->AceCount != b->AceCount || a->AclRevision != b->AclRevision) return false;
    for (DWORD i = 0; i < a->AceCount; ++i) {
        void *left = nullptr, *right = nullptr;
        if (!GetAce(a, i, &left) || !GetAce(b, i, &right)) return false;
        auto size = ((ACE_HEADER*)left)->AceSize;
        if (size != ((ACE_HEADER*)right)->AceSize || memcmp(left, right, size)) return false;
    }
    return true;
}
inline bool copy_security(HANDLE source, HANDLE target) {
    Descriptor original, current;
    PSID owner = nullptr, group = nullptr, target_owner = nullptr, target_group = nullptr;
    PACL acl = nullptr, target_acl = nullptr;
    const DWORD fields = OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION;
    if (GetSecurityInfo(source, SE_FILE_OBJECT, fields, &owner, &group, &acl, nullptr,
                        &original.value) != ERROR_SUCCESS || !owner || !group ||
        GetSecurityInfo(target, SE_FILE_OBJECT, fields, &target_owner, &target_group, &target_acl,
                        nullptr, &current.value) != ERROR_SUCCESS) return false;
    SECURITY_DESCRIPTOR_CONTROL control;
    DWORD revision;
    if (!GetSecurityDescriptorControl(original.value, &control, &revision)) return false;
    DWORD flags = DACL_SECURITY_INFORMATION | ((control & SE_DACL_PROTECTED)
        ? PROTECTED_DACL_SECURITY_INFORMATION : UNPROTECTED_DACL_SECURITY_INFORMATION);
    if (!EqualSid(owner, target_owner)) flags |= OWNER_SECURITY_INFORMATION;
    if (!EqualSid(group, target_group)) flags |= GROUP_SECURITY_INFORMATION;
    if (SetSecurityInfo(target, SE_FILE_OBJECT, flags, owner, group, acl, nullptr) != ERROR_SUCCESS)
        return false;
    Descriptor verified;
    if (GetSecurityInfo(target, SE_FILE_OBJECT, fields, &target_owner, &target_group, &target_acl,
                        nullptr, &verified.value) != ERROR_SUCCESS) return false;
    SECURITY_DESCRIPTOR_CONTROL final_control;
    return GetSecurityDescriptorControl(verified.value, &final_control, &revision) &&
        ((control ^ final_control) & SE_DACL_PROTECTED) == 0 &&
        EqualSid(owner, target_owner) && EqualSid(group, target_group) && same_acl(acl, target_acl);
}
#else
struct File {
    int value = -1;
    ~File() { if (value >= 0) close(value); }
    bool finish() {
        int fd = value;
        value = -1;
        return close(fd) == 0;
    }
};
#ifdef __linux__
inline bool read_acl(int source, std::vector<char>& acl) {
    acl.clear();
    if (source < 0) return true;
    const char* name = "system.posix_acl_access";
    ssize_t size = fgetxattr(source, name, nullptr, 0);
    if (size < 0) return errno == ENODATA || errno == EOPNOTSUPP;
    acl.resize((size_t)size);
    return fgetxattr(source, name, acl.data(), acl.size()) == size;
}
#endif
inline bool copy_acl(int source, int target) {
#ifdef __linux__
    const char* name = "system.posix_acl_access";
    std::vector<char> acl;
    if (!read_acl(source, acl)) return false;
    if (!acl.empty()) return fsetxattr(target, name, acl.data(), acl.size(), 0) == 0;
    // An inherited default ACL must not grant access absent from the original.
    return fremovexattr(target, name) == 0 || errno == ENODATA || errno == EOPNOTSUPP;
#elif defined(__APPLE__)
    if (source >= 0) return fcopyfile(source, target, nullptr, COPYFILE_ACL) == 0;
    acl_t empty = acl_init(0);
    if (!empty) return false;
    bool ok = acl_set_fd_np(target, empty, ACL_TYPE_EXTENDED) == 0;
    acl_free(empty);
    return ok;
#else
    // Do not silently discard ACLs on an unimplemented filesystem platform.
    errno = ENOTSUP;
    return false;
#endif
}
#endif

// The caller owns the configuration lock and publication. Never reopen a
// temporary pathname for writing: the exclusive handle owns all mutations.
inline bool stage(const char* source_path, const char* temporary, std::string_view bytes) {
    File source, output;
#ifdef _WIN32
    source.value = CreateFileA(source_path, FILE_READ_ATTRIBUTES | READ_CONTROL,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    if (source.value == INVALID_HANDLE_VALUE && GetLastError() != ERROR_FILE_NOT_FOUND) return false;
    if (source.value != INVALID_HANDLE_VALUE) {
        BY_HANDLE_FILE_INFORMATION info;
        if (!GetFileInformationByHandle(source.value, &info) ||
            (info.dwFileAttributes & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY))) return false;
    }
    Descriptor private_sd;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorA(
        "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)", SDDL_REVISION_1, &private_sd.value, nullptr)) return false;
    SECURITY_ATTRIBUTES attributes = { sizeof(attributes), private_sd.value, FALSE };
    output.value = CreateFileA(temporary, GENERIC_WRITE | READ_CONTROL | WRITE_DAC | WRITE_OWNER,
        0, &attributes, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (output.value == INVALID_HANDLE_VALUE) return false;
    DWORD written = 0;
    bool ok = bytes.size() <= MAXDWORD && WriteFile(output.value, bytes.data(), (DWORD)bytes.size(),
        &written, nullptr) && written == bytes.size();
    if (ok && source.value != INVALID_HANDLE_VALUE) ok = copy_security(source.value, output.value);
    if (ok) ok = FlushFileBuffers(output.value) != 0;
    ok = output.close() && ok;
    if (!ok) DeleteFileA(temporary);
#else
    source.value = open(source_path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    struct stat original;
    if (source.value < 0) {
        if (errno != ENOENT) return false;
        // A dangling link is not a new configuration file.
        if (lstat(source_path, &original) == 0 || errno != ENOENT) return false;
    } else if (fstat(source.value, &original) != 0 || !S_ISREG(original.st_mode)) return false;
    output.value = open(temporary, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (output.value < 0) return false;
    bool ok = fchmod(output.value, 0600) == 0;
    size_t done = 0;
    while (ok && done < bytes.size()) {
        ssize_t n = write(output.value, bytes.data() + done, bytes.size() - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { ok = false; break; }
        done += (size_t)n;
    }
    if (ok && source.value >= 0) {
        struct stat created;
        ok = fstat(output.value, &created) == 0;
        if (ok && (created.st_uid != original.st_uid || created.st_gid != original.st_gid))
            ok = fchown(output.value, original.st_uid, original.st_gid) == 0;
    }
    if (ok) ok = copy_acl(source.value, output.value);
    if (ok) ok = fchmod(output.value, source.value >= 0 ? original.st_mode & 07777 : 0600) == 0;
    if (ok) {
        struct stat verified;
        ok = fstat(output.value, &verified) == 0 && S_ISREG(verified.st_mode) &&
            (verified.st_mode & 07777) == (source.value >= 0 ? original.st_mode & 07777 : 0600);
        if (ok && source.value >= 0)
            ok = verified.st_uid == original.st_uid && verified.st_gid == original.st_gid;
    }
#ifdef __linux__
    if (ok) {
        std::vector<char> original_acl, staged_acl;
        ok = read_acl(source.value, original_acl) && read_acl(output.value, staged_acl) &&
            original_acl == staged_acl;
    }
#endif
    if (ok && source.value >= 0) {
        struct stat current;
        ok = fstat(source.value, &current) == 0 && current.st_mode == original.st_mode &&
            current.st_uid == original.st_uid && current.st_gid == original.st_gid &&
            current.st_ctime == original.st_ctime;
#ifdef __linux__
        ok = ok && current.st_ctim.tv_nsec == original.st_ctim.tv_nsec;
#endif
    }
    if (ok) ok = fsync(output.value) == 0;
    ok = output.finish() && ok;
    if (!ok) unlink(temporary);
#endif
    return ok;
}
}
#endif
