/*
 * Copyright (c) 2010, NanChang BangTeng Inc
 *
 * kangle web server              http://www.kangleweb.net/
 * ---------------------------------------------------------------------
 *
 *  This program is free software; you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation; either version 2 of the License, or
 *  (at your option) any later version.
 *
 *  This program is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 *
 *  You should have received a copy of the GNU General Public License
 *  along with this program; if not, write to the Free Software
 *  Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA 02111, USA.
 *  See COPYING file for detail.
 *
 *  Author: KangHongjiu <keengo99@gmail.com>
 */

#include "global.h"

#include<time.h>

#include <atomic>
#include <sstream>

#include<map>
#include<string>
#include<list>
#include<stdarg.h>

 //#include	"modules.h"
#include	"utils.h"
#include	"http.h"
#include	"cache.h"
#include	"log.h"
#include 	"KHttpManage.h"
#include	"KCsrfToken.h"
#include	"KManageCsrf.h"
#include	"KConfigTree.h"
#include 	"kselector_manager.h"
#include	"kmalloc.h"
#include "KHttpObjectHash.h"
#include "kthread.h"
#include "KVirtualHostManage.h"
#include "KSequence.h"
#include "kmd5.h"
#include "KFastcgiUtils.h"
#include "KFastcgiFetchObject.h"
#include "KApiFetchObject.h"
#include "KObjectList.h"
#include "KHttpProxyFetchObject.h"
#include "KPoolableSocketContainer.h"
#include "lang.h"
#include "time_utils.h"
#include "KHttpDigestAuth.h"
#include "KHttpBasicAuth.h"
#include "KSSLSniContext.h"
#include "KBigObjectContext.h"
#include "KHttpLib.h"
#include "KAcserverManager.h"
#include "KHttpUpstream.h"
#include "KDefer.h"
#ifndef KANGLE_FREE
#include "KWhiteList.h"
#endif
#include "KHttp2.h"
#include "HttpFiber.h"
#include "ksapi.h"
#include "kaddr.h"
#include "KLogDrill.h"
#include "kfiber.h"

