#ifndef KREQUEST_RATE_H_99
#define KREQUEST_RATE_H_99
/* Per-client-IP request budget.
 *
 * Connection limits (`connect.max`, `connect.max_per_ip`) count sockets, so a
 * single keep-alive connection can carry an unbounded number of requests. This
 * is the request-side counterpart: a token bucket per client IP, configured by
 * `connect.req_rate` (requests per second) and `connect.req_burst` (bucket
 * size, defaults to the rate). Both default to 0, which disables the check
 * entirely -- no map is consulted and no allocation happens.
 *
 * The key is the transport peer as reported by KSink::get_client_ip() at the
 * start of request handling, before any header-based IP mark can rewrite it.
 * Being proxied by an address-rewriting mark therefore does not make every
 * client share the proxy's bucket.
 */
bool krate_allow_request(const char* client_ip);

/* Forget every bucket, e.g. when the configuration changes the budget. */
void krate_reset();

#endif
