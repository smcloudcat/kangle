#include "KPasswordHash.h"
#include <string.h>
#include "KSha256.h"
#include "KBootstrapCredentials.h"

static const char kHex[] = "0123456789abcdef";

static bool decode_salt(const char* hex, size_t hex_len,
	unsigned char* out, size_t out_len) {
	if (hex_len != out_len * 2) {
		return false;
	}
	for (size_t i = 0; i < out_len; ++i) {
		int hi = -1, lo = -1;
		for (int k = 0; k < 16; ++k) {
			if (hex[i * 2] == kHex[k] || hex[i * 2] == (char)(kHex[k] - 32)) hi = k;
			if (hex[i * 2 + 1] == kHex[k] || hex[i * 2 + 1] == (char)(kHex[k] - 32)) lo = k;
		}
		if (hi < 0 || lo < 0) {
			return false;
		}
		out[i] = (unsigned char)((hi << 4) | lo);
	}
	return true;
}

/* Fixed-time comparison of two lowercase hex digests of the same length. A
 * mismatched length is a refusal, not a comparison. */
static bool digest_equal(const char* expected, const char* actual, size_t len) {
	unsigned char diff = 0;
	for (size_t i = 0; i < len; ++i) {
		char a = expected[i];
		char b = actual[i];
		if (a >= 'A' && a <= 'F') a = (char)(a + 32);
		if (b >= 'A' && b <= 'F') b = (char)(b + 32);
		diff = (unsigned char)(diff | (unsigned char)(a ^ b));
	}
	return diff == 0;
}

bool kpassword_is_sha256(const char* stored) {
	if (stored == NULL) {
		return false;
	}
	return strncmp(stored, KPASSWORD_SHA256_PREFIX,
		strlen(KPASSWORD_SHA256_PREFIX)) == 0;
}

bool kpassword_hash_with_salt(const char* plain, const unsigned char* salt,
	size_t salt_len, std::string& out) {
	if (plain == NULL || salt == NULL || salt_len == 0) {
		return false;
	}
	unsigned char digest[32];
	KSha256Ctx ctx;
	ksha256_init(&ctx);
	/* The salt is hashed in its stored (hex) form so a stored value can be
	 * checked without keeping the raw bytes anywhere. */
	char salt_hex[KPASSWORD_SHA256_SALT_BYTES * 2];
	if (salt_len > KPASSWORD_SHA256_SALT_BYTES) {
		salt_len = KPASSWORD_SHA256_SALT_BYTES;
	}
	for (size_t i = 0; i < salt_len; ++i) {
		salt_hex[i * 2] = kHex[salt[i] >> 4];
		salt_hex[i * 2 + 1] = kHex[salt[i] & 15];
	}
	ksha256_update(&ctx, salt_hex, salt_len * 2);
	ksha256_update(&ctx, plain, strlen(plain));
	ksha256_final(&ctx, digest);

	out.clear();
	out.reserve(sizeof(KPASSWORD_SHA256_PREFIX) + salt_len * 2 + 1 + 64);
	out += KPASSWORD_SHA256_PREFIX;
	out.append(salt_hex, salt_len * 2);
	out += '$';
	for (size_t i = 0; i < sizeof(digest); ++i) {
		out += kHex[digest[i] >> 4];
		out += kHex[digest[i] & 15];
	}
	return true;
}

bool kpassword_hash(const char* plain, std::string& out) {
	unsigned char salt[KPASSWORD_SHA256_SALT_BYTES];
	if (!kbootstrap::random_bytes(salt, sizeof(salt))) {
		/* No hashing without a salt: the caller must refuse the change
		 * instead of degrading to a guessable value. */
		return false;
	}
	return kpassword_hash_with_salt(plain, salt, sizeof(salt), out);
}

bool kpassword_verify(const char* plain, const char* stored) {
	if (plain == NULL || !kpassword_is_sha256(stored)) {
		return false;
	}
	const char* salt_hex = stored + strlen(KPASSWORD_SHA256_PREFIX);
	const char* sep = strchr(salt_hex, '$');
	if (sep == NULL) {
		return false;
	}
	size_t salt_hex_len = (size_t)(sep - salt_hex);
	unsigned char salt[KPASSWORD_SHA256_SALT_BYTES];
	if (!decode_salt(salt_hex, salt_hex_len, salt, sizeof(salt))) {
		return false;
	}
	const char* expected = sep + 1;
	if (strlen(expected) != 64) {
		return false;
	}
	std::string computed;
	if (!kpassword_hash_with_salt(plain, salt, sizeof(salt), computed)) {
		return false;
	}
	return digest_equal(expected, computed.c_str() + computed.size() - 64, 64);
}
