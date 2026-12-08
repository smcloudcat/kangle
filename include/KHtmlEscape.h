#ifndef KHTML_ESCAPE_H_
#define KHTML_ESCAPE_H_
#include <string.h>
#include "KStream.h"
/*
 * Writes display text as HTML. Module get_display() output mixes intentional
 * markup with administrator supplied configuration values (KRedirectMark writes
 * the configured target, KAuthMark writes realm/file, and so on), so the value
 * part must never reach the console as raw markup: a configuration value could
 * otherwise run script in an administrator session.
 *
 * The funnels that publish display text escape the whole string, therefore a
 * module must not rely on get_display() emitting tags. The only two modules that
 * used to emit <font> markup now emit plain text.
 */
inline void khtml_escape_write(KWStream& s, const char* data, size_t len) {
	if (data == nullptr) {
		return;
	}
	size_t start = 0;
	for (size_t i = 0; i < len; ++i) {
		const char* replacement = nullptr;
		switch (data[i]) {
		case '&':
			replacement = "&amp;";
			break;
		case '<':
			replacement = "&lt;";
			break;
		case '>':
			replacement = "&gt;";
			break;
		case '"':
			replacement = "&quot;";
			break;
		case '\'':
			replacement = "&#39;";
			break;
		default:
			break;
		}
		if (replacement == nullptr) {
			continue;
		}
		if (i > start) {
			s.write_all(data + start, (int)(i - start));
		}
		s.write_all(replacement, (int)strlen(replacement));
		start = i + 1;
	}
	if (len > start) {
		s.write_all(data + start, (int)(len - start));
	}
}
inline void khtml_escape_write(KWStream& s, const char* data) {
	if (data != nullptr) {
		khtml_escape_write(s, data, strlen(data));
	}
}
#endif /*KHTML_ESCAPE_H_*/
