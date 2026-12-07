#ifndef KCSRFTOKEN_H
#define KCSRFTOKEN_H
#include <stddef.h>
/*
 * Stateless CSRF tokens for the management API.
 *
 * kangle runs several worker processes (fork on POSIX, CreateProcess on
 * Windows), so an in-memory token list cannot validate a token issued by a
 * different worker. Instead every worker reads the same secret file at
 * startup and signs tokens with HMAC-MD5:
 *
 *   <expiry>.<nonce-hex>.<mac-hex>
 *
 * The nonce carries 128 bits from the OS CSPRNG. HMAC-MD5 is used only as a
 * keyed PRF to keep the implementation dependency-free; the nonce, not the
 * digest, provides unforgeability. This is not a password hash and must not be
 * reused as one. A SHA-256 HMAC can replace it without changing the wire shape.
 *
 * Scope: tokens authenticate the browser JSON/WHM API path. Native legacy HTML
 * forms and non-browser automation keep the existing POST + same-origin policy;
 * they are not token-bound by this module.
 */
bool csrf_token_init(const char* base_dir, const char* admin_user, const char* password);
/* ttl_seconds < 0 issues an already expired token; used by bounded tests. */
bool csrf_token_issue_ttl(char* out, size_t capacity, int ttl_seconds);
bool csrf_token_issue(char* out, size_t capacity);
bool csrf_token_validate(const char* token, size_t len);
#endif
