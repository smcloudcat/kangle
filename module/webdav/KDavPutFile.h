#ifndef K_DAV_PUT_FILE_H
#define K_DAV_PUT_FILE_H

#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <string>
#include <vector>
#include <random>
#include <sys/stat.h>
#ifdef _WIN32
#include <windows.h>
#include <io.h>
#include <fcntl.h>
#else
#include <unistd.h>
#include <fcntl.h>
#endif

// A PUT never opens the destination for writing. The private staging file is
// owned by this transaction until a complete, checked close and atomic rename.
class KDavPutFile {
public:
	KDavPutFile() :
#ifndef _WIN32
		mode(0600), device(0), inode(0), directory(-1),
#endif
		fp(NULL), existed(false)
	{}
	~KDavPutFile() {
		if (fp) fclose(fp);
		cleanup();
#ifndef _WIN32
		if (directory >= 0) ::close(directory);
#endif
	}
	bool open(const char* destination) {
		if (fp || !temporary.empty() || !destination) return false;
		target = destination;
#ifdef _WIN32
		std::wstring dst = wide(target);
		if (dst.empty()) return false;
		DWORD attributes = GetFileAttributesW(dst.c_str());
		if (attributes != INVALID_FILE_ATTRIBUTES) {
			if (attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_READONLY)) return false;
			existed = true;
		} else if (GetLastError() != ERROR_FILE_NOT_FOUND) {
			return false;
		}
		// Random names reduce collisions; CREATE_NEW is the security boundary.
		std::random_device random;
		HANDLE handle = INVALID_HANDLE_VALUE;
		for (int attempt = 0; attempt < 64; ++attempt) {
			char suffix[80];
			snprintf(suffix, sizeof(suffix), ".kangle-put-%08x%08x", (unsigned)random(), (unsigned)random());
			temporary = target + suffix;
			std::wstring tmp = wide(temporary);
			if (tmp.empty()) { temporary.clear(); return false; }
			handle = CreateFileW(tmp.c_str(), GENERIC_READ | GENERIC_WRITE, 0, NULL, CREATE_NEW,
				FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
			if (handle != INVALID_HANDLE_VALUE) break;
			temporary.clear();
			if (GetLastError() != ERROR_FILE_EXISTS && GetLastError() != ERROR_ALREADY_EXISTS) return false;
		}
		if (handle == INVALID_HANDLE_VALUE) return false;
		BY_HANDLE_FILE_INFORMATION info;
		if (GetFileType(handle) != FILE_TYPE_DISK || !GetFileInformationByHandle(handle, &info) ||
			(info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT))) {
			CloseHandle(handle); cleanup(); return false;
		}
		int fd = _open_osfhandle((intptr_t)handle, _O_BINARY | _O_RDWR);
		if (fd < 0) { CloseHandle(handle); cleanup(); return false; }
		fp = _fdopen(fd, "wb");
		if (!fp) { _close(fd); cleanup(); return false; }
#else
		if (directory >= 0) return false;
		size_t slash = target.find_last_of('/');
		std::string parent = slash == std::string::npos ? "." : target.substr(0, slash + 1);
		target = slash == std::string::npos ? target : target.substr(slash + 1);
		if (target.empty()) return false;
		// Anchor all further operations to this parent, even if an ancestor is
		// renamed while the request body is being received.
		directory = ::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
		if (directory < 0) return false;
		struct stat st;
		if (fstatat(directory, target.c_str(), &st, AT_SYMLINK_NOFOLLOW) == 0) {
			if (!S_ISREG(st.st_mode)) return false;
			existed = true;
			// Never inherit setuid/setgid/sticky bits from an uploaded-over file.
			mode = st.st_mode & 0777;
		} else if (errno != ENOENT) {
			return false;
		}
		std::random_device random;
		int fd = -1;
		for (int attempt = 0; attempt < 64; ++attempt) {
			char suffix[80];
			snprintf(suffix, sizeof(suffix), ".kangle-put-%08x%08x", (unsigned)random(), (unsigned)random());
			temporary = target + suffix;
			fd = openat(directory, temporary.c_str(), O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC | O_RDWR, 0600);
			if (fd >= 0) break;
			temporary.clear();
			if (errno != EEXIST) return false;
		}
		if (fd < 0) return false;
		if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 1) {
			::close(fd); cleanup(); return false;
		}
		device = st.st_dev;
		inode = st.st_ino;
		fp = fdopen(fd, "wb");
		if (!fp) { ::close(fd); cleanup(); return false; }
#endif
		return true;
	}
	int write(const char* data, int length) {
		if (!fp || length < 0 || (!data && length)) return -1;
		return (int)fwrite(data, 1, length, fp);
	}
	bool commit() {
		if (!fp) return false;
		bool ok = !ferror(fp) && fflush(fp) == 0;
#ifndef _WIN32
		// Change mode on the owned descriptor, never on a possibly substituted
		// pathname. Apply it only once the body is complete.
		if (ok) ok = fchmod(fileno(fp), mode) == 0;
#endif
		if (fclose(fp) != 0) ok = false;
		fp = NULL;
		if (!ok) return false;
#ifdef _WIN32
		std::wstring tmp = wide(temporary), dst = wide(target);
		// Same-directory rename only; do not fall back to copy/delete.
		ok = MoveFileExW(tmp.c_str(), dst.c_str(), MOVEFILE_REPLACE_EXISTING) != FALSE;
#else
		struct stat st;
		ok = fstatat(directory, temporary.c_str(), &st, AT_SYMLINK_NOFOLLOW) == 0 && S_ISREG(st.st_mode) &&
			st.st_dev == device && st.st_ino == inode && st.st_nlink == 1;
		if (ok) ok = renameat(directory, temporary.c_str(), directory, target.c_str()) == 0;
#endif
		if (ok) temporary.clear();
		return ok;
	}
	bool existedBefore() const { return existed; }
private:
	KDavPutFile(const KDavPutFile&);
	KDavPutFile& operator=(const KDavPutFile&);
	void cleanup() {
		if (temporary.empty()) return;
#ifdef _WIN32
		std::wstring tmp = wide(temporary);
		if (!tmp.empty()) DeleteFileW(tmp.c_str());
#else
		unlinkat(directory, temporary.c_str(), 0);
#endif
		temporary.clear();
	}
#ifdef _WIN32
	static std::wstring wide(const std::string& text) {
		int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.c_str(), -1, NULL, 0);
		if (!size) return std::wstring();
		std::vector<wchar_t> result(size);
		if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.c_str(), -1, &result[0], size)) return std::wstring();
		return std::wstring(&result[0]);
	}
#else
	mode_t mode;
	dev_t device;
	ino_t inode;
	int directory;
#endif
	FILE* fp;
	bool existed;
	std::string target, temporary;
};
#endif