volatile uint32_t kgl_log_count = 0;
using namespace std;
unsigned total_connect = 0;
/* idle connections closed at once when connect max is reached (as nginx does) */
#define KGL_IDLE_CLOSE_COUNT 32
namespace kangle {
	typedef std::map<ip_addr, unsigned> intmap;
	intmap m_ip;
	KMutex ip_lock;
	void dump_connect_per_ip(kgl::serializable* sl) {
		sl->add("max_per_ip", conf.max_per_ip);
		KLocker locker(&ip_lock);
		for (auto it = m_ip.begin(); it != m_ip.end(); it++) {
			char ip[MAXIPLEN];
			ksocket_ipaddr_ip(&(*it).first, ip, sizeof(ip));
			auto sl_ip = sl->add_obj_array("info");
			if (!sl_ip) {
				continue;
			}
			sl_ip->add("ip", ip);
			sl_ip->add("count", (*it).second);
		}
	}
	KString get_connect_per_ip() {
		KStringBuf s;
		s << "<html><head><LINK href=/main.css type='text/css' rel=stylesheet></head><body>";
		s << LANG_MAX_CONNECT_PER_IP << conf.max_per_ip;
		s << "<script language='javascript'>\n\
	var ips=new Array();\n\
	function show_ips(){\n\
		document.write('<table border=1><tr><td>" << LANG_IP << "</td><td>" << LANG_CONNECT_COUNT << "</td></tr>');\n\
		for(var i=0;i<ips.length;i++){\n\
			document.write('<tr><td>'+ips[i][0]+'</td><td>'+ips[i][1]+'</td>');\n\
		}\
		document.write('</table>');\n\
	}\n\
	function compare_ips(a,b) {\n\
		return b[1] - a[1];\n\
	}\n";
		ip_lock.Lock();
		intmap::iterator it;
		for (it = m_ip.begin(); it != m_ip.end(); it++) {
			char ip[MAXIPLEN];
			ksocket_ipaddr_ip(&(*it).first, ip, sizeof(ip));
			s << "ips.push(new Array('" << ip << "'," << (*it).second << "));\n";
		}
		ip_lock.Unlock();
		s << "ips.sort(compare_ips);\n\
	show_ips();\n\
	</script>";
		//s << "<!-- total connect = " << total << " -->\n";
		s << endTag() << "</body></html>";
		return s.str();
	}
	void del_request(void* data) {
#ifdef RQ_LEAK_DEBUG
		kconnection* c = (kconnection*)data;
#endif
		ip_lock.Lock();
		total_connect--;
#ifdef RQ_LEAK_DEBUG
		klist_remove(&c->queue_edge);
#endif
		ip_lock.Unlock();
	}
	void del_request_per_ip(void* data) {
		kconnection* c = (kconnection*)data;
		ip_addr ip;
		ksocket_ipaddr(&c->addr, &ip);
		intmap::iterator it2;
		ip_lock.Lock();
		total_connect--;
#ifdef RQ_LEAK_DEBUG
		klist_remove(&c->queue_edge);
#endif
		it2 = m_ip.find(ip);
		assert(it2 != m_ip.end());
		(*it2).second--;
		if ((*it2).second == 0) {
			m_ip.erase(it2);
		}
		ip_lock.Unlock();
	}
	bool is_upstream_tcp(Proto_t proto) {
		switch (proto) {
		case Proto_http:
			return false;
		default:
			return true;
		}
	}
	kgl_connection_result kgl_on_new_connection(kconnection* c) {
		unsigned max = (unsigned)conf.max;
		unsigned max_per_ip = conf.max_per_ip;
		kassert(c->server);
#ifdef LINUX_EPOLL
		if (!KBIT_TEST(c->server->flags, WORK_MODEL_TCP | WORK_MODEL_SSL)) {
			KBIT_SET(c->st.base.st_flags, STF_ALLOW_HALF_CLOSE);
		}
#endif
		if (KBIT_TEST(c->server->flags, WORK_MODEL_MANAGE)) {
			if (max > 0) {
				max += 100;
			}
			if (max_per_ip > 0) {
				max_per_ip += 10;
			}
		}
		kgl_cleanup_t* pt;
		intmap::iterator it2;
		ip_addr ip;
		ip_lock.Lock();
		if (max > 0 && total_connect >= max) {
			ip_lock.Unlock();
			/* Close idle keep-alive connections instead of refusing this one.
			 * Their slots come back as soon as they finish closing, so the
			 * count may pass max by the connections still closing. */
			int closed = kselector_manager_close_idle(KGL_IDLE_CLOSE_COUNT);
			static volatile time_t last_log_sec = 0;
			if (last_log_sec != kgl_current_sec) {
				last_log_sec = kgl_current_sec;
				klog(KLOG_WARNING, "connect max [%u] reached, closed %d idle connections\n", max, closed);
			}
			if (closed <= 0) {
				return kgl_connection_too_many;
			}
			ip_lock.Lock();
			// Closing an idle connection is asynchronous. Re-check the count
			// after reacquiring the lock so concurrent accepts cannot all pass
			// merely because one or more closes were scheduled.
			if (total_connect >= max) {
				ip_lock.Unlock();
				return kgl_connection_too_many;
			}
		}
		kgl_connection_result success_result = kgl_connection_success;
		if (conf.keep_alive_count > 0 && total_connect >= conf.keep_alive_count) {
			KBIT_SET(success_result, kgl_connection_no_keep_alive);
		}
		if (max_per_ip == 0) {
			total_connect++;
#ifdef RQ_LEAK_DEBUG
			klist_append(&all_connection, &c->queue_edge);
#endif
			ip_lock.Unlock();
			pt = kgl_cleanup_add(c->pool, del_request, c);
			return success_result;
		}
		ksocket_ipaddr(&c->addr, &ip);
		it2 = m_ip.find(ip);
		if (it2 == m_ip.end()) {
			m_ip.insert(std::pair<ip_addr, unsigned>(ip, 1));
		} else {
			if ((*it2).second >= max_per_ip) {
				goto max_per_ip;
			}
			(*it2).second++;
		}
		total_connect++;
#ifdef RQ_LEAK_DEBUG
		klist_append(&all_connection, &c->queue_edge);
#endif
		ip_lock.Unlock();
		pt = kgl_cleanup_add(c->pool, del_request_per_ip, c);
		return success_result;
	max_per_ip:
		ip_lock.Unlock();
#ifdef ENABLE_BLACK_LIST
		if (conf.per_ip_deny) {
			char ips[MAXIPLEN];
			ksocket_sockaddr_ip(&c->addr, ips, MAXIPLEN);
			conf.gvm->vhs.blackList->AddDynamic(ips);
		}
#endif
		return kgl_connection_per_limit;
	}
};
// Query parameters whose value must not reach the access log. The management
// pages append the CSRF token to every form action URL, so the token is a real
// query parameter on the wire - it cannot be kept out of the request line, but
// it does not belong in a log that gets shipped, rotated and archived. Only
// these names are masked: the mechanism is cheap, guessing at a general
// "looks secret" rule is not.
static bool is_credential_param(const char* name, size_t len) {
	static const char* const names[] = { "_csrf", "password", "passwd", "pwd" };
	for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); i++) {
		if (strlen(names[i]) == len && strncasecmp(name, names[i], len) == 0) {
			return true;
		}
	}
	return false;
}
// Copy a query string, replacing the value of a credential parameter with
// three asterisks. The name and the separator stay so an operator can still
// tell the field was sent, and every other parameter is written verbatim.
// Bounded by len because the same helper serves a header value as well.
static void append_masked_query(const char* query, size_t len, KStringBuf& l) {
	size_t pos = 0;
	while (pos < len) {
		size_t end = pos;
		while (end < len && query[end] != '&') {
			end++;
		}
		const char* name = query + pos;
		const char* eq = (const char*)memchr(name, '=', end - pos);
		if (eq != NULL && is_credential_param(name, (size_t)(eq - name))) {
			l.write_all(name, (int)(eq - name) + 1);
			l.WSTR("***");
		} else {
			l.write_all(name, (int)(end - pos));
		}
		if (end >= len) {
			break;
		}
		l.WSTR("&");
		pos = end + 1;
	}
}
// A same-origin Referer carries the whole page URL, including the query of the
// form action that produced it, so the same names are masked there. Everything
// before the query is written verbatim: the referer column must stay readable.
static void append_log_referer(const char* referer, int len, KStringBuf& l) {
	const char* q = (const char*)memchr(referer, '?', (size_t)len);
	if (q == NULL) {
		l.write_all(referer, len);
		return;
	}
	int prefix = (int)(q - referer) + 1;
	l.write_all(referer, prefix);
	append_masked_query(referer + prefix, (size_t)(len - prefix), l);
}
void log_access(KHttpRequest* rq) {
	//printf("log_access=[%p]\n", rq);
	int log_radio = conf.log_radio;
	if (log_radio > 1) {
		//日志抽样
		uint32_t log_count = katom_inc((void*)&kgl_log_count);
		if (log_count % log_radio != 0) {
			return;
		}
	}
	if (rq->is_bad_url()) {
		klog(KLOG_ERR, "BAD REQUEST FROM [%s].\n", rq->getClientIp());
		return;
	}
	INT64 sended_length = rq->sink->data.send_size;
	KStringBuf l(512);
	KLogElement* s = &accessLogger;
	auto svh = kangle::get_virtual_host(rq);
#ifndef HTTP_PROXY
	if (svh) {
#ifdef ENABLE_BLACK_LIST
		KIpList* iplist = svh->vh->blackList;
		if (iplist) {
			iplist->addStat(rq->sink->data.flags, rq->ctx.filter_flags);
		}
#endif
#ifdef ENABLE_VH_LOG_FILE
		if (svh->vh->logger) {
			s = svh->vh->logger;
		}
#endif
	}
#endif
	if (s->place == LOG_NONE
#ifdef ENABLE_LOG_DRILL
		&& conf.log_drill <= 0
#endif
		) {
		return;
	}
	kgl_str_t referer;
	kgl_str_t user_agent;
	//char* referer = NULL;
	//const char* user_agent = NULL;
	char tmp[64];
	l << rq->getClientIp();
	//l.WSTR(":");
	//l << rq->sink->get_remote_port();
	l.WSTR(" - ");
	if (rq->auth) {
		const char* user = rq->auth->getUser();
		if (user && *user) {
			l << user;
		} else {
			l.WSTR("-");
		}
	} else {
		l.WSTR("-");
	}
	l.WSTR(" ");
	timeLock.Lock();
	l.write_all((char*)cachedLogTime, 28);
	timeLock.Unlock();
	l.WSTR(" \"");
	auto meth = rq->get_method2();
	l.write_all(meth->data, meth->len);
	l.WSTR(" ");
#ifdef HTTP_PROXY
	if (rq->sink->data.meth != METH_CONNECT)
#endif
		l << (KBIT_TEST(rq->sink->data.raw_url.flags, KGL_URL_ORIG_SSL) ? "https://"_CS : "http://"_CS);
	KUrl* url = &rq->sink->data.raw_url;
	build_url_host_port(url, l);
#ifdef HTTP_PROXY
	if (rq->sink->data.meth != METH_CONNECT)
#endif
		l << url->path;
	if (url->param) {
		l << "?"_CS;
		append_masked_query(url->param, strlen(url->param), l);
	}
	switch (rq->sink->data.http_version) {
	case 0x200:
		l.WSTR(" HTTP/2\" ");
		break;
	case 0x300:
		l.WSTR(" HTTP/3\" ");
		break;
	case 0x100:
		l.WSTR(" HTTP/1.0\" ");
		break;
	default:
		l.WSTR(" HTTP/1.1\" ");
		break;
	}
	l << rq->sink->data.status_code << " "_CS;
	l.write_all(tmp, sprintf(tmp, INT64_FORMAT, sended_length));
#ifndef NDEBUG
	kgl_str_t range;
	if (rq->get_http_value(_KS("Range"), &range)) {
		l << " \"";
		l.write_all(range.data, (int)range.len);
		l << "\"";
	}
#endif
	l.WSTR(" \"");
	if (rq->get_http_value(kgl_header_referer, &referer)) {
		append_log_referer(referer.data, (int)referer.len, l);
	} else {
		l.WSTR("-");
	}
	l.WSTR("\" \"");
	if (rq->get_http_value(kgl_header_user_agent, &user_agent)) {
		l.write_all(user_agent.data, (int)user_agent.len);
	} else {
		l.WSTR("-");
	}
#ifndef NDEBUG
	l.WSTR("\"[");
	l << "F" << (unsigned)rq->sink->data.flags << "f" << (unsigned)rq->ctx.filter_flags;
	if (!rq->ctx.upstream_expected_done) {
		l.WSTR("d");
	}
#ifdef KSOCKET_SSL
#ifdef SSL_READ_EARLY_DATA_SUCCESS
	kssl_session* ssl = rq->sink->get_ssl();
	if (ssl && ssl->in_early) {
		l.WSTR("e");
	}
#endif
#endif
	if (rq->ctx.read_huped) {
		l.WSTR("h");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_CACHE_HIT)) {
		l.WSTR("C");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_OBJ_STORED)) {
		l.WSTR("S");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_UPSTREAM)) {
		l.WSTR("U");
		if (KBIT_TEST(rq->sink->data.flags, RQ_UPSTREAM_ERROR)) {
			l.WSTR("E");
		}
	}
	if (rq->ctx.parent_signed) {
		l.WSTR("P");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_OBJ_VERIFIED)) {
		l.WSTR("V");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_TE_COMPRESS)) {
		l.WSTR("Z");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_TE_CHUNKED)) {
		l.WSTR("K");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_HAS_KEEP_CONNECTION | RQ_CONNECTION_CLOSE) == RQ_HAS_KEEP_CONNECTION) {
		l.WSTR("L");
	}
	if (rq->ctx.upstream_connection_keep_alive) {
		l.WSTR("l");
	}
	if (KBIT_TEST(rq->sink->data.flags, RQ_INPUT_CHUNKED)) {
		l.WSTR("I");
	}
	if (KBIT_TEST(rq->ctx.filter_flags, RQF_CC_PASS)) {
		l.WSTR("p");
	}
	if (KBIT_TEST(rq->ctx.filter_flags, RQF_CC_HIT)) {
		l.WSTR("c");
	}
	if (rq->sink->data.first_response_time_msec > 0) {
		l.WSTR("T");
		INT64 t2 = rq->sink->data.first_response_time_msec - rq->sink->data.begin_time_msec;
		l << t2;
	}
	if (rq->sink->data.mark != 0) {
		l.WSTR("m");
		l << (int)rq->sink->data.mark;
	}
	if (conf.log_event_id) {
		l.WSTR(" ");
		l.add(rq->sink->data.begin_time_msec, INT64_FORMAT_HEX);
		l.WSTR("-");
		l.add((INT64)rq, INT64_FORMAT_HEX);
	}
	l.WSTR("]\n");
