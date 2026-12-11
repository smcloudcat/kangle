#!/usr/bin/env python3
"""Compile the actual management policy functions in a dependency-free harness.

Requires g++. The URL/request types are fixtures, not a full server integration
or a test of khttpd's URL parser. Run: python test/manage_security_regression.py
"""
from pathlib import Path
import subprocess
import tempfile
import re
import json
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[1]


def extract(path, signature):
    source = path.read_text(encoding='utf-8')
    start = source.index(signature)
    brace = source.index('{', start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]


PRELUDE = r'''
#include <string>
#include <vector>
#include <map>
#include <cstring>
#include <cassert>
#include <iostream>
#include <cstdlib>
#define _KS(s) s, sizeof(s)-1
#define METH_GET 1
#define KGL_URL_ORIG_SSL 1
#define KBIT_TEST(v,b) ((v)&(b))
#define KLOG_WARNING 1
#define klog(...) ((void)0)
using KString = std::string;
struct kgl_str_t { const char* data; size_t len; };
bool kgl_mem_case_same(const char* a, size_t n, const char* b, size_t m) {
 return n == m && strncasecmp(a,b,n) == 0;
}
struct KUrl {
 std::string host_store; const char* host = nullptr; const char* path = "/action";
 const char* param = nullptr;
 unsigned int port = 80; int flags = 0;
 KUrl(bool = false) {}
};
bool parse_url(const char* text, KUrl* out) {
 std::string s(text); size_t begin = s.find("://");
 if (begin == std::string::npos) return false;
 out->flags = s.substr(0,begin) == "https" ? 1 : 0;
 out->port = out->flags ? 443 : 80;
 auto authority = s.substr(begin+3, s.find('/',begin+3)-(begin+3));
 auto colon = authority[0] == '[' ? authority.find(':',authority.find(']')) : authority.rfind(':');
 if (colon != std::string::npos) {
  out->port = std::atoi(authority.c_str()+colon+1);
  authority.resize(colon);
 }
 out->host_store = authority; out->host = out->host_store.c_str();
 return !authority.empty();
}
struct Data { int meth = METH_GET; KUrl raw_url; KUrl* url = &raw_url; };
struct Sink {
 Data data; const char* peer = "127.0.0.1"; bool closed = false;
 void shutdown() { closed = true; }
 void get_peer_ip(char* out, size_t size) { std::strncpy(out, peer, size); }
};
struct Auth {
 bool valid = true, session = true, stale_nonce = false;
 int getType() { return 1; }
 const char* getUser() { return "admin"; }
 bool verify(void*, const char*, int) { return valid; }
 bool verifySession(void*) { return session; }
};
#define MAXIPLEN 64
#define X_REAL_IP_HEADER "X-Real-IP"
struct KFile { bool open(const char*, int) { return false; } };
const int fileRead = 0;
struct {
 std::string path, admin_user = "admin", admin_passwd;
 std::vector<KString> admin_ips;
 std::vector<KString> manage_host;
 int auth_type = 1, passwd_crypt = 0;
} conf;
struct KHttpRequest {
 Auth* auth = nullptr;
 Sink object; Sink* sink = &object; std::map<std::string,std::string> headers;
 bool get_http_value(const char* key, size_t, kgl_str_t* value) {
  auto it = headers.find(key); if (it == headers.end()) return false;
  value->data = it->second.data(); value->len = it->second.size(); return true;
 }
};
struct KUrlValue {
 std::map<KString,KString> attribute;
 void put(const KString& name, const KString& value);
};
'''
TESTS = r'''
int main() {
 KUrlValue final_values;
 final_values.put("cmd", "flush_log"); // POST body, parsed first
 final_values.put("cmd", "cache"); // conflicting query must not hide mutation
 assert(final_values.attribute["cmd"] == "flush_log");
 assert(manage_command_requires_post(final_values.attribute["cmd"]));
 KUrlValue read_values;
 read_values.put("cmd", "cache");
 read_values.put("cmd", "test_crash");
 assert(read_values.attribute["cmd"] == "cache");
 assert(!manage_command_requires_post(read_values.attribute["cmd"]));
 for (const char* cmd : {"cache", "dci", "dump_refs_obj"})
  assert(!manage_command_requires_post(cmd));
 for (const char* cmd : {"flush_log", "heapmin", "dump", "dump_memory", "test_crash",
  "test_leak", "dump_connection", "", "future_command"})
  assert(manage_command_requires_post(cmd));
 for (const char* path : {"/reboot", "/reboot_submit", "/clean_all_cache",
  "/scan_disk_cache.km", "/flush_disk_cache.km", "/format_disk_cache_dir.km",
  "/reload", "/reload_config", "/reload_vh",
  "/deletelisten", "/newlisten", "/configsubmit", "/vhbase",
  "/tableadd", "/tabledel", "/tableempty", "/tablerename", "/downchain",
  "/accesschangefirst", "/delchain", "/addchain", "/editchain", "/delmodel",
  "/downmodel", "/macserveradd", "/del_macserver", "/macserver_node",
  "/acserveradd", "/acserveredit", "/acserverdelete", "/cmdform", "/delcmd",
  "/apiform", "/delapi", "/changelang", "/process_kill", "/clear_runtime_ip_list"})
  assert(manage_action_requires_post(path));
 for (const char* path : {"/", "/config", "/process", "/connection", "/cfg/", "/info",
  "/newlistenform", "/editchainform", "/macserver_node_form", "/apilist", "/cgilist",
  "/acserver", "/macserver", "/extends", "/vhlist", "/vhslist", "/command"})
  assert(!manage_action_requires_post(path));
 KHttpRequest rq; rq.sink->data.raw_url.host = "admin.test";
 rq.sink->data.raw_url.port = 3311;
 auto blocked = [&](std::map<std::string,std::string> headers) {
  rq.headers = headers; return is_cross_site_manage_request(&rq);
 };
 assert(!blocked({})); // CLI automation
 assert(!blocked({{"Sec-Fetch-Site","same-origin"}}));
 for (const char* site : {"same-site","cross-site","none","garbage",""})
  assert(blocked({{"Sec-Fetch-Site",site}}));
 assert(!blocked({{"Origin","http://admin.test:3311"}}));
 assert(!blocked({{"Referer","http://ADMIN.test:3311/main"}}));
 for (const char* origin : {"http://admin.test", "https://admin.test:3311",
  "http://evil.test:3311", "null", "http://admin.test:3311.evil",
  "http://admin.test:68847", "http://u@admin.test:3311", "http://admin.test:3311/",
  "http://admin.test:3311?x", "http://admin.test:3311\\evil"}) {
  assert(blocked({{"Origin",origin}}));
  assert(blocked({{"Sec-Fetch-Site","same-origin"},{"Origin",origin}}));
 }
 assert(blocked({{"Origin","null"},{"Referer","http://admin.test:3311/main"}}));
 assert(blocked({{"Origin",std::string("http://admin.test:3311\0evil",27)}}));
 // Default ports are effective URL-parser ports, not socket listener ports.
 rq.sink->data.raw_url.port = 80;
 assert(!blocked({{"Origin","http://admin.test"}}));
 assert(!blocked({{"Origin","http://admin.test:80"}}));
 rq.sink->data.raw_url.port = 443;
 rq.sink->data.raw_url.flags = KGL_URL_ORIG_SSL;
 assert(!blocked({{"Origin","https://admin.test"}}));
 assert(!blocked({{"Origin","https://admin.test:443"}}));
 assert(blocked({{"Origin","http://admin.test:443"}}));
 rq.sink->data.raw_url.host = "[::1]";
 assert(!blocked({{"Origin","https://[::1]"}}));
 assert(blocked({{"Origin","https://[::1]:3311"}}));
 rq.sink->data.raw_url.port = 3311;
 assert(!blocked({{"Origin","https://[::1]:3311"}}));
 assert(blocked({{"Origin","https://[::1]:3311evil"}}));
 rq.sink->data.raw_url.path = "/";
 rq.sink->data.raw_url.param = "action=delete&cmd=shutdown";
 assert(!blocked({{"Sec-Fetch-Site","cross-site"}})); // inert entry incl. query
 rq.sink->data.meth = 2;
 assert(blocked({{"Sec-Fetch-Site","cross-site"}}));
 std::string matched;
 auto match = [&](const char* ip, std::vector<std::string> entries) {
  matched.clear(); return matchManageIP(ip,entries,matched);
 };
 assert(match("127.0.0.1",{"", "~127.0.0.1"}) && matched[0] == '~');
 assert(match("::1",{"~::1"}) && matched[0] == '~');
 assert(!match("127.0.0.10",{"~127.0.0.1"}));
 assert(!match("127.0.0.10",{"~127.0.0.10"}));
 assert(!match("10.0.0.1",{"~10.0.0.1"}));
 assert(!match("10.0.0.1",{"~*"}));
 assert(!match("::ffff:127.0.0.1",{"~::ffff:127.0.0.1"}));
 assert(match("10.0.0.1",{"10.0.0.1"}) && matched[0] != '~');
 assert(match("10.0.0.1",{"*"}) && matched == "*");
 // Exercise the actual login branch, not just the Host allowlist. Request
 // fixtures are inert; this does not claim socket/parser integration coverage.
 assert(!manage_passwordless_host(nullptr));
 for (const char* peer : {"127.0.0.1", "::1"}) {
  rq.sink->peer = peer; conf.admin_ips = {std::string("~") + peer};
  rq.headers.clear(); rq.auth = nullptr;
  for (const char* host : {"127.0.0.1", "::1", "localhost", "LOCALHOST"}) {
   rq.sink->data.raw_url.host = host;
   assert(checkManageLogin(&rq));
  }
  for (const char* host : {"evil.test", "admin.test", "localhost.evil.test",
   "localhost.", "127.0.0.1.evil.test", "127.1", "2130706433",
   "0x7f000001", "::ffff:127.0.0.1", "[::1]", "", "10.0.0.1"}) {
   rq.sink->data.raw_url.host = host;
   // Even same-origin metadata does not grant passwordless access.
   rq.headers = {{"Sec-Fetch-Site", "same-origin"}};
   assert(!checkManageLogin(&rq));
   Auth auth; rq.auth = &auth;
   assert(checkManageLogin(&rq)); // authenticated remote/proxy authority
   auth.valid = false; assert(!checkManageLogin(&rq));
   auth.valid = true; auth.session = false;
   assert(!checkManageLogin(&rq) && auth.stale_nonce);
   rq.auth = nullptr;
  }
  rq.sink->data.raw_url.host = nullptr;
  assert(!checkManageLogin(&rq));
 }
 // Ordinary source allowlisting never grants the passwordless shortcut.
 rq.sink->peer = "127.0.0.1"; rq.sink->data.raw_url.host = "localhost";
 for (const char* entry : {"127.0.0.1", "*"}) {
  conf.admin_ips = {entry}; assert(!checkManageLogin(&rq));
  Auth auth; rq.auth = &auth; assert(checkManageLogin(&rq)); rq.auth = nullptr;
 }
 std::cout << "management policy regression: PASS\n";
}
'''


