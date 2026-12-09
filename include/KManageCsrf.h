#ifndef KMANAGECSRF_H
#define KMANAGECSRF_H
#include <string>
/* Legacy management HTML forms cannot attach request headers, so the shared
 * page helper appends the token to the form action at submit time:
 *
 *   <form action='/configsubmit?item=1&_csrf=<token>' method=post>
 *
 * Returns the token value for the current administrator credentials, or an
 * empty string when no token can be issued. Callers must not fall back to an
 * untokened form: the management port refuses browser POSTs without a token.
 * Takes conf.admin_lock, so never call it while that lock is held. */
std::string manage_csrf_token();
#endif
