#include "KCsrfToken.h"
#include "KBootstrapCredentials.h"
#include "kmd5.h"
#include <atomic>
#include <string>
#include <string.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <io.h>
#include <fcntl.h>
#include <sys/stat.h>
#else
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
std::string g_secret_path;

void hmac_md5(const unsigned char* key, size_t key_len,
	const unsigned char* data, size_t data_len, unsigned char out[16])
{
	unsigned char block[64];
	unsigned char inner[16];
	unsigned char ipad[64];
	unsigned char opad[64];
	memset(block, 0, sizeof(block));
	if (key_len > sizeof(block)) {
		KMD5BIN((const char*)key, (int)key_len, (char*)block);
	} else {
		memcpy(block, key, key_len);
	}
	for (size_t i = 0; i < sizeof(block); ++i) {
		ipad[i] = block[i] ^ 0x36;
		opad[i] = block[i] ^ 0x5c;
	}
	KMD5_CTX ctx;
	KMD5Init(&ctx);
	KMD5Update(&ctx, ipad, sizeof(ipad));
	KMD5Update(&ctx, data, (unsigned int)data_len);
	KMD5Final(inner, &ctx);
	KMD5Init(&ctx);
	KMD5Update(&ctx, opad, sizeof(opad));
	KMD5Update(&ctx, inner, sizeof(inner));
	KMD5Final(out, &ctx);
}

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

bool make_secret_path(const char* base_dir)
{
	if (base_dir == NULL || *base_dir == 0) return false;
	std::string path(base_dir);
	if (path.empty()) return false;
	char last = path[path.size() - 1];
	if (last != '/' && last != '\\') {
		path += '/';
	}
	path += ".csrf_secret";
	g_secret_path = path;
	return true;
}

bool read_secret_file()
{
#ifdef _WIN32
	int fd = _open(g_secret_path.c_str(), _O_RDONLY | _O_BINARY);
	if (fd < 0) return false;
	int got = _read(fd, g_secret, (unsigned int)kSecretSize);
	int extra = (got == (int)kSecretSize) ? _read(fd, g_secret, 1) : 0;
	_close(fd);
	return got == (int)kSecretSize && extra == 0;
#else
	int fd = open(g_secret_path.c_str(), O_RDONLY | O_CLOEXEC);
	if (fd < 0) return false;
	ssize_t got = read(fd, g_secret, kSecretSize);
	char probe = 0;
	ssize_t extra = (got == (ssize_t)kSecretSize) ? read(fd, &probe, 1) : 0;
	close(fd);
	return got == (ssize_t)kSecretSize && extra == 0;
#endif
}

/* Exclusive create avoids two workers generating different secrets at once.
 * A loser re-reads the winner's file instead of overwriting it. */
bool create_secret_file()
{
	unsigned char candidate[kSecretSize];
	if (!kbootstrap::random_bytes(candidate, sizeof(candidate))) return false;
#ifdef _WIN32
	int fd = _open(g_secret_path.c_str(),
		_O_WRONLY | _O_CREAT | _O_EXCL | _O_BINARY, _S_IREAD | _S_IWRITE);
	if (fd < 0) return false;
	int written = _write(fd, candidate, (unsigned int)kSecretSize);
	_close(fd);
	if (written != (int)kSecretSize) return false;
#else
	int fd = open(g_secret_path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
	if (fd < 0) return false;
	ssize_t written = write(fd, candidate, kSecretSize);
	int sync_result = fsync(fd);
	close(fd);
	if (written != (ssize_t)kSecretSize || sync_result != 0) return false;
#endif
	memcpy(g_secret, candidate, sizeof(candidate));
	return true;
}

} // namespace

bool csrf_token_init(const char* base_dir, const char* admin_user, const char* password)
{
	if (g_ready.load()) return true;
	// Two threads may race here; both then read the same exclusively-created
	// secret file, so the result is identical. No lock is needed for that.
	if (make_secret_path(base_dir) && (read_secret_file() ||
		create_secret_file() || read_secret_file())) {
		g_ready.store(true);
		return true;
	}
	// A read-only installation directory must not break management writes. Fall
	// back to a key derived from the configured admin credential, which every
	// worker computes identically; changing the password rotates the key.
	if (admin_user == NULL || password == NULL) return false;
	std::string material = "kangle-csrf-v1:";
	material += admin_user;
	material += ':';
	material += password;
	unsigned char derived[16];
	KMD5BIN(material.data(), (int)material.size(), (char*)derived);
	memset(g_secret, 0, sizeof(g_secret));
	memcpy(g_secret, derived, sizeof(derived));
	g_ready.store(true);
	return true;
}

bool csrf_token_issue_ttl(char* out, size_t capacity, int ttl_seconds)
{
	if (!g_ready.load() || out == NULL) return false;
	unsigned char nonce[kNonceSize];
	if (!kbootstrap::random_bytes(nonce, sizeof(nonce))) return false;
	char nonce_hex[kNonceSize * 2 + 1];
	to_hex(nonce, sizeof(nonce), nonce_hex);
	char message[64];
	int message_len = snprintf(message, sizeof(message), "%lld.%s",
		(long long)((long long)time(NULL) + ttl_seconds), nonce_hex);
	if (message_len <= 0 || (size_t)message_len >= sizeof(message)) return false;
	unsigned char mac[16];
	hmac_md5(g_secret, sizeof(g_secret), (const unsigned char*)message,
		(size_t)message_len, mac);
	char mac_hex[sizeof(mac) * 2 + 1];
	to_hex(mac, sizeof(mac), mac_hex);
	int total = snprintf(out, capacity, "%s.%s", message, mac_hex);
	return total > 0 && (size_t)total < capacity;
}

bool csrf_token_issue(char* out, size_t capacity)
{
	return csrf_token_issue_ttl(out, capacity, kTokenTtlSeconds);
}

bool csrf_token_validate(const char* token, size_t len)
{
	if (!g_ready.load() || token == NULL || len == 0 || len > 200) return false;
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
	unsigned char expected[16];
	char message[64];
	int message_len = snprintf(message, sizeof(message), "%.*s.%.*s",
		(int)expiry_len, token, (int)nonce_hex_len, first + 1);
	if (message_len <= 0 || (size_t)message_len >= sizeof(message)) return false;
	hmac_md5(g_secret, sizeof(g_secret), (const unsigned char*)message,
		(size_t)message_len, expected);
	unsigned char supplied[16];
	size_t mac_hex_len = len - (size_t)(second + 1 - token);
	if (!from_hex(second + 1, mac_hex_len, supplied, sizeof(supplied))) return false;
	if (!constant_time_equal(expected, supplied, sizeof(expected))) return false;
	long long now = (long long)time(NULL);
	// Reject expired tokens and absurd future expiries (clock jumps).
	return expiry >= now && expiry <= now + kTokenTtlSeconds * 2;
}
