#ifndef KREQUEST_RATE_H_99
#define KREQUEST_RATE_H_99
/* Per-client-IP request budgets, isolated by listener class.
 *
 * Connection limits (`connect.max`, `connect.max_per_ip`) count sockets, so a
 * single keep-alive connection can carry an unbounded number of requests. This
 * is the request-side counterpart: a token bucket per client IP, configured by
 * `connect.req_rate` (requests per second) and `connect.req_burst` (bucket
 * size, defaults to the rate). Both default to 0, which disables the check
 * entirely -- no map is consulted and no allocation happens.
 *
 * Business listeners share one table, management listeners another. Both use
 * the configured rate/burst; management is not exempt from request limits.
 * The key is the transport peer as reported by KSink::get_client_ip() at the
 * start of request handling, before any header-based IP mark can rewrite it.
 * Requests forwarded by one proxy therefore share that proxy's bucket within
 * each listener class. Forwarding headers cannot select a different bucket.
 */
enum class KRequestRateClass { Business, Management };
bool krate_allow_request(const char* client_ip, KRequestRateClass request_class = KRequestRateClass::Business);

/* Install the effective policy and discard old tokens only when it changes. */
void krate_configure(unsigned rate, unsigned burst);

/* Forget every bucket, e.g. when the configuration changes the budget. */
void krate_reset();

#endif
