"""Offline SEC04/05: compile production dispatch/policy with inert core targets.
No full server/dependency build is implied. Run: python test/whm_request_regression.py
"""
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parents[1]
WHM = ROOT / 'module/whm'


def body(source, signature):
    start = source.index(signature)
    opening = source.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]


STUB = r'''
#include <cassert>
#include <cstring>
#include <cstdlib>
#include <cstdio>
#include <map>
#include <list>
#include <memory>
#include <sstream>
#include <string>
#include <vector>
#include <stack>
using namespace std;
using KString = string;
#define WHM_OK 0
#define WHM_FORBIDEN 403
#define WHM_CALL_NOT_FOUND 404
#define WHM_REDIRECT 302
#define WHM_CALL_FAILED 500
#define WHM_PARAM_ERROR 400
#define WHM_PACKAGE_ERROR 501
#define METH_POST 2
#define WHM_EVENT_CALL "call"
#define WHM_EVENT_BEFORE "before"
#define WHM_EVENT_AFTER "after"
#define PATH_SPLIT_CHAR '/'
struct KUrlValue {
 map<string,string> attribute;
 vector<pair<string,KUrlValue*>> subs;
 string get(const char* k) { return attribute[k]; }
 const char* getx(const char* k) const { auto i=attribute.find(k); return i==attribute.end()?nullptr:i->second.c_str(); }
 void put(const KString& k,const KString& v){attribute.emplace(k,v);}
 bool parse(char*,size_t);
};
struct KServiceProvider { char method=1; char getMethod(){return method;} const char* getFileName(){return "inert/core.whm";} };
struct KStringStream { string s; size_t size(){return s.size();} void clear(){s.clear();} char* steal(){auto p=strdup(s.c_str());s.clear();return p;} };
struct WhmContext { bool trusted=true; KUrlValue uv; KServiceProvider sp; KStringStream rd;
 KUrlValue* getUrlValue(){return &uv;} KServiceProvider* getProvider(){return &sp;}
 KStringStream* getRedirectCalls(){return &rd;} void setStatus(const char*){} };
static int effects=0;
class WhmExtend;
using whm_call_ptr=int (WhmExtend::*)(const char*,const char*,WhmContext*);
struct WhmExtend { virtual ~WhmExtend(){} virtual const char* getType(){return "url";}
 virtual whm_call_ptr parse_call(const KString&){return nullptr;}
 virtual bool requiresPost(whm_call_ptr,WhmContext*){return true;}
 virtual int call(const char*,const char*,WhmContext* ctx){ctx->rd.s="next:alias";return WHM_OK;} };
'''
TAIL = r'''
struct WhmUrl: WhmExtend { bool requiresPost(whm_call_ptr,WhmContext*){return false;} };
struct WhmExtendCall { WhmExtend* extend; KString callName; whm_call_ptr call_ptr=nullptr; bool force=false; int whmCall(const char*,WhmContext*); };
struct WhmCallMap { list<WhmExtendCall*> beforeEvents,afterEvents; WhmExtendCall* callable; int call(WhmContext*); };
static WhmExtendCall* redirect_target;
struct WhmPackage { int process(const char*,WhmContext* c){return redirect_target->whmCall(WHM_EVENT_CALL,c);} void release(){} };
struct Manager { WhmPackage p; WhmPackage* load(const char*,bool){return &p;} } packageManage;
static unique_ptr<char,decltype(&free)> getPath(const char*){return {strdup("inert"),free};}
struct kgl_auto_cstr { unique_ptr<char,decltype(&free)> p{nullptr,free}; void operator=(char* v){p.reset(v);} char* get(){return p.get();} };
'''


