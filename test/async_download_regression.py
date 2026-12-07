#!/usr/bin/env python3
"""Compile real download completion/status/callback functions with adapters.

Run: python test/async_download_regression.py
The HTTP/fiber scheduler and stream are adapters, not an end-to-end server
check. Production async_download_body_hook, kgl_async_download and async_download
are extracted verbatim; rename/MoveFileEx and unlink are real OS operations.
Windows deny-delete sharing forces failure after a complete successful write.
"""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / "src/KSimulateRequest.cpp").read_text(encoding="utf-8")


def function(name):
    start = source.index(name)
    brace = source.index("{", start)
    depth, end = 1, brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


code = r'''
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string>
#include <sstream>
#include <fstream>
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
struct KWStream {
    FILE* fp;
    explicit KWStream(const char* name): fp(fopen(name, "wb")) { assert(fp); }
    virtual ~KWStream() { if (fp) fclose(fp); }
    int write_all(const char* data, int len) { return fwrite(data,1,len,fp)==size_t(len) ? KGL_OK : STREAM_WRITE_FAILED; }
    int write_end(int result) { assert(fclose(fp)==0); fp=nullptr; return result; }
};
'''
start = source.index("typedef struct {", source.index("KSimulateSink::~KSimulateSink"))
code += source[start:source.index("int WINAPI async_download_header_finish", start)]
code += function("int WINAPI async_download_body_hook(")
code += r'''
struct KHttpHeader {};
struct kfiber {};
using result_callback = int (*)(void*, void*, int);
struct kgl_async_http {
    void* arg; char* url; const char* meth; int post_len, flags;
    KHttpHeader* rh;
    int (*header)(void*, const char*, int, const char*, int);
    int (*header_finish)(void*, unsigned short, long long);
    int (*body)(void*, const char*, int);
    void* post;
};
int async_download_header_hook(void*, const char*, int, const char*, int) {return 0;}
int async_download_header_finish(void*, unsigned short, long long) {return 0;}
bool kfiber_is_main() { return false; }
char* make_http_time(time_t, char* buf, size_t) { buf[0]=0; return buf; }
KHttpHeader* new_http_header(const char*, int, const char*, int) {return new KHttpHeader;}
void xfree_header(KHttpHeader* h) {delete h;}
int response_code = 200, completion = 1;
std::string temporary;
int kgl_simuate_http_request(kgl_async_http* ctx, kfiber** fiber) {
    auto dw = static_cast<async_download_worker*>(ctx->arg);
    dw->code = response_code;
    temporary = dw->save_file + ASYNC_DOWNLOAD_TMP_EXT;
    dw->st = new KWStream(temporary.c_str());
    assert(ctx->body(ctx->arg, "new data", 8)==0);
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
    { std::ofstream f("download.dat", std::ios::binary); f << "old data"; }
#ifdef _WIN32
    HANDLE lock = CreateFileA("download.dat", GENERIC_READ, FILE_SHARE_READ|FILE_SHARE_WRITE,
                              nullptr, OPEN_EXISTING, 0, nullptr);
    assert(lock!=INVALID_HANDLE_VALUE);
    for (int code : {200,206}) {
        response_code=code; expected_status=code+2000; expected_bytes="old data";
        download(); // real MoveFileExA rejects replacement; no mock/fault hook
    }
    assert(CloseHandle(lock));
    puts("PASS: OS-rejected 200/206 publication preserves bytes, cleans tmp and callbacks receive +2000");
#else
    puts("SKIP: deny-delete sharing requires Windows");
#endif
    response_code=200; completion=0; expected_status=1200; expected_bytes="old data";
    download();
    completion=1; expected_status=200; expected_bytes="new data";
    download();
    assert(unlink("download.dat")==0);
    puts("PASS: incomplete download +1000 and successful publication callback controls");
}
'''
with tempfile.TemporaryDirectory(prefix="kangle-download-") as temp:
    cpp = Path(temp) / "download.cpp"
    exe = Path(temp) / ("download.exe" if os.name == "nt" else "download")
    cpp.write_text(code, encoding="utf-8")
    subprocess.run([os.environ.get("CXX", "g++"), "-std=c++11", "-Wall", "-Wextra",
                    str(cpp), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], cwd=temp, check=True)
