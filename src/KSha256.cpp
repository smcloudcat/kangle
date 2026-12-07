#include "KSha256.h"
#include <string.h>

namespace {

const unsigned int kRound[64] = {
	0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u,
	0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
	0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u,
	0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
	0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
	0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
	0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u,
	0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
	0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u,
	0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
	0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u,
	0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
	0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u,
	0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
	0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
	0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u
};

inline unsigned int rotr(unsigned int value, int bits)
{
	return (value >> bits) | (value << (32 - bits));
}

void compress(unsigned int state[8], const unsigned char block[64])
{
	unsigned int w[64];
	for (int i = 0; i < 16; ++i) {
		w[i] = ((unsigned int)block[i * 4] << 24) |
			((unsigned int)block[i * 4 + 1] << 16) |
			((unsigned int)block[i * 4 + 2] << 8) |
			(unsigned int)block[i * 4 + 3];
	}
	for (int i = 16; i < 64; ++i) {
		unsigned int s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
		unsigned int s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
		w[i] = w[i - 16] + s0 + w[i - 7] + s1;
	}
	unsigned int a = state[0], b = state[1], c = state[2], d = state[3];
	unsigned int e = state[4], f = state[5], g = state[6], h = state[7];
	for (int i = 0; i < 64; ++i) {
		unsigned int s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
		unsigned int ch = (e & f) ^ ((~e) & g);
		unsigned int t1 = h + s1 + ch + kRound[i] + w[i];
		unsigned int s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
		unsigned int maj = (a & b) ^ (a & c) ^ (b & c);
		unsigned int t2 = s0 + maj;
		h = g; g = f; f = e; e = d + t1;
		d = c; c = b; b = a; a = t1 + t2;
	}
	state[0] += a; state[1] += b; state[2] += c; state[3] += d;
	state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

void wipe(void* data, size_t len)
{
	volatile unsigned char* p = (volatile unsigned char*)data;
	while (len--) *p++ = 0;
}

} // namespace

void ksha256_init(KSha256Ctx* ctx)
{
	ctx->state[0] = 0x6a09e667u;
	ctx->state[1] = 0xbb67ae85u;
	ctx->state[2] = 0x3c6ef372u;
	ctx->state[3] = 0xa54ff53au;
	ctx->state[4] = 0x510e527fu;
	ctx->state[5] = 0x9b05688cu;
	ctx->state[6] = 0x1f83d9abu;
	ctx->state[7] = 0x5be0cd19u;
	ctx->length = 0;
	ctx->buffered = 0;
}

void ksha256_update(KSha256Ctx* ctx, const void* data, size_t len)
{
	const unsigned char* input = (const unsigned char*)data;
	ctx->length += (unsigned long long)len;
	if (ctx->buffered != 0) {
		size_t needed = 64 - ctx->buffered;
		size_t take = len < needed ? len : needed;
		memcpy(ctx->buffer + ctx->buffered, input, take);
		ctx->buffered += take;
		input += take;
		len -= take;
		if (ctx->buffered == 64) {
			compress(ctx->state, ctx->buffer);
			ctx->buffered = 0;
		}
	}
	while (len >= 64) {
		compress(ctx->state, input);
		input += 64;
		len -= 64;
	}
	if (len != 0) {
		memcpy(ctx->buffer, input, len);
		ctx->buffered = len;
	}
}

void ksha256_final(KSha256Ctx* ctx, unsigned char out[32])
{
	unsigned long long bits = ctx->length * 8;
	unsigned char pad = 0x80;
	ksha256_update(ctx, &pad, 1);
	unsigned char zero = 0;
	while (ctx->buffered != 56) {
		ksha256_update(ctx, &zero, 1);
	}
	unsigned char tail[8];
	for (int i = 0; i < 8; ++i) {
		tail[i] = (unsigned char)(bits >> (56 - i * 8));
	}
	ksha256_update(ctx, tail, sizeof(tail));
	for (int i = 0; i < 8; ++i) {
		out[i * 4] = (unsigned char)(ctx->state[i] >> 24);
		out[i * 4 + 1] = (unsigned char)(ctx->state[i] >> 16);
		out[i * 4 + 2] = (unsigned char)(ctx->state[i] >> 8);
		out[i * 4 + 3] = (unsigned char)ctx->state[i];
	}
	wipe(ctx, sizeof(*ctx));
}

void ksha256(const void* data, size_t len, unsigned char out[32])
{
	KSha256Ctx ctx;
	ksha256_init(&ctx);
	ksha256_update(&ctx, data, len);
	ksha256_final(&ctx, out);
}

void khmac_sha256(const void* key, size_t key_len,
	const void* data, size_t data_len, unsigned char out[32])
{
	unsigned char block[64];
	unsigned char inner[32];
	unsigned char outer[32];
	memset(block, 0, sizeof(block));
	if (key_len > sizeof(block)) {
		ksha256(key, key_len, block);
	} else if (key_len != 0) {
		memcpy(block, key, key_len);
	}
	for (size_t i = 0; i < sizeof(block); ++i) {
		block[i] ^= 0x36;
	}
	KSha256Ctx ctx;
	ksha256_init(&ctx);
	ksha256_update(&ctx, block, sizeof(block));
	ksha256_update(&ctx, data, data_len);
	ksha256_final(&ctx, inner);
	for (size_t i = 0; i < sizeof(block); ++i) {
		block[i] ^= 0x36 ^ 0x5c;
	}
	ksha256_init(&ctx);
	ksha256_update(&ctx, block, sizeof(block));
	ksha256_update(&ctx, inner, sizeof(inner));
	ksha256_final(&ctx, outer);
	memcpy(out, outer, sizeof(outer));
	wipe(block, sizeof(block));
	wipe(inner, sizeof(inner));
	wipe(outer, sizeof(outer));
}