class WhmRequestTests(unittest.TestCase):
    def test_real_dispatch_and_core_policy(self):
        core = (WHM / 'WhmCore.h').read_text()
        parse = body(core, 'whm_call_ptr parse_call(').replace(' override', '')
        policy = body(core, 'bool requiresPost(').replace(' override', '')
        methods = sorted(set(re.findall(r'&WhmCore::(call_\w+)', core)))
        targets = '\n'.join('int %s(const char*,const char*,WhmContext*) { ++effects; return WHM_OK; }' % m for m in methods)
        klass = 'struct WhmCore: WhmExtend { const char* getType(){return "core";}\n' + parse + policy + targets + '};\n'
        dispatch = (WHM / 'WhmCallMap.cpp').read_text()
        service = (WHM / 'KWhmService.cpp').read_text()
        cases = r'''
int main(){
 WhmCore core; WhmContext ctx;
 vector<string> writes={"add_chain","edit_chain","del_chain","add_table","del_table","empty_table","edit_named_module","del_named_module","vh_action","reload","reload_vh","reload_all_vh","update_vh","del_vh","reload_vh_access","reboot","config_submit","change_admin_password","clean_cache","clean_all_cache","cache_prefetch","kill_process","report_ip","port_map","log_drill"};
 for(auto name:writes){
  WhmExtendCall c{&core,name}; int before=effects;
  for(char meth:{char(1),char(3),char(4),char(5)}){ctx.sp.method=meth;assert(c.whmCall("call",&ctx)==403);assert(effects==before);}
  ctx.sp.method=METH_POST;assert(c.whmCall("call",&ctx)==0);assert(effects==before+1);
 }
 for(auto name:{"info","config","list_vh","list_chain","get_chain","cache_info","check_ssl","connection","list_process"}){ctx.sp.method=1;WhmExtendCall c{&core,name};assert(c.whmCall("call",&ctx)==0);}
 for(auto name:{"get_load","stat_vh","black_list"}){ctx.sp.method=1;ctx.uv.attribute.clear();WhmExtendCall c{&core,name};assert(c.whmCall("call",&ctx)==0);ctx.uv.attribute[name==string("black_list")?"a":"reset"]=name==string("black_list")?"clear":"1";assert(c.whmCall("call",&ctx)==403);}
 ctx.uv.attribute.clear();ctx.sp.method=1;
 WhmExtendCall read{&core,"info"},write{&core,"reboot"};
 // Package aliases have no relevance: the resolved target is reboot.
 WhmCallMap map;map.callable=&write;assert(map.call(&ctx)==403);
 map.callable=&read;map.beforeEvents.push_back(&write);assert(map.call(&ctx)==403);
 map.beforeEvents.clear();map.afterEvents.push_back(&write);assert(map.call(&ctx)==403);
 WhmUrl url;WhmExtendCall redirect{&url,"read_alias"};redirect_target=&write;assert(redirect.whmCall("call",&ctx)==403);
 ctx.trusted=false;ctx.sp.method=METH_POST;int n=effects;assert(write.whmCall("call",&ctx)==403);assert(effects==n);
 for(auto key:{"password","passwd","admin_passwd","admin_password"}){KUrlValue query;query.attribute[key]="";assert(whm_has_query_password(query));}
 KUrlValue query,sub;sub.attribute["password"]="secret";query.subs.emplace_back("admin",&sub);assert(whm_has_query_password(query));
 assert(core.requiresPost(nullptr,&ctx));
 WhmExtend native;assert(native.requiresPost(nullptr,&ctx));
 ctx.trusted=true;ctx.sp.method=1;WhmExtendCall local{&native,"native"};assert(local.whmCall("call",&ctx)==403);
 for(auto text:{"pass%77ord=x", "password=&password=x", "begin_sub_form=admin&admin_passwd=x&end_sub_form=1"}){KUrlValue parsed;parse_text(parsed,text);assert(whm_has_query_password(parsed));}
 KUrlValue innocent;parse_text(innocent,"note=password%3Dx");assert(!whm_has_query_password(innocent));
 for(auto name:{"get_load","stat_vh","black_list"}){
  ctx.uv.attribute.clear();ctx.sp.method=1;ctx.trusted=true;
  const bool black=name==string("black_list");
  parse_text(ctx.uv,black?"a=check&a=clear":"reset=0&reset=1");
  parse_text(ctx.uv,black?"a=clear":"reset=1");
  WhmExtendCall c{&core,name};assert(c.whmCall("call",&ctx)==0);
  ctx.uv.attribute.clear();parse_text(ctx.uv,black?"a=clear&a=check":"reset=1&reset=0");
  parse_text(ctx.uv,black?"a=check":"reset=0");assert(c.whmCall("call",&ctx)==403);
 }
 puts("production WHM target policy, dispatch, events, redirect and password-query checks passed");
}
'''
        tokenizer = body((ROOT / 'src/KFileName.cpp').read_text(), 'char *my_strtok(')
        # URL decoding is an external khttpd dependency; use a small inert decoder
        # while executing the real KUrlValue parse/tokenizer implementations.
        decoder = r'''
void url_decode(char* p){char* out=p;while(*p){if(*p=='%' && p[1] && p[2]){char hex[3]={p[1],p[2],0};*out++=char(strtol(hex,nullptr,16));p+=3;}else{*out++=(*p=='+'?' ':*p);++p;}}*out=0;}
void parse_text(KUrlValue& uv,const char* text){auto p=strdup(text);assert(uv.parse(p,strlen(p)));free(p);}
'''
        parser = body((ROOT / 'src/KUrlValue.cpp').read_text(), 'bool KUrlValue::parse(char*')
        source = STUB + klass + TAIL + tokenizer + decoder + parser + body(dispatch, 'int WhmCallMap::call(') + body(dispatch, 'int WhmExtendCall::whmCall(') + body(service, 'static bool whm_has_query_password(') + cases
        compiler = shutil.which('g++') or shutil.which('clang++')
        self.assertIsNotNone(compiler)
        with tempfile.TemporaryDirectory(prefix='whm-request-') as tmp:
            cpp = pathlib.Path(tmp) / 'main.cpp'
            exe = pathlib.Path(tmp) / 'main.exe'
            cpp.write_text(source)
            subprocess.run([compiler, '-std=c++14', '-DENABLE_VH_FLOW', '-DENABLE_LOG_DRILL', str(cpp), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)

    def test_all_exported_targets_are_explicitly_classified(self):
        core = (WHM / 'WhmCore.h').read_text()
        policy = body(core, 'bool requiresPost(')
        reads = set(re.findall(r'&WhmCore::(call_\w+)', policy))
        writes = {'call_edit_chain', 'call_add_table', 'call_empty_table',
                  'call_del_chain', 'call_del_table', 'call_edit_named_module',
                  'call_del_named_module', 'call_vh_action', 'call_reload_vh',
                  'call_reload_vh_access', 'call_reload', 'call_reboot',
                  'call_config_submit', 'call_change_admin_password',
                  'call_clean_cache', 'call_clean_all_cache', 'call_cache_prefetch',
                  'call_kill_process', 'call_report_ip', 'call_port_map', 'call_log_drill'}
        targets = set(re.findall(r'&WhmCore::(call_\w+)', body(core, 'whm_call_ptr parse_call(')))
        self.assertEqual(targets, reads | writes, 'New core target needs an explicit security classification')
        base = body((WHM / 'WhmExtend.h').read_text(), 'virtual bool requiresPost(')
        self.assertIn('return true;', base)
        url = body((WHM / 'WhmUrl.h').read_text(), 'bool requiresPost(')
        self.assertIn('return false;', url)

    def test_request_source_and_frontend_scan(self):
        service = (WHM / 'KWhmService.cpp').read_text()
        self.assertLess(service.index('whm_has_query_password(*uv)'), service.index('httpPost.parse(uv)'))
        self.assertLess(service.index('provider->getMethod() != METH_POST'), service.index('httpPost.parse(uv)'))
        # Preserve documented existing query-first behavior; body cannot override routing.
        self.assertLess(service.index('uv->parse(provider->getQueryString())'), service.index('httpPost.parse(uv)'))
        self.assertIn('attribute.emplace(name, value)', (ROOT / 'src/KUrlValue.cpp').read_text())
        writes = {'reboot','vh_action','add_table','del_table','del_chain','config_submit','kill_process','edit_chain','edit_named_module','del_named_module'}
        count = 0
        for path in (ROOT / 'console/src').rglob('*.vue'):
            text = path.read_text(encoding='utf-8')
            for match in re.finditer(r'whm_get\(\s*[\'\"]([^\'\"]+)', text):
                self.assertNotIn(match[1], writes, str(path))
            for match in re.finditer(r'fetch\((.*?)(?:\.then|;)', text, re.S):
                request = match[1]
                if any(re.search(r'(?:whm_call=|[\'\"])' + name + r'(?:&|[\'\"])', request) for name in writes):
                    self.assertRegex(request, r'method:\s*[\'\"]POST[\'\"]', str(path))
                    count += 1
            self.assertNotRegex(text, r'(?:[?&]|URLSearchParams.*)(?:password|admin_passwd)=', str(path))
        self.assertGreaterEqual(count, 6)
        # Management policy is exposed by the real WHM config endpoint, and the
        # write path normalises it before the admin node is updated. The exact
        # statement shape lives in the real-server CSRF/allowlist regression;
        # here only the ordering that makes the check meaningful is asserted.
        core_source = (WHM / 'WhmCore.cpp').read_text()
        manage_source = (ROOT / 'src/KHttpManage.cpp').read_text()
        self.assertIn('sl->add("manage_host", hosts.str())', core_source)
        self.assertIn('sl->add("auth_type", KHttpAuth::buildType(conf.auth_type))', core_source)
        admin_update = manage_source.index('kconfig::update_settings_locked(6')
        validates_host = manage_source.index('parseManageHostList', manage_source.index('bool changeAdminPassword('))
        self.assertLess(validates_host, admin_update,
                        'manage_host must be validated before the admin node is written')
        # All exported core targets are represented by the real parse_call table.
        core = (WHM / 'WhmCore.h').read_text()
        for call in ET.parse(ROOT / 'webadmin/core.whm').getroot().findall('call'):
            self.assertIn('"' + call.get('call', call.get('name')) + '"', core)


if __name__ == '__main__':
    unittest.main(verbosity=2)