#else
	l.WSTR("\"\n");
#endif
	if (s->place != LOG_NONE) {
		s->startLog();
		s->write(l.c_str(), l.size());
		s->endLog(false);
	}
#ifdef ENABLE_LOG_DRILL
	if (conf.log_drill > 0) {
		add_log_drill(rq, l);
	}
#endif
}

KGL_RESULT stageHttpManageLogin(KHttpRequest* rq) {
	bool stale = false;
	if (rq->auth) {
		stale = rq->auth->stale_nonce;
		delete rq->auth;
		rq->auth = NULL;
	}
#ifdef ENABLE_DIGEST_AUTH
	if (conf.auth_type == AUTH_DIGEST) {
		KHttpDigestAuth* auth = new KHttpDigestAuth();
		auth->init(rq, PROGRAM_NAME);
		auth->set_stale(stale);
		rq->auth = auth;
	} else
#endif
		rq->auth = new KHttpBasicAuth(PROGRAM_NAME);
	rq->auth->set_auth_header(AUTH_HEADER_WEB);
	const char path_split_str[2] = { PATH_SPLIT_CHAR,0 };
	KAutoBuffer buffer(rq->sink->pool);
	buffer << "<html><body>401 Unauthorized. Please configure the admin user and password in "
		<< "kangle_installed_path" << path_split_str << "etc" << path_split_str
		<< "config.xml</body></html>";
	return send_auth2(rq, &buffer);
}
/* Legacy webadmin still uses GET actions. Validate the browser's origin rather
 * than banning GET, and retain headerless CLI/Basic-auth automation. This is
 * defense in depth pending a POST + CSRF-token migration of all actions. */
