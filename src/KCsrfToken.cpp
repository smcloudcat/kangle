#include "KCsrfToken.h"
#include "KBootstrapCredentials.h"
#include "KSha256.h"
#include <errno.h>
#include <atomic>
#include <string>
#include <string.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <aclapi.h>
#include <io.h>
#include <fcntl.h>
#include <sys/stat.h>
#else
#include <pthread.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#endif

namespace {

const int kTokenTtlSeconds = 30 * 60;
const size_t kSecretSize = 32;
const size_t kNonceSize = 16;

std::atomic<bool> g_ready(false);
unsigned char g_secret[kSecretSize];
#ifdef _WIN32
struct InitMutex {
	CRITICAL_SECTION value;
	InitMutex() { InitializeCriticalSection(&value); }
	~InitMutex() { DeleteCriticalSection(&value); }
};
InitMutex g_init_mutex;
#else
pthread_mutex_t g_init_mutex = PTHREAD_MUTEX_INITIALIZER;
#endif
class InitLock {
public:
	InitLock() {
#ifdef _WIN32
		EnterCriticalSection(&g_init_mutex.value);
#else
		pthread_mutex_lock(&g_init_mutex);
#endif
	}
	~InitLock() {
#ifdef _WIN32
		LeaveCriticalSection(&g_init_mutex.value);
#else
		pthread_mutex_unlock(&g_init_mutex);
#endif
	}
private:
	InitLock(const InitLock&) = delete;
	InitLock& operator=(const InitLock&) = delete;
};

void to_hex(const unsigned char* data, size_t len, char* out)
{
	static const char digits[] = "0123456789abcdef";
	for (size_t i = 0; i < len; ++i) {
		out[i * 2] = digits[data[i] >> 4];
		out[i * 2 + 1] = digits[data[i] & 0x0f];
	}
	out[len * 2] = 0;
}

int hex_value(char c)
{
	if (c >= '0' && c <= '9') return c - '0';
	if (c >= 'a' && c <= 'f') return c - 'a' + 10;
	if (c >= 'A' && c <= 'F') return c - 'A' + 10;
	return -1;
}

bool from_hex(const char* text, size_t text_len, unsigned char* out, size_t out_len)
{
	if (text_len != out_len * 2) return false;
	for (size_t i = 0; i < out_len; ++i) {
		int high = hex_value(text[i * 2]);
		int low = hex_value(text[i * 2 + 1]);
		if (high < 0 || low < 0) return false;
		out[i] = (unsigned char)((high << 4) | low);
	}
	return true;
}

bool constant_time_equal(const unsigned char* a, const unsigned char* b, size_t len)
{
	unsigned char diff = 0;
	for (size_t i = 0; i < len; ++i) {
		diff |= (unsigned char)(a[i] ^ b[i]);
	}
	return diff == 0;
}

bool make_secret_path(const char* base_dir, std::string& path)
{
	if (base_dir == NULL || *base_dir == 0) return false;
	path = base_dir;
	char last = path[path.size() - 1];
	if (last != '/' && last != '\\') path += '/';
	path += ".csrf_secret";
	return true;
}

enum SecretResult { SECRET_OK, SECRET_MISSING, SECRET_READONLY, SECRET_ERROR };

#ifdef _WIN32
// Refuse keys readable by principals other than owner, SYSTEM and admins.
// The installation directory must itself remain administrator-controlled.
bool private_handle(HANDLE file)
{
	PSECURITY_DESCRIPTOR sd = NULL;
	PSID owner = NULL;
	PACL acl = NULL;
	if (GetSecurityInfo(file, SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION |
		DACL_SECURITY_INFORMATION, &owner, NULL, &acl, NULL, &sd) != ERROR_SUCCESS)
		return false;
	BYTE system[SECURITY_MAX_SID_SIZE], admins[SECURITY_MAX_SID_SIZE];
	DWORD system_size = sizeof(system), admins_size = sizeof(admins);
	PSID owner_rights = NULL;
	bool ok = owner && acl && ConvertStringSidToSidA("S-1-3-4", &owner_rights) &&
		CreateWellKnownSid(WinLocalSystemSid, NULL, system, &system_size) &&
		CreateWellKnownSid(WinBuiltinAdministratorsSid, NULL, admins, &admins_size);
	for (DWORD i = 0; ok && i < acl->AceCount; ++i) {
		void* entry = NULL;
		if (!GetAce(acl, i, &entry)) { ok = false; break; }
		ACE_HEADER* header = (ACE_HEADER*)entry;
		if (header->AceFlags & INHERIT_ONLY_ACE) continue;
		if (header->AceType == ACCESS_DENIED_ACE_TYPE) continue;
		if (header->AceType != ACCESS_ALLOWED_ACE_TYPE) { ok = false; break; }
		PSID sid = (PSID)&((ACCESS_ALLOWED_ACE*)entry)->SidStart;
		ok = EqualSid(sid, owner) || EqualSid(sid, system) || EqualSid(sid, admins) ||
			EqualSid(sid, owner_rights);
	}
	if (owner_rights) LocalFree(owner_rights);
	LocalFree(sd);
	return ok;
}
#endif

SecretResult read_secret_file(const std::string& path, unsigned char* secret)
{
	unsigned char candidate[kSecretSize + 1];
#ifdef _WIN32
	HANDLE file = CreateFileA(path.c_str(), GENERIC_READ | READ_CONTROL,
		FILE_SHARE_READ, NULL, OPEN_EXISTING,
		FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, NULL);
	if (file == INVALID_HANDLE_VALUE)
		return GetLastError() == ERROR_FILE_NOT_FOUND ? SECRET_MISSING : SECRET_ERROR;
	BY_HANDLE_FILE_INFORMATION info;
	DWORD got = 0;
	bool ok = GetFileInformationByHandle(file, &info) &&
		!(info.dwFileAttributes & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)) &&
		info.nNumberOfLinks == 1 && private_handle(file) &&
		ReadFile(file, candidate, sizeof(candidate), &got, NULL) && got == kSecretSize;
	ok = CloseHandle(file) && ok;
#else
	int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
	if (fd < 0) {
		if (errno != ENOENT) return SECRET_ERROR;
		struct stat entry;
		// A dangling symlink is an existing unsafe entry, not an absent key.
		return lstat(path.c_str(), &entry) < 0 && errno == ENOENT
			? SECRET_MISSING : SECRET_ERROR;
	}
	struct stat st;
	bool ok = fstat(fd, &st) == 0 && S_ISREG(st.st_mode) &&
		st.st_uid == geteuid() && (st.st_mode & 077) == 0;
	size_t done = 0;
	while (ok && done < sizeof(candidate)) {
		ssize_t n = read(fd, candidate + done, sizeof(candidate) - done);
		if (n < 0 && errno == EINTR) continue;
		if (n < 0) { ok = false; break; }
		if (n == 0) break;
		done += (size_t)n;
	}
	ok = close(fd) == 0 && ok && done == kSecretSize;
#endif
	if (!ok) return SECRET_ERROR;
	memcpy(secret, candidate, kSecretSize);
	return SECRET_OK;
}

