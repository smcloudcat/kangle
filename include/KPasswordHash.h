#ifndef KPASSWORDHASH_H
#define KPASSWORDHASH_H
/* Salted SHA-256 password storage for the management credential.
 *
 * The stored form is self-describing: "sha256$<salt-hex>$<digest-hex>". Any
 * verifier that recognises the prefix can check the value without consulting
 * the config's crypt attribute, which is what makes an in-place migration
 * possible: a value written by an older build still verifies through its own
 * legacy path, and a value written by this one verifies here even if the
 * surrounding config still says md5.
 *
 * Deliberately dependency-free apart from the bundled SHA-256 so the same code
 * compiles for the server, the modules and the host-side test harnesses. */
#include <stddef.h>
#include <string>

#define KPASSWORD_SHA256_PREFIX "sha256$"
#define KPASSWORD_SHA256_SALT_BYTES 16

/* True when the stored value uses the salted SHA-256 form. Only the prefix is
 * inspected, so a truncated or malformed value is reported as "looks like"
 * and then refused by verify() instead of falling through to md5. */
bool kpassword_is_sha256(const char* stored);

/* Hash a plaintext password with a fresh random salt. Returns false only when
 * the platform random source fails; nothing is written to out in that case, so
 * a caller must refuse the password change rather than store it unhashed. */
bool kpassword_hash(const char* plain, std::string& out);

/* Same, with an explicit salt. Used by the vectors in the test harness; the
 * server always goes through the random-salt form. */
bool kpassword_hash_with_salt(const char* plain, const unsigned char* salt,
	size_t salt_len, std::string& out);

/* Constant-time verification against a stored "sha256$..." value. Returns
 * false for any value that is not in that form. */
bool kpassword_verify(const char* plain, const char* stored);

#endif