static bool is_cross_site_manage_request(KHttpRequest* rq) {
	/* Only the inert entry frameset may be opened from an external panel.
	 * Never extend this exception to .whm files or action URLs. */
	if (rq->sink->data.meth == METH_GET && rq->sink->data.url->path != NULL &&
		strcmp(rq->sink->data.url->path, "/") == 0) {
		return false;
	}
	kgl_str_t value;
	if (rq->get_http_value(_KS("Sec-Fetch-Site"), &value)) {
		// Address-bar/bookmark navigation has no initiator origin. Permit it
		// only for the native read-only configuration entry, never writes.
		bool direct_config_read = rq->sink->data.meth == METH_GET &&
			rq->sink->data.url->path != NULL &&
			strcmp(rq->sink->data.url->path, "/config") == 0 &&
			kgl_mem_case_same(value.data, value.len, _KS("none"));
		// same-site is NOT same-origin (ports and sibling hosts differ).
		if (!direct_config_read && !kgl_mem_case_same(value.data, value.len, _KS("same-origin"))) {
			return true;
		}
		// Do not let Fetch Metadata mask a contradictory Origin/Referer.
	}
	bool is_origin = rq->get_http_value(_KS("Origin"), &value);
	if (!is_origin && !rq->get_http_value(_KS("Referer"), &value)) {
		return false;
	}
	const KUrl& target = rq->sink->data.raw_url;
	std::string text(value.data, value.len);
	if (text.compare(0, 7, "http://") != 0 && text.compare(0, 8, "https://") != 0) {
		return true; // opaque/null origins and non-HTTP URLs
	}
	// Fail closed on ambiguous authorities, embedded NULs and userinfo.
	if (text.find_first_of("\r\n\t \\") != std::string::npos ||
		text.find('\0') != std::string::npos) return true;
	size_t authority_start = text.find("://") + 3;
	size_t authority_end = text.find_first_of("/?#", authority_start);
	std::string authority = text.substr(authority_start, authority_end - authority_start);
	if (authority.empty() || authority.find('@') != std::string::npos ||
		(is_origin && authority_end != std::string::npos)) return true;
	// Do not rely on a general URL parser's permissive atoi-style port parsing.
	size_t port_start = std::string::npos;
	if (authority[0] == '[') {
		size_t close = authority.find(']');
		if (close == std::string::npos) return true;
		if (close + 1 < authority.size()) {
			if (authority[close + 1] != ':') return true;
			port_start = close + 2;
		}
	} else {
		size_t colon = authority.find(':');
		if (colon != std::string::npos) port_start = colon + 1;
	}
	if (port_start != std::string::npos) {
		if (port_start == authority.size()) return true;
		unsigned int port = 0;
		for (size_t i = port_start; i < authority.size(); ++i) {
			if (authority[i] < '0' || authority[i] > '9') return true;
			port = port * 10 + (authority[i] - '0');
			if (port > 65535) return true;
		}
		if (port == 0) return true;
	}
	// parse_url expects a path even for Origin's authority-only URL.
	if (authority_end == std::string::npos) text += '/';
	KUrl from(false);
	if (target.host == NULL || !parse_url(text.c_str(), &from) || from.host == NULL) {
		return true;
	}
	return strcasecmp(from.host, target.host) != 0 || from.port != target.port ||
		KBIT_TEST(from.flags, KGL_URL_ORIG_SSL) != KBIT_TEST(target.flags, KGL_URL_ORIG_SSL);
}
// Deliberately scoped migration: read pages stay GET; these runtime/configuration
// mutations require POST for both browser and headerless Basic-auth clients.
// This supplements (does not replace) the same-origin browser check above.
// Browser-originated requests additionally need a signed CSRF token (header for
// fetch/JSON callers, `_csrf` in the action URL for native forms); headerless
// Basic-auth automation stays exempt so scripts and monitoring keep working.
static bool manage_action_requires_post(const char* path) {
	static const char* actions[] = {
		"/reboot", "/reboot_submit", "/clean_all_cache", "/scan_disk_cache.km",
		"/flush_disk_cache.km", "/format_disk_cache_dir.km",
		"/reload", "/reload_config", "/reload_vh",
		"/deletelisten", "/newlisten", "/configsubmit", "/vhbase",
		"/tableadd", "/tabledel", "/tableempty", "/tablerename",
		"/downchain", "/accesschangefirst", "/delchain", "/addchain",
		"/editchain", "/delmodel", "/downmodel",
		"/macserveradd", "/del_macserver", "/macserver_node",
		"/acserveradd", "/acserveredit", "/acserverdelete",
		"/cmdform", "/delcmd", "/apiform", "/delapi",
		"/changelang", "/process_kill", "/clear_runtime_ip_list"
	};
	for (size_t i = 0; i < sizeof(actions) / sizeof(actions[0]); ++i) {
		if (strcmp(path, actions[i]) == 0) return true;
	}
	return false;
}
/* Browser-initiated JSON/WHM writes must carry a token issued to this admin
 * origin. Headerless CLI/Basic automation keeps working. Native legacy HTML
 * forms cannot set a header, so they carry the same token in their action URL
 * (see manage_csrf_token); that is the only accepted query field.
 * Tokens are stateless and signed with a per-installation secret, so any worker
 * process can validate a token issued by another. */