// Write a private, fully flushed temporary file before a no-replace publish.
// No worker ever observes a partially-written final file. A failed publish
// does not authorize a credential fallback (except an explicitly read-only FS).
SecretResult create_secret_file(const std::string& path)
{
	unsigned char candidate[kSecretSize], suffix[16];
	if (!kbootstrap::random_bytes(candidate, sizeof(candidate)) ||
		!kbootstrap::random_bytes(suffix, sizeof(suffix))) return SECRET_ERROR;
	char suffix_hex[sizeof(suffix) * 2 + 1];
	to_hex(suffix, sizeof(suffix), suffix_hex);
	std::string temporary = path + ".tmp-" + suffix_hex;
	if (!kbootstrap::private_create(temporary,
		std::string((const char*)candidate, sizeof(candidate)))) {
#ifdef _WIN32
		return GetLastError() == ERROR_WRITE_PROTECT ? SECRET_READONLY : SECRET_ERROR;
#else
		return errno == EROFS ? SECRET_READONLY : SECRET_ERROR;
#endif
	}
#ifdef _WIN32
	bool ok = MoveFileExA(temporary.c_str(), path.c_str(), MOVEFILE_WRITE_THROUGH) != 0;
	DWORD error = GetLastError();
	DeleteFileA(temporary.c_str());
	return ok || error == ERROR_ALREADY_EXISTS || error == ERROR_FILE_EXISTS
		? SECRET_OK : SECRET_ERROR;
#else
	bool ok = link(temporary.c_str(), path.c_str()) == 0;
	int error = errno;
	unlink(temporary.c_str());
	if (!ok && error == EEXIST) return SECRET_OK;
	if (!ok) return SECRET_ERROR;
	// Publishing only proves the name exists. Filesystems that cannot express
	// owner-only modes (9p/drvfs, CIFS with a fixed fmask, FAT) report a
	// world-readable file here; a master key that anyone can read is worse
	// than no key at all, so remove it and let the caller fail closed.
	struct stat published;
	if (lstat(path.c_str(), &published) != 0 || !S_ISREG(published.st_mode) ||
		published.st_uid != geteuid() || (published.st_mode & 077) != 0) {
		unlink(path.c_str());
		return SECRET_ERROR;
	}
	return SECRET_OK;
#endif
}

// The persistent master key is immutable after publication. Credentials are
// length-framed (not delimiter-concatenated) and never cached in global state.
bool signing_key(const char* admin_user, const char* password, unsigned char* key)
{
	if (!g_ready.load() || admin_user == NULL || password == NULL || !*password)
		return false;
	std::string material = "kangle-csrf-credentials-v2:";
	const char* fields[] = { admin_user, password };
	for (size_t i = 0; i < 2; ++i) {
		char length[32];
		snprintf(length, sizeof(length), "%llu:", (unsigned long long)strlen(fields[i]));
		material += length;
		material += fields[i];
	}
	khmac_sha256(g_secret, sizeof(g_secret), material.data(), material.size(), key);
	return true;
}

} // namespace

