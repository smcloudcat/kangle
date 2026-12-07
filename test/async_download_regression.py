#!/usr/bin/env python3
"""Compile real download completion/status/callback functions with adapters.

Run: python test/async_download_regression.py
The HTTP/fiber scheduler and gzip decoder are adapters, not an end-to-end
server check. Production header/body hooks, KFileStream, KWStream::write_all,
kgl_async_download and async_download are extracted verbatim; handle writes/closes and
rename/MoveFileEx/unlink are real OS operations (mtime is an adapter).
Windows deny-delete sharing forces failure after a complete successful write.
Write/close failures use explicit adapter injection; close still releases the
real OS handle, and this does not exercise delayed filesystem close failures.
"""
from pathlib import Path
import os
import subprocess
import tempfile
import sys

if sys.flags.optimize:
    raise SystemExit('async_download_regression requires assertions; do not use -O/PYTHONOPTIMIZE')

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / "src/KSimulateRequest.cpp").read_text(encoding="utf-8")


def function(name, text=source):
    start = text.index(name)
    brace = text.index("{", start)
    depth, end = 1, brace + 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[start:end]


code = r'''
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <sstream>
#include <fstream>
#include "KBootstrapCredentials.h"
bool rng_failed=false, write_failed=false, close_failed=false;
int write_mode=0, write_calls=0; // 1: zero, 2: partial then failure
namespace download_test {
bool random_bytes(unsigned char* out, size_t size) {
    return !rng_failed && kbootstrap::random_bytes(out,size);
}
}
#define kbootstrap download_test
#include <fcntl.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <windows.h>
#include <io.h>
#else
#include <unistd.h>
#define WINAPI
#endif
#define ASYNC_DOWNLOAD_TMP_EXT ".tmp"
#define KGL_OK 0
#define KGL_EIO 2
#define STREAM_WRITE_FAILED 1
#define KF_SIMULATE_GZIP 1
#define _KS(s) s, int(sizeof(s)-1)
using KGL_RESULT = int;
using KString = std::string;
struct KStringBuf {
    std::string value;
    template<class T> KStringBuf& operator<<(const T& s) {
        std::ostringstream out; out << s; value += out.str(); return *this;
    }
    const char* c_str() const { return value.c_str(); }
};
#define STATUS_OK 200
#define STREAM_WRITE_SUCCESS 0
using FILE_HANDLE =
#ifdef _WIN32
HANDLE;
bool kflike(HANDLE h) { return h!=INVALID_HANDLE_VALUE; }
bool kfutime(HANDLE, time_t) { return true; }
#else
int;
bool kflike(int h) { return h>=0; }
bool kfutime(int, time_t) { return true; }
#endif
struct KFile {
    FILE_HANDLE handle;
    bool is_open=false;
    bool opened() {return is_open;}
    ~KFile() {close();}
    bool open(const char*, int) {assert(false); return false;}
    void setHandle(FILE_HANDLE h) {handle=h; is_open=true;}
    FILE_HANDLE getHandle() {return handle;}
    FILE_HANDLE stealHandle() {is_open=false; return handle;}
    int write(const char* b, int n) {
        ++write_calls;
        if (write_failed || (write_mode==2 && write_calls>1)) return -1;
        if (write_mode==1) return 0;
        if (write_mode==2 && n>3) n=3;
#ifdef _WIN32
        DWORD written=0; return WriteFile(handle,b,n,&written,nullptr) ? int(written) : -1;
#else
        return ::write(handle,b,n);
#endif
    }
    void close() {if (!is_open) return;
#ifdef _WIN32
        assert(CloseHandle(handle));
#else
        assert(::close(handle)==0);
#endif
        is_open=false;
    }
};
#ifdef _WIN32
bool kfclose(HANDLE h) {bool ok=CloseHandle(h)!=FALSE; return ok && !close_failed;}
#else
int kfclose(int h) {int result=::close(h); return close_failed ? -1 : result;}
#endif
using fileModel=int;
const int fileWrite=0;
struct KWStream {
    virtual ~KWStream() {}
    virtual int write(const char*, int)=0;
    virtual int write_end(int result)=0;
    int write_all(const char* b, int n);
};
'''
stream_source = (ROOT / "khttpd/src/KStream.cpp").read_text(encoding="utf-8")
code += function("KGL_RESULT KWStream::write_all(const char *buf, int len)", stream_source)
code += r'''
struct KGzipDecompress : KWStream {
    bool failed;
    KWStream* owner;
    KGzipDecompress(bool, KWStream* stream, bool): failed(true), owner(stream) {}
    ~KGzipDecompress() {delete owner;}
    int write(const char* b, int n) override {return owner->write(b,n);}
    int write_end(int n) override {owner->write_end(n); return failed ? STREAM_WRITE_FAILED : n;}
};
'''
stream = (ROOT / "include/KFileStream.h").read_text(encoding="utf-8")
code += stream[stream.index("class KFileStream"):stream.index("class KAsyncFileStream")]
start = source.index("typedef struct {", source.index("KSimulateSink::~KSimulateSink"))
code += source[start:source.index("int WINAPI async_download_header_finish", start)]
code += function("int WINAPI async_download_header_finish(")
code += function("int WINAPI async_download_body_hook(")
code += r'''
struct KHttpHeader {};
struct kfiber {};
using result_callback = int (*)(void*, void*, int);
struct kgl_async_http {
    void* arg; char* url; const char* meth; int post_len, flags;
    KHttpHeader* rh;
    int (*header)(void*, const char*, int, const char*, int);
    int (*header_finish)(void*, uint16_t, int64_t);
    int (*body)(void*, const char*, int);
    void* post;
};
int async_download_header_hook(void*, const char*, int, const char*, int) {return 0;}
bool kfiber_is_main() { return false; }
char* make_http_time(time_t, char* buf, size_t) { buf[0]=0; return buf; }
KHttpHeader* new_http_header(const char*, int, const char*, int) {return new KHttpHeader;}
void xfree_header(KHttpHeader* h) {delete h;}
int response_code = 200, completion = 1;
bool decode_failed=false;
std::string temporary;
int kgl_simuate_http_request(kgl_async_http* ctx, kfiber** fiber) {
    auto dw = static_cast<async_download_worker*>(ctx->arg);
    dw->gzip=decode_failed;
    int header_result=ctx->header_finish(ctx->arg, response_code, 8);
    temporary=dw->temporary_file;
    if (rng_failed) {
        assert(header_result==1 && !dw->st && temporary.empty());
        // Even zero-length/otherwise successful completion cannot mask a
        // header-stage RNG failure; production must set the error itself.
        assert(ctx->body(ctx->arg,nullptr,1)==0);
        *fiber=nullptr;
        return 0;
    }
    assert(header_result==0);
    temporary = dw->temporary_file;
    int body_result=ctx->body(ctx->arg, "new data", 8);
    assert(body_result==((write_failed || write_mode) && response_code==200 ? 1 : 0));
    assert(ctx->body(ctx->arg, nullptr, completion)==0);
    *fiber = nullptr;
    return 0;
}
void kfiber_join(kfiber*, int* result) {*result=0;}
'''
code += function("int kgl_async_download(") + "\n"
code += function("void async_download(") + "\n"
code += r'''
std::string read_file(const char* path) {
    std::ifstream f(path, std::ios::binary);
    return std::string(std::istreambuf_iterator<char>(f), {});
}
int callback_count = 0, expected_status = 0;
std::string expected_bytes;
int callback(void* opaque, void* arg, int status) {
    assert(opaque==nullptr && arg==reinterpret_cast<void*>(123));
    assert(status==expected_status);
    assert(read_file("download.dat")==expected_bytes);
    struct stat st;
    assert(stat(temporary.c_str(), &st)!=0); // cleanup precedes the callback
    ++callback_count;
    return 0;
}
void download() {
    int previous = callback_count;
    async_download("http://adapter.invalid/", "download.dat", callback, reinterpret_cast<void*>(123));
    assert(callback_count==previous+1);
}
int main() {
    // Overlap two production workers through their header/body callbacks.
    // Aborting one must not unlink or truncate the other's private staging.
    async_download_worker a{}, b{};
    a.save_file=b.save_file="download.dat";
    assert(async_download_header_finish(&a,200,8)==0);
    assert(async_download_header_finish(&b,200,8)==0);
    assert(a.temporary_file!=b.temporary_file);
    assert(async_download_body_hook(&a,"first",5)==0);
    assert(async_download_body_hook(&b,"second",6)==0);
    assert(async_download_body_hook(&a,nullptr,0)==0);
    struct stat stage;
    assert(stat(b.temporary_file.c_str(), &stage)==0);
    assert(async_download_body_hook(&b,nullptr,1)==0);
    assert(read_file("download.dat")=="second");
    assert(stat(a.temporary_file.c_str(), &stage)!=0);
    assert(stat(b.temporary_file.c_str(), &stage)!=0);
    async_download_worker c{}, d{};
    c.save_file=d.save_file="download.dat";
    assert(async_download_header_finish(&c,200,8)==0);
    assert(async_download_header_finish(&d,200,8)==0);
    assert(async_download_body_hook(&c,"winner1",7)==0);
    assert(async_download_body_hook(&d,"winner2",7)==0);
    assert(async_download_body_hook(&c,nullptr,1)==0);
    assert(read_file("download.dat")=="winner1");
    assert(async_download_body_hook(&d,nullptr,1)==0);
    assert(read_file("download.dat")=="winner2");
    // An existing staging pathname cannot be truncated by exclusive open.
    { std::ofstream f("occupied.tmp"); f << "untouched"; }
    { KFileStream stream; assert(!stream.open_exclusive("occupied.tmp")); }
    assert(read_file("occupied.tmp")=="untouched");
    assert(unlink("occupied.tmp")==0);
    { KFileStream stream;
      assert(stream.open_exclusive("owner.tmp"));
      assert(!stream.open_exclusive("leak.tmp"));
      assert(stream.write("owned",5)==5);
      assert(stream.write_end(KGL_OK)==KGL_OK);
    }
    assert(read_file("owner.tmp")=="owned");
    assert(stat("leak.tmp",&stage)!=0);
    assert(unlink("owner.tmp")==0);
    async_download_worker rejected{};
    rejected.save_file="missing-parent/download.dat";
    assert(async_download_header_finish(&rejected,200,8)==1);
    assert(!rejected.st && rejected.temporary_file.empty());
    assert(async_download_body_hook(&rejected,nullptr,1)==0);
    assert(rejected.code==1200);
    assert(read_file("download.dat")=="winner2");
#ifdef _WIN32
    if (CreateSymbolicLinkA("link.tmp","download.dat",0x2)) {
        KFileStream stream;
        assert(!stream.open_exclusive("link.tmp"));
        assert(read_file("download.dat")=="winner2");
        assert(DeleteFileA("link.tmp"));
        puts("PASS: existing symlink is not followed or overwritten");
    } else puts("SKIP: Windows symlink creation unavailable");
#else
    assert(symlink("download.dat","link.tmp")==0);
    {KFileStream stream; assert(!stream.open_exclusive("link.tmp"));}
    assert(read_file("download.dat")=="winner2");
    assert(unlink("link.tmp")==0);
#endif
    puts("PASS: overlapping workers, existing handle and open failure preserve ownership");
    { std::ofstream f("download.dat", std::ios::binary); f << "old data"; }
#ifdef _WIN32
    HANDLE lock = CreateFileA("download.dat", GENERIC_READ, FILE_SHARE_READ|FILE_SHARE_WRITE,
                              nullptr, OPEN_EXISTING, 0, nullptr);
    assert(lock!=INVALID_HANDLE_VALUE);
    response_code=200; expected_status=2200; expected_bytes="old data";
    download(); // real MoveFileExA rejects replacement; no mock/fault hook
    assert(CloseHandle(lock));
    puts("PASS: OS-rejected 200 publication preserves bytes, cleans tmp and callbacks receive +2000");
#else
    puts("SKIP: deny-delete sharing requires Windows");
#endif
    // Deliver real response codes to the production header callback: no
    // partial, error, redirect or not-modified response may create a stage.
    for (int code : {201,204,206,301,302,304,400,404,500}) {
        response_code=code; expected_status=code; expected_bytes="old data";
        download();
        assert(temporary.empty());
    }
    response_code=200; completion=1; expected_status=1200; expected_bytes="old data";
    // The scheduler adapter deliberately supplies successful completion even
    // after a write failure: publication must not depend on caller behavior.
    write_failed=true; download(); write_failed=false;
    write_mode=1; write_calls=0; download(); assert(write_calls==1);
    write_mode=2; write_calls=0; download(); assert(write_calls==2);
    write_mode=0;
    close_failed=true; download(); close_failed=false;
    // A sink that swallows the failure passed to write_end cannot defeat the
    // worker's sticky status, even with explicit successful completion.
    struct SwallowingSink : KWStream {
        int ended=-1;
        int write(const char*,int) override {return 0;}
        int write_end(int result) override {ended=result; return KGL_OK;}
    };
    async_download_worker swallowed{};
    swallowed.save_file="download.dat";
    assert(async_download_header_finish(&swallowed,200,8)==0);
    assert(swallowed.st->write_end(KGL_OK)==KGL_OK);
    delete swallowed.st;
    swallowed.st=new SwallowingSink;
    assert(async_download_body_hook(&swallowed,"new data",8)==1);
    assert(swallowed.code==1200);
    assert(async_download_body_hook(&swallowed,nullptr,1)==0);
    assert(swallowed.code==1200 && read_file("download.dat")=="old data");
    assert(stat(swallowed.temporary_file.c_str(),&stage)!=0);
    { KFileStream stream; stream.last_modified=0;
      assert(stream.open_exclusive("aborted.tmp"));
      assert(stream.write_end(STREAM_WRITE_FAILED)==STREAM_WRITE_FAILED);
    }
    assert(unlink("aborted.tmp")==0);
    puts("PASS: non-200, zero/partial/error writes, swallowed end error, close failure and abort preserve old bytes");
    rng_failed=true; download(); rng_failed=false;
    decode_failed=true; download(); decode_failed=false;
    completion=0;
    download();
    completion=1; expected_status=200; expected_bytes="new data";
    download();
    assert(unlink("download.dat")==0);
    puts("PASS: RNG failure, decoder-failure adapter, incomplete +1000 and successful callback controls");
}
'''
with tempfile.TemporaryDirectory(prefix="kangle-download-") as temp:
    cpp = Path(temp) / "download.cpp"
    exe = Path(temp) / ("download.exe" if os.name == "nt" else "download")
    cpp.write_text(code, encoding="utf-8")
    subprocess.run([os.environ.get("CXX", "g++"), "-std=c++11", "-Wall", "-Wextra",
                    "-I", str(ROOT / "include"), str(cpp), "-o", str(exe)] +
                   (["-ladvapi32"] if os.name == "nt" else []), check=True, timeout=120)
    subprocess.run([str(exe)], cwd=temp, check=True, timeout=30)