static bool manage_request_has_browser_metadata(KHttpRequest* rq) {
	kgl_str_t value;
	return rq->get_http_value(_KS("Origin"), &value) ||
		rq->get_http_value(_KS("Referer"), &value) ||
		rq->get_http_value(_KS("Sec-Fetch-Site"), &value);
}
static bool manage_csrf_token_ok(KHttpRequest* rq) {
	const char* token = NULL;
	size_t token_len = 0;
	kgl_str_t value;
	KUrlValue query;
	if (rq->get_http_value(_KS("X-CSRF-Token"), &value)) {
		token = value.data;
		token_len = value.len;
	} else {
		// Legacy HTML forms append the token to the action URL. Nothing else
		// reads this field: KHttpManage strips it before dispatching.
		if (!query.parse(rq->sink->data.url->param)) {
			return false;
		}
		const char* field = query.getx("_csrf");
		if (field == NULL) {
			return false;
		}
		token = field;
		token_len = strlen(field);
	}
	conf.admin_lock.Lock();
	defer(conf.admin_lock.Unlock());
	if (!csrf_token_init(conf.path.c_str(), conf.admin_user.c_str(), conf.admin_passwd.c_str())) {
		return false;
	}
	return csrf_token_validate(token, token_len, conf.admin_user.c_str(), conf.admin_passwd.c_str());
}
std::string manage_csrf_token() {
	char token[128];
	conf.admin_lock.Lock();
	defer(conf.admin_lock.Unlock());
	if (!csrf_token_init(conf.path.c_str(), conf.admin_user.c_str(), conf.admin_passwd.c_str())) {
		// Without the key the page ships no token, so every browser write is
		// refused with 403. That is the safe direction, but it must not be
		// silent: the usual cause is an etc directory whose filesystem cannot
		// express an owner-only mode (9p/drvfs, CIFS with a fixed fmask, FAT).
		static std::atomic<bool> logged(false);
		if (!logged.exchange(true)) {
			klog(KLOG_ERR, "[ADMIN_CSRF_UNAVAILABLE] cannot create a private csrf key in [%s];"
				" browser management writes will be refused until this is fixed\n",
				conf.path.c_str());
		}
		return std::string();
	}
	// An operator can keep an editor page open longer than a console tab, so
	// page-embedded tokens live fifty minutes. Validation refuses any expiry
	// more than an hour ahead (clock-jump guard), so this stays inside it.
	if (!csrf_token_issue_ttl(token, sizeof(token), 50 * 60,
		conf.admin_user.c_str(), conf.admin_passwd.c_str())) {
		return std::string();
	}
	return std::string(token);
}
static bool manage_api_write_needs_csrf(KHttpRequest* rq) {
	// Every browser-originated management write needs a token, including the
	// native forms and the legacy .km command URLs.
	return rq->sink->data.meth == METH_POST;
}
/* A first install gets an OS-random password, but it stays readable in the
 * private config file until someone rotates it. Browser sessions must change it
 * under /config before any other write takes effect. Headerless automation is
 * deliberately exempt so scripted provisioning keeps working. */