bool csrf_token_init(const char* base_dir, const char* admin_user, const char* password)
{
	if (g_ready.load()) return true;
	InitLock lock;
	if (g_ready.load()) return true;
	std::string path;
	if (!make_secret_path(base_dir, path)) return false;
	unsigned char secret[kSecretSize];
	SecretResult result = read_secret_file(path, secret);
	if (result == SECRET_MISSING) {
		SecretResult created = create_secret_file(path);
		result = read_secret_file(path, secret);
		if (result == SECRET_MISSING && created == SECRET_READONLY) {
			// Only an explicitly read-only filesystem with no existing key may
			// use this deterministic compatibility mode. EACCES, malformed keys,
			// insecure permissions and I/O failures must never select a new key.
			if (admin_user == NULL || password == NULL || !*password) return false;
			// No persistent entropy is available here. Use a domain-only master
			// so credential updates derive identically in existing/new workers.
			// signing_key still requires and binds the current credentials.
			static const char material[] = "kangle-csrf-readonly-master-v2";
			ksha256(material, sizeof(material) - 1, secret);
			result = SECRET_OK;
		}
	}
	if (result != SECRET_OK) return false;
	// Immutable for this process after release publication. Per-operation keys
	// bind current credentials without ever mutating this shared master.
	memcpy(g_secret, secret, sizeof(secret));
	g_ready.store(true);
	return true;
}

bool csrf_token_issue_ttl(char* out, size_t capacity, int ttl_seconds,
	const char* admin_user, const char* password)
{
	unsigned char key[kSecretSize];
	if (out == NULL || !signing_key(admin_user, password, key)) return false;
	unsigned char nonce[kNonceSize];
	if (!kbootstrap::random_bytes(nonce, sizeof(nonce))) return false;
	char nonce_hex[kNonceSize * 2 + 1];
	to_hex(nonce, sizeof(nonce), nonce_hex);
	char message[80];
	int message_len = snprintf(message, sizeof(message), "%lld.%s",
		(long long)((long long)time(NULL) + ttl_seconds), nonce_hex);
	if (message_len <= 0 || (size_t)message_len >= sizeof(message)) return false;
	unsigned char mac[32];
	khmac_sha256(key, sizeof(key), message,
		(size_t)message_len, mac);
	char mac_hex[sizeof(mac) * 2 + 1];
	to_hex(mac, sizeof(mac), mac_hex);
	int total = snprintf(out, capacity, "%s.%s", message, mac_hex);
	return total > 0 && (size_t)total < capacity;
}

bool csrf_token_issue(char* out, size_t capacity, const char* admin_user, const char* password)
{
	return csrf_token_issue_ttl(out, capacity, kTokenTtlSeconds, admin_user, password);
}

bool csrf_token_validate(const char* token, size_t len, const char* admin_user, const char* password)
{
	unsigned char key[kSecretSize];
	if (token == NULL || len == 0 || len > 200 ||
		!signing_key(admin_user, password, key)) return false;
	const char* first = (const char*)memchr(token, '.', len);
	if (first == NULL) return false;
	const char* second = (const char*)memchr(first + 1, '.', len - (size_t)(first + 1 - token));
	if (second == NULL) return false;
	size_t expiry_len = (size_t)(first - token);
	if (expiry_len == 0 || expiry_len > 20) return false;
	long long expiry = 0;
	for (size_t i = 0; i < expiry_len; ++i) {
		char c = token[i];
		if (c < '0' || c > '9') return false;
		expiry = expiry * 10 + (c - '0');
		if (expiry > 4102444800LL) return false; // year 2100
	}
	size_t nonce_hex_len = (size_t)(second - first - 1);
	unsigned char nonce[kNonceSize];
	if (!from_hex(first + 1, nonce_hex_len, nonce, sizeof(nonce))) return false;
	unsigned char expected[32];
	char message[80];
	int message_len = snprintf(message, sizeof(message), "%.*s.%.*s",
		(int)expiry_len, token, (int)nonce_hex_len, first + 1);
	if (message_len <= 0 || (size_t)message_len >= sizeof(message)) return false;
	khmac_sha256(key, sizeof(key), message,
		(size_t)message_len, expected);
	unsigned char supplied[32];
	size_t mac_hex_len = len - (size_t)(second + 1 - token);
	if (!from_hex(second + 1, mac_hex_len, supplied, sizeof(supplied))) return false;
	if (!constant_time_equal(expected, supplied, sizeof(expected))) return false;
	long long now = (long long)time(NULL);
	// Reject expired tokens and absurd future expiries (clock jumps).
	return expiry >= now && expiry <= now + kTokenTtlSeconds * 2;
}
