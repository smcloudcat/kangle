#ifndef KSHA256_H
#define KSHA256_H
#include <stddef.h>

/* Minimal SHA-256 / HMAC-SHA-256 used for management security tokens.
 * Kept dependency-free so every worker process can compute the same MAC
 * without pulling in a TLS stack. */
struct KSha256Ctx
{
	unsigned int state[8];
	unsigned long long length;
	unsigned char buffer[64];
	size_t buffered;
};

void ksha256_init(KSha256Ctx* ctx);
void ksha256_update(KSha256Ctx* ctx, const void* data, size_t len);
void ksha256_final(KSha256Ctx* ctx, unsigned char out[32]);
void ksha256(const void* data, size_t len, unsigned char out[32]);
void khmac_sha256(const void* key, size_t key_len,
	const void* data, size_t data_len, unsigned char out[32]);

#endif