static bool manage_initial_password_blocks(KHttpRequest* rq) {
	if (rq->sink->data.meth != METH_POST) {
		return false;
	}
	const char* path = rq->sink->data.url->path;
	if (path != NULL && strcmp(path, "/configsubmit") == 0) {
		return false;
	}
	if (!manage_request_has_browser_metadata(rq)) {
		return false;
	}
	return kconfig::admin_initial_password_pending(conf.admin_passwd.c_str());
}
KGL_RESULT stageHttpManage(KHttpRequest* rq) {

	conf.admin_lock.Lock();
	if (!checkManageLogin(rq)) {
		conf.admin_lock.Unlock();
		rq->sink->enable_rejection_close_drain();
		char ips[MAXIPLEN];
		rq->sink->get_peer_ip(ips, sizeof(ips));
		klog(KLOG_WARNING, "[ADMIN_FAILED] %s %s\n", ips, rq->sink->data.raw_url.path);
		return stageHttpManageLogin(rq);
	}
	conf.admin_lock.Unlock();
	char ips[MAXIPLEN];
	rq->sink->get_peer_ip(ips, sizeof(ips));
	if (is_cross_site_manage_request(rq)) {
		rq->sink->enable_rejection_close_drain();
		klog(KLOG_WARNING, "[ADMIN_CROSS_SITE] %s %s\n", ips, rq->sink->data.raw_url.path);
		return send_error2(rq, STATUS_FORBIDEN, "cross-site request to the admin port refused");
	}
	if (manage_action_requires_post(rq->sink->data.url->path) && rq->sink->data.meth != METH_POST) {
		rq->sink->enable_rejection_close_drain();
		return send_error2(rq, 405, "POST required for this management action");
	}
	if (manage_api_write_needs_csrf(rq) && manage_request_has_browser_metadata(rq) &&
		!manage_csrf_token_ok(rq)) {
		rq->sink->enable_rejection_close_drain();
		// Only this pre-dispatch rejection is safe for the console to replay.
		// A generic 403 may come from an already-dispatched business operation.
		rq->response_header(_KS("X-Kangle-CSRF-Rejected"), _KS("1"));
		return send_error2(rq, STATUS_FORBIDEN, "missing or invalid CSRF token");
	}
	if (manage_initial_password_blocks(rq)) {
		rq->sink->enable_rejection_close_drain();
		klog(KLOG_WARNING, "[ADMIN_INITIAL_PASSWORD] %s %s\n", ips, rq->sink->data.raw_url.path);
		return send_error2(rq, STATUS_FORBIDEN,
			"the administrator password is still the one generated at installation; "
			"change it under /config before any other management change");
	}
	// Query parameters may contain passwords or API credentials. Never log them.
	klog(KLOG_NOTICE, "[ADMIN_SUCCESS]%s %s\n", ips, rq->sink->data.raw_url.path);
	bool is_static = false;
	if (strcmp(rq->sink->data.url->path, "/") == 0) {
		KFileName file;
		if (file.setName(conf.sysHost->doc_root.c_str(), "/index.html", FOLLOW_LINK_ALL)) {
			is_static = true;
		}
	}
	char* ext_file = strrchr(rq->sink->data.url->path, '.');
	if (ext_file &&
		(strcmp(ext_file, ".whm") == 0 ||
			strcmp(ext_file, ".html") == 0 ||
			strcmp(ext_file, ".js") == 0 ||
			strcmp(ext_file, ".gif") == 0 ||
			strcmp(ext_file, ".css") == 0)
		) {
		is_static = true;
	}
	if (is_static) {
		KBIT_CLR(rq->sink->data.flags, RQ_HAS_AUTHORIZATION);
		assert(rq->is_source_empty());
		auto svh = conf.sysHost->getFirstSubVirtualHost();
		rq->sink->data.bind_opaque(svh);
		if (svh) {
			svh->vh->add_ref();
			return fiber_http_start(rq);
		}
		assert(false);
	}
	rq->ctx.obj = new KHttpObject(rq);
	rq->append_source(new KHttpManage);
	return process_request(rq);
}
