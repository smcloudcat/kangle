#!/usr/bin/env python3
"""Compile actual upstream read loops against deterministic protocol doubles.

No khttpd checkout/server binary is needed. This exercises control flow and EOF
policy, not the external HTTP/chunk parser or live cache implementation.
Run: python test/upstream_read_regression.py [g++]
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile

root = pathlib.Path(__file__).resolve().parents[1]
source = (root / 'src/KAsyncFetchObject.cpp').read_text(encoding='utf-8')

def method(name, next_name):
    start = source.index('KGL_RESULT KAsyncFetchObject::' + name)
    end = source.index('KGL_RESULT KAsyncFetchObject::' + next_name, start)
    return source[start:end]

header_loop = method('ReadHeader(', 'ProcessPost(')
body_loop = method('ReadBody(', 'ReadHeader(')
assert 'return ReadHeader(rq, post_fiber)' not in source

stub = r'''
#include <cassert>
#include <cstring>
#include <cstdlib>
#include <string>
#include <vector>
#include <iostream>
using KGL_RESULT = int;
constexpr int KGL_OK=0, KGL_END=1, KGL_EDATA_FORMAT=-2, KGL_ESOCKET_BROKEN=-3,
 KGL_ENOT_SUPPORT=-4, KGL_EUNKNOW=-5;
constexpr int RQ_CONNECTION_UPGRADE=1, RQ_HAVE_EXPECT=2, RQ_UPSTREAM_ERROR=4,
 RF_NO_BUFFER=8, METH_HEAD=1, MAX_HTTP_HEAD_SIZE=65536, Proto_http=1, Proto_spdy=2;
#define KBIT_TEST(a,b) ((a)&(b))
#define KBIT_SET(a,b) ((a)|=(b))
using kfiber = int;
using hlen_t = int;
struct KHttpHeader { KHttpHeader* next; char* buf; int val_offset,val_len; };
struct kgl_str_t { const char* data; int len; };
void kgl_get_header_name(KHttpHeader*,kgl_str_t*) { assert(false); }
struct Buffer { char* buf=nullptr; int used=0; };
void ks_write_success(Buffer* b,int n) { b->used+=n; }
void ks_save_point(Buffer* b,char* p) {
 int n=b->used-int(p-b->buf); memmove(b->buf,p,n); b->used=n;
}
enum Parse {kgl_parse_finished,kgl_parse_continue,kgl_parse_want_read,kgl_parse_error};
struct KHttpRequest {
 struct { int flags=0,meth=0; } data;
 struct Sink { decltype(KHttpRequest::data) data; } sink_obj;
 Sink* sink=&sink_obj;
 struct { int filter_flags=0,upstream_expected_done=0; } ctx;
 void readhup() {}
};
struct Output {
 struct Func { int (*write_trailer)(void*,const char*,int,const char*,int); };
 Func* f=nullptr; void* ctx=nullptr;
};
int flush(void*) { return KGL_OK; }
struct Body { struct Func { int (*flush)(void*); } *f; void* ctx=nullptr; };
bool is_dechunk_body_end(Body* b) { return *static_cast<bool*>(b->ctx); }
bool tls_eof_without_notify(void*) { return false; }
struct Client {
 std::vector<std::string> packets; size_t index=0; int reads=0;
 bool multi=false; int structured=0;
 int read_header() { return KGL_ENOT_SUPPORT; }
 int read(char* p,int) { ++reads; if(index==packets.size()) return 0;
  auto s=packets[index++]; memcpy(p,s.data(),s.size()); return int(s.size()); }
 bool IsMultiStream() { return multi; }
 void set_no_delay(bool) {}
 void* get_connection() { return nullptr; }
 KHttpHeader* get_trailer() { return nullptr; }
};
struct KAsyncFetchObject {
 Client* client; Buffer us_buffer; Body body{}; Output* out=nullptr;
 struct { int header_len; } parser{};
 struct { bool is_interim_response=false,is_100_continue=false,no_body=false,
  upstream_is_chunk=false,has_content_length=false;
  int proto=Proto_http, keep_alive_time_out=0; long long response_remaining=0; } pop_header;
 int interims=0,finals=0,inits=0,post_packets=0; bool bodyless_stop=false;
 char storage[131072]{};
 void InitUpstreamBuffer() { ++inits; us_buffer.buf=storage; us_buffer.used=0; }
 void* getUpstreamBuffer(int* len) { *len=int(sizeof(storage))-us_buffer.used; return storage+us_buffer.used; }
 Parse parse_unknow_header(KHttpRequest*,char** p,char* end) {
  if(end-*p>=3 && memcmp(*p,"AJP",3)==0) { *p+=3; return kgl_parse_want_read; }
  char* line=nullptr;
  for(char* q=*p;q+3<end;++q) if(memcmp(q,"\r\n\r\n",4)==0) {line=q;break;}
  if(!line) { parser.header_len=int(end-*p); return kgl_parse_continue; }
  std::string block(*p,line); *p=line+4;
  pop_header.is_interim_response=block.find("103")!=std::string::npos || block.find("100")!=std::string::npos;
  pop_header.is_100_continue=block.find("100")!=std::string::npos;
  return kgl_parse_finished;
 }
 int on_read_head_success(KHttpRequest*,kfiber**) {
  if(pop_header.is_interim_response) {
   if(++interims>8) return KGL_EDATA_FORMAT;
   pop_header.is_interim_response=pop_header.is_100_continue=false; return KGL_OK;
  }
  ++finals; return KGL_OK;
 }
 int SendPost(KHttpRequest*) { ++post_packets; return KGL_OK; }
 int ParseBody(KHttpRequest*) { us_buffer.used=0; return KGL_OK; }
 bool checkContinueReadBody(KHttpRequest*) { return !bodyless_stop; }
 void expectDone(KHttpRequest* r) { r->ctx.upstream_expected_done=1; }
 KGL_RESULT ReadHeader(KHttpRequest*,kfiber**);
 KGL_RESULT ReadBody(KHttpRequest*);
};
'''
tests = r'''
int main() {
 const std::string hint="HTTP/1.1 103 Early Hints\r\n\r\n";
 const std::string final="HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n";
 auto headers=[&](std::vector<std::string> packets,int expected,int hints,std::string suffix) {
  Client c; c.packets=packets; KAsyncFetchObject f; f.client=&c;
  KHttpRequest r; kfiber* post=nullptr;
  assert(f.ReadHeader(&r,&post)==expected); assert(f.interims==hints);
  assert(f.inits==1); if(expected==KGL_OK) {
   assert(f.finals==1); assert(std::string(f.us_buffer.buf,f.us_buffer.used)==suffix);
  }
 };
 headers({hint+hint+final+"ok"},KGL_OK,2,"ok");
 headers({hint+final.substr(0,10),final.substr(10)+"ok"},KGL_OK,1,"ok");
 headers({hint.substr(0,8),hint.substr(8)+final+"ok"},KGL_OK,1,"ok");
 headers({hint},KGL_EDATA_FORMAT,1,"");
 std::string many; for(int i=0;i<8;++i) many+=hint;
 headers({many+final+"ok"},KGL_OK,8,"ok");
 headers({many+hint+final+"ok"},KGL_EDATA_FORMAT,9,"");
 headers({"HTTP/1.1 100 Continue\r\n\r\n"+hint+final+"ok"},KGL_OK,2,"ok");
 headers({final.substr(0,28), final.substr(28)+"ok"},KGL_OK,0,"ok");
 {
  Client c; c.packets={"AJP",final+"ok"}; KAsyncFetchObject f; f.client=&c;
  KHttpRequest r; kfiber* post=nullptr;
  assert(f.ReadHeader(&r,&post)==KGL_OK); assert(f.post_packets==1);
  assert(f.finals==1 && c.reads==2);
 }
 auto eof=[&](bool length,long long remaining,bool chunk,bool ended,int method,bool no_body,bool upgrade,int expected) {
  Client c; KAsyncFetchObject f; f.client=&c; f.InitUpstreamBuffer();
  KHttpRequest r; r.sink->data.meth=method; r.sink->data.flags=upgrade?RQ_CONNECTION_UPGRADE:0;
  f.pop_header.has_content_length=length; f.pop_header.response_remaining=remaining;
  f.pop_header.upstream_is_chunk=chunk; f.pop_header.no_body=no_body;
  f.body.ctx=&ended;
  assert(f.ReadBody(&r)==expected);
  assert(r.ctx.upstream_expected_done==(expected==KGL_OK));
  if(expected!=KGL_OK) { assert(f.pop_header.keep_alive_time_out==-1); assert(r.sink->data.flags&RQ_UPSTREAM_ERROR); }
 };
 eof(true,3,false,false,0,false,false,KGL_EDATA_FORMAT);
 eof(true,0,false,false,0,false,false,KGL_OK);
 eof(false,0,true,false,0,false,false,KGL_EDATA_FORMAT);
 eof(false,0,true,true,0,false,false,KGL_OK);
 eof(false,0,false,false,0,false,false,KGL_OK); // close-delimited
 eof(true,100,false,false,METH_HEAD,false,false,KGL_OK);
 eof(true,100,true,false,0,true,false,KGL_OK); // 204/304
 eof(true,100,true,false,0,false,true,KGL_OK); // upgraded tunnel
 std::cout<<"upstream read-loop regressions passed (9 header, 8 EOF cases)\n";
}
'''
compiler = sys.argv[1] if len(sys.argv) > 1 else shutil.which('g++')
if not compiler:
    raise SystemExit('g++ is required')
with tempfile.TemporaryDirectory(prefix='kangle-upstream-test-') as tmp:
    cpp = pathlib.Path(tmp) / 'upstream.cpp'
    exe = pathlib.Path(tmp) / ('upstream.exe' if sys.platform == 'win32' else 'upstream')
    cpp.write_text(stub + header_loop + body_loop + tests, encoding='utf-8')
    subprocess.run([compiler, '-std=c++11', '-Wall', '-Wextra', '-pedantic', str(cpp), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
