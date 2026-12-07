#ifndef KCSRFTOKEN_H
#define KCSRFTOKEN_H
#include <stddef.h>
/*
 * Stateless CSRF tokens for the management API.
 *
 * kangle runs several worker processes (fork on POSIX, CreateProcess on
 * Windows), so an in-memory token list cannot validate a token issued by a
 * different worker. Instead every worker reads the same secret file at
 * startup. Each operation derives a local HMAC-SHA-256 signing key from that
 * immutable secret and the current administrator username/password:
 *
 *   <expiry>.<nonce-hex>.<mac-hex>
 *
 * The nonce carries 128 bits from the OS CSPRNG. This is not a password hash.
 * Callers must hold the administrator configuration lock across initialization
 * and issue/validate, passing the same current credential snapshot. A worker
 * rejects old tokens after its credentials reload; workers not yet reloaded
 * retain their old credential scope. Restoring identical credentials can revive
 * unexpired tokens; this is credential binding, not a persistent revoke epoch.
 * On explicitly read-only installations without a secret file, compatibility
 * mode is deterministic and its security depends on the credential entropy.
 *
 * Scope: tokens authenticate the browser JSON/WHM API path. Native legacy HTML
 * forms and non-browser automation keep the existing POST + same-origin policy;
 * they are not token-bound by this module.
 */
bool csrf_token_init(const char* base_dir, const char* admin_user, const char* password);
/* ttl_seconds < 0 issues an already expired token; used by bounded tests. */
bool csrf_token_issue_ttl(char* out, size_t capacity, int ttl_seconds,
	const char* admin_user, const char* password);
bool csrf_token_issue(char* out, size_t capacity, const char* admin_user, const char* password);
bool csrf_token_validate(const char* token, size_t len, const char* admin_user, const char* password);
#endif