def native_page_javascript(tmp):
    """Compile actual production stream expressions, then execute their HTML JS.

    Fixtures replace page data/dependencies, not HTML or JavaScript generators.
    This intentionally does not claim full-server or real-browser coverage.
    """
    files = ['src/KAccess.cpp', 'src/KTable.cpp', 'src/KAcserverManager.cpp',
             'src/KMultiAcserver.cpp', 'src/KBaseVirtualHost.cpp',
             'src/KVirtualHost.cpp', 'src/KVirtualHostManage.cpp',
             'src/KVirtualHostProcess.cpp', 'src/KHttpManage.cpp',
             'include/KContentType.h']
    fragments = []
    # A C++ statement lexer: semicolons in output strings are not delimiters.
    token = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|;|.', re.S)
    for file in files:
        source = (ROOT / file).read_text(encoding='utf-8')
        source = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
                        lambda m: '' if m.group().startswith(('//', '/*')) else m.group(), source)
        statements, start = [], 0
        for match in token.finditer(source):
            if match.group() == ';':
                raw = source[start:match.end()]
                start = match.end()
                stream = re.search(r'\bs\s*<<', raw)
                if stream:
                    statements.append(raw[stream.start():])
        for i, stmt in enumerate(statements):
            if 'javascript:' not in stmt and 'onClick=' not in stmt and 'onclick=' not in stmt:
                continue
            combined = stmt
            j = i + 1
            while '</a>' not in combined and j < min(len(statements), i + 3):
                combined += '\n' + statements[j]
                j += 1
            if "f.method='post'" in combined and '</a>' in combined:
                fragments.append((file, combined))
        if file == 'src/KAccess.cpp':
            a = source.index('s << "<script language=\'javascript\'>\\n";', source.index('void KAccess::add_chain_form('))
            b = source.index('s << "function addmodel(', a)
            fragments.append((file + ':model-functions', source[a:b] + 's << "</script>";'))
            a = source.index('s << "<script', source.index('KString KAccess::htmlAccess('))
            b = source.index('s << "<span>";', a)
            fragments.append((file + ':table-functions', source[a:b]))
        if file == 'src/KHttpManage.cpp':
            a = source.index('s << "<iframe name=\'reboot_target\'')
            b = source.index(';', source.index('</script>', a)) + 1
            fragments.append((file + ':reboot', source[a:b]))
        if file == 'src/KVirtualHostProcess.cpp':
            a = source.index('s << "<td><form method=\'post\'')
            b = source.index(';', source.index('</form>', a)) + 1
            fragments.append((file, source[a:b]))
    assert len(fragments) >= 24, len(fragments)
    helpers = extract(ROOT / 'include/KContentType.h', 'inline KString manage_url_component(')
    helpers += '\n' + extract(ROOT / 'include/KContentType.h', 'inline KString manage_js_string(')
    fixture = r'''
#include <sstream>
#include <string>
#include <iostream>
using KString = std::string;
// The admin forms escape configured values through this wrapper; the harness
// must model it faithfully or the fragments would not compile.
template<typename T> std::string html_escape_value(const T& v) {
	std::ostringstream raw;
	raw << v;
	const std::string in = raw.str();
	std::string out;
	for (std::size_t i = 0; i < in.size(); ++i) {
		switch (in[i]) {
		case '&': out += "&amp;"; break;
		case '<': out += "&lt;"; break;
		case '>': out += "&gt;"; break;
		case '"': out += "&quot;"; break;
		case '\'': out += "&#39;"; break;
		default: out += in[i]; break;
		}
	}
	return out;
}
struct KHtmlAttrValue {
	template<typename T> explicit KHtmlAttrValue(const T& v) : text(html_escape_value(v)) {}
	std::string text;
};
inline std::ostream& operator<<(std::ostream& o, const KHtmlAttrValue& v) { return o << v.text; }
std::string url_encode(const char* s) { return manage_url_component(s); }
'''.replace('std::string url_encode', helpers + '\nstd::string url_encode')
    special = "a'\"<&=#%+\\\n中文</script>"
    literal = json.dumps(special, ensure_ascii=False)
    fixture += '\nint main() {\n'
    fixture += 'KString name=' + literal + ', file=name, table_name=name, url="name="+manage_url_component(name), value=name, user=name;\n'
    fixture += 'const char* vh=name.c_str(); const char* ext=vh; int type=1,index=2,id=3,j=4,i=5,accessType=1; bool file_ext=true;\n'
    fixture += 'struct Obj { KString name; int index=2; int getProcessId(){return 123;} }; Obj obj; obj.name=name; Obj *m_a=&obj,*process=&obj;\n'
    fixture += 'struct VH {KString name;}; VH v;v.name=name;VH* vh_obj=&v;\n'
    fixture += 'std::pair<Obj,int> chain_file;chain_file.first.name=name; KString last_file=name; std::pair<KString,int> pair(name,0); auto it=&pair;\n'
    fixture += 'struct { KString disk_cache_dir2="cache"; } conf;\n'
    for n, (label, fragment) in enumerate(fragments):
        fragment = fragment.replace('vh->name', 'vh_obj->name')
        if label == 'src/KBaseVirtualHost.cpp':
            fragment = fragment.replace('(*it).first', '404')
        fragment = re.sub(r'(manage_js_string\()LANG_\w+', r'\1name', fragment)
        fragment = re.sub(r'LANG_\w+', '"label"', fragment)
        fragment = re.sub(r'klang\["[^"\n]+"\]', '"label"', fragment)
        fixture += '{ std::ostringstream s;\n' + fragment + '\nstd::cout << s.str() << "\\n<!--CASE-->\\n"; }\n'
    fixture += '}\n'
    cpp, exe = Path(tmp) / 'native.cpp', Path(tmp) / 'native.exe'
    cpp.write_text(fixture, encoding='utf-8')
    subprocess.run(['g++', '-std=c++11', str(cpp), '-o', str(exe)], check=True)
    pages = subprocess.check_output([str(exe)]).decode('utf-8').replace('\r\n', '\n').split('\n<!--CASE-->\n')[:-1]
    assert len(pages) == len(fragments), (len(pages), len(fragments))
    class Page(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.actions, self.scripts, self.forms, self.frames = [], [], [], []
            self.in_script = False
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'script': self.in_script = True
            if tag == 'form': self.forms.append(attrs)
            if tag == 'iframe': self.frames.append(attrs)
            for key, value in attrs.items():
                if key.lower() == 'onclick': self.actions.append(value)
                if key == 'href' and value.startswith('javascript:'): self.actions.append(value[11:])
        def handle_endtag(self, tag):
            if tag == 'script': self.in_script = False
        def handle_data(self, data):
            if self.in_script: self.scripts.append(data)
    cases = []
    for (label, _), page in zip(fragments, pages):
        parsed = Page(); parsed.feed(page)
        assert parsed.actions or parsed.scripts or parsed.forms, (label, page)
        cases.append(dict(label=label, actions=parsed.actions, scripts=parsed.scripts,
                          forms=parsed.forms, frames=parsed.frames))
    data = Path(tmp) / 'native.json'; data.write_text(json.dumps(cases, ensure_ascii=False), encoding='utf-8')
    runner = Path(tmp) / 'native.js'
    runner.write_text(r'''
const assert=require('assert'), vm=require('vm'), fs=require('fs');
const cases=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const special=JSON.parse(process.argv[3]); let executions=0;
for(const item of cases) {
 for(const yes of [false,true]) {
  const submitted=[], appended=[], ids={};
  const make=()=>({method:'get',target:'',submit(){assert(appended.includes(this)||Object.values(ids).includes(this));submitted.push(this)}});
  for(const f of item.forms) ids[f.id]=Object.assign(make(),f);
  const context={confirm:()=>yes,prompt:()=>yes?special:null, encodeURIComponent,
    document:{body:{appendChild(f){appended.push(f)}},createElement(t){assert.equal(t,'form');return make()},getElementById(id){return ids[id]}}};
  vm.createContext(context);
  for(const script of item.scripts) vm.runInContext(script,context);
  for(const action of item.actions) {try {new Function(action);vm.runInContext('(function(){'+action+'})()',context);} catch(e) {throw new Error(item.label+' '+JSON.stringify(action)+' '+e.stack)} executions++}
  for(const f of item.forms) if(!f.id) {const form=Object.assign(make(),f);appended.push(form);form.submit()}
  for(const fn of ['delmodel','downmodel','tableadd','tablerename']) if(typeof context[fn]==='function') {
   const before=submitted.length;context[fn](special,special);executions++;
   assert.equal(submitted.length-before, (!yes && fn!=='downmodel')?0:1,item.label+' '+fn);
  }
  if(!yes && (item.actions.some(x=>x.includes('confirm(')) || item.label.includes('table-functions')))
    assert.equal(submitted.length,0,item.label+' cancel');
  for(const form of submitted) {
   assert.equal(form.method,'post',item.label);
   const u=new URL(form.action,'http://admin.test/');
   for(const [key,value] of u.searchParams) if(['name','vh','table_name','file','ext','user','model','mark','name_from','name_to'].includes(key))
      assert.equal(value,special,item.label+' '+key);
   if(u.pathname==='/reboot') assert.equal(form.target,'_top');
   if(u.pathname==='/reboot_submit') assert(item.frames.some(f=>f.name===form.target));
  }
 }
}
console.log(`native management JavaScript regression: PASS (${cases.length} C++ fragments, ${executions} Node/DOM executions)`);
''', encoding='utf-8')
    subprocess.run(['node', str(runner), str(data), json.dumps(special, ensure_ascii=False)], check=True)


def main():
    work_source = (ROOT / 'src/work.cpp').read_text(encoding='utf-8')
    # Guard the GET / exception's essential assumption: root is dispatched to
    # the fixed static frameset before any management action handler, regardless
    # of query parameters. This is a source invariant, not an HTTP integration.
    dispatch = work_source[work_source.index('KGL_RESULT stageHttpManage('):]
    root_route = dispatch.index('strcmp(rq->sink->data.url->path, "/") == 0')
    static_route = dispatch.index('if (is_static) {', root_route)
    action_route = dispatch.index('rq->append_source(new KHttpManage)', static_route)
    assert '"/index.html"' in dispatch[root_route:static_route]
    assert 'is_static = true;' in dispatch[root_route:static_route]
    assert 'return fiber_http_start(rq);' in dispatch[static_route:action_route]
    policy = extract(ROOT / 'src/work.cpp', 'static bool is_cross_site_manage_request(')
    post_policy = extract(ROOT / 'src/work.cpp', 'static bool manage_action_requires_post(')
    # Check the compiled policy is actually enforced before native/WHM dispatch.
    gate = dispatch.index('manage_action_requires_post(rq->sink->data.url->path)')
    assert gate < static_route < action_route
    assert 'rq->sink->data.meth != METH_POST' in dispatch[gate:root_route]
    assert 'send_error2(rq, 405,' in dispatch[gate:root_route]
    html = (ROOT / 'src/KHttpManage.cpp').read_text(encoding='utf-8')
    assert "src='/reboot_submit" not in html
    assert "method='post' action='/reboot_submit' target='reboot_target'" in html
    for path in ('/clean_all_cache', '/scan_disk_cache.km', '/flush_disk_cache.km',
                 '/format_disk_cache_dir.km', '/reload_config'):
        assert "f.method='post';f.action='" + path + "'" in html
        assert "window.location='" + path + "'" not in html
    command_policy = extract(ROOT / 'src/KHttpManage.cpp', 'static bool manage_command_requires_post(')
    command = extract(ROOT / 'src/KHttpManage.cpp', 'bool KHttpManage::runCommand(')
    assert command.index('manage_command_requires_post(cmd)') < command.index('cmd == "flush_log"')
    start = extract(ROOT / 'src/KHttpManage.cpp', 'bool KHttpManage::start(bool& hit)')
    assert start.index('urlValue.parse(postData)') < start.index('parseUrl(rq->sink->data.url->param)')
    assert start.index('urlValue.parse(postData)') < start.index('return runCommand()')
    assert 'postData && rq->sink->data.meth == METH_POST' in start
    # Production URL values use emplace, so parsing body first is essential.
    put = extract(ROOT / 'src/KUrlValue.cpp', 'void KUrlValue::put(')
    assert 'attribute.emplace(name, value)' in put
    assert "f.method='post';f.action='/deletelisten?file=" in html
    assert "window.location='/deletelisten" not in html
    assert "action='/changelang' method='post'" in html
    assert "action='/newlisten?action=" in html
    assert "&file=\" << file << \"' method='post'>" in html
    assert 'out->f->error(out->ctx, 405,' in command
    # Generated native page links must not retain a destructive GET. Local
    # script-built forms are intentional where a surrounding form forbids nesting.
    page_routes = {
        'src/KAccess.cpp': ('tableadd', 'tablerename', 'delmodel', 'downmodel'),
        'src/KTable.cpp': ('tabledel', 'tableempty', 'delchain', 'addchain', 'downchain'),
        'src/KAcserverManager.cpp': ('delapi', 'delcmd', 'acserverdelete'),
        'src/KMultiAcserver.cpp': ('del_macserver', 'macserver_node'),
        'src/KBaseVirtualHost.cpp': ('vhbase',),
        'src/KVirtualHost.cpp': ('vhbase',),
        'src/KVirtualHostManage.cpp': ('vhbase',),
        'include/KContentType.h': ('vhbase',),
    }
    import re
    for file, routes in page_routes.items():
        page = (ROOT / file).read_text(encoding='utf-8')
        active = '\n'.join(line for line in page.splitlines() if not line.lstrip().startswith('//'))
        assert "f.method='post';f.action=" in active, file
        assert 'document.body.appendChild(f);f.submit();' in active, file
        assert active.count("f.method='post'") == active.count('document.body.appendChild(f);f.submit();'), file
        for route in routes:
            assert not re.search(r"window\.location\s*=\s*'/?" + route + r"\?", active), (file, route)
            assert not re.search(r"href='/?" + route + r"\?", active), (file, route)
    process_page = (ROOT / 'src/KVirtualHostProcess.cpp').read_text(encoding='utf-8')
    assert "<form method='post' action='/process_kill?" in process_page
    assert "href='/process_kill" not in process_page
    match = extract(ROOT / 'src/KHttpManage.cpp', 'bool matchManageIP(')
    passwordless_host = extract(ROOT / 'src/KHttpManage.cpp', 'static bool manage_passwordless_host(')
    # checkManageLogin consults the Host allowlist, so the fragment needs it.
    host_allowed = extract(ROOT / 'src/KHttpManage.cpp', 'static bool manage_host_allowed(')
    login = extract(ROOT / 'src/KHttpManage.cpp', 'bool checkManageLogin(')
    with tempfile.TemporaryDirectory(prefix='kangle-manage-policy-') as tmp:
        src = Path(tmp) / 'policy.cpp'
        exe = Path(tmp) / 'policy.exe'
        src.write_text(PRELUDE + policy + '\n' + post_policy + '\n' + command_policy + '\n' + put + '\n' + match + '\n' + passwordless_host + '\n' + host_allowed + '\n' + login + '\n' + TESTS, encoding='utf-8')
        subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror', str(src), '-o', str(exe)], check=True)
        subprocess.run([str(exe)], check=True)
        native_page_javascript(tmp)


if __name__ == '__main__':
    main()
