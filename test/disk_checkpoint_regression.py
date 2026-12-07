"""Compile real checkpoint format/state/publication functions; native OS I/O.
Fault adapters only force write/flush/close/replace failures, releasing handles.
No server drain, cross-process ordering or power-loss durability claim.
"""
import pathlib
import subprocess
import sys
import tempfile

if sys.flags.optimize:
    raise SystemExit('checkpoint regression requires assertions; do not use -O')
ROOT = pathlib.Path(__file__).resolve().parents[1]
src = (ROOT / 'src/KDiskCache.cpp').read_text(encoding='utf-8')
hdr = (ROOT / 'include/KDiskCache.h').read_text(encoding='utf-8')
state = hdr[hdr.index('struct index_scan_state_file_t'):hdr.index('inline bool is_valide_dc_head_size')]
code = src[src.index('static const size_t scan_checkpoint_size'):src.index('int get_index_scan_progress()')]
init = src[src.index('void init_disk_cache(bool firstTime)'):src.index('void get_disk_base_dir(')]
assert init.count('initialize_index_scan_state();') == 2, 'both initialization branches must recover'
# Compile the production non-SQL initialization entry (SQL index opening is outside
# this harness); both branches call the exact same tested recovery helper.
code += '\nvoid load_cache_index() {}\nstruct { void start(void*, void (*)()) {} } m_thread;\n' + init
preamble = r'''
#define _CRT_RAND_S
#include <cstdlib>
#include <cstdio>
#include <cstring>
#include <string>
#include <stdint.h>
#include <limits.h>
#include <atomic>
#include <cassert>
#ifdef _WIN32
#include <windows.h>
#include "KBootstrapCredentials.h"
#else
#include <unistd.h>
#include <fcntl.h>
#include <sys/stat.h>
FILE* checked_fdopen(int fd,const char*mode){assert((fcntl(fd,F_GETFD)&FD_CLOEXEC)!=0);return fdopen(fd,mode);}
#define fdopen checked_fdopen
#endif
#define CACHE_DIR_MASK1 255
#define CACHE_DIR_MASK2 255
int fault=0;
#ifdef _WIN32
BOOL test_write(HANDLE h,LPCVOID p,DWORD n,LPDWORD w,LPOVERLAPPED o){if(fault==1){*w=0;return FALSE;}return WriteFile(h,p,n,w,o);}
BOOL test_flush(HANDLE h){return fault==2?FALSE:FlushFileBuffers(h);}
BOOL test_close(HANDLE h){BOOL ok=CloseHandle(h);return fault==3?FALSE:ok;}
BOOL test_move(LPCSTR a,LPCSTR b,DWORD flags){return fault==4?FALSE:MoveFileExA(a,b,flags);}
#define WriteFile test_write
#define FlushFileBuffers test_flush
#define CloseHandle test_close
#define MoveFileExA test_move
#else
size_t test_write(const void*p,size_t s,size_t n,FILE*f){return fault==1?0:fwrite(p,s,n,f);}
int test_flush(FILE*f){return fault==2?-1:fflush(f);}
int test_close(FILE*f){int ok=fclose(f);return fault==3?-1:ok;}
int test_move(const char*a,const char*b){return fault==4?-1:rename(a,b);}
#define fwrite test_write
#define fflush test_flush
#define fclose test_close
#define rename test_move
#endif
struct KStringBuf{std::string value;const char*c_str(){return value.c_str();}};
std::string checkpoint;
void get_index_scan_state_filename(KStringBuf&s){s.value=checkpoint;}
'''
main = r'''
std::string bytes(){FILE*f=fopen(checkpoint.c_str(),"rb");assert(f);char b[100];size_t n=fread(b,1,sizeof b,f);assert(fclose(f)==0);return std::string(b,n);}
void raw(const unsigned char*p,size_t n){FILE*f=fopen(checkpoint.c_str(),"wb");assert(f);assert(fwrite(p,1,n,f)==n);assert(fclose(f)==0);}
void reject(const unsigned char*p,size_t n){raw(p,n);index_scan_state.first_index=77;assert(!load_index_scan_state());assert(index_scan_state.first_index==77);}
int main(int argc,char**argv){assert(argc==2);checkpoint=argv[1];
 static_assert(sizeof(uint32_t)==4,"fixed-width format");
 // Real production init entry schedules scanning on missing and rejected files.
 init_disk_cache(true);assert(index_scan_state.need_index_progress==1&&index_scan_state.first_index==0&&index_scan_state.second_index==0);
 unsigned char legacy[24]{};
 for(size_t n: {size_t(20),size_t(24),size_t(5)}){raw(legacy,n);index_scan_state.first_index=99;index_scan_state.second_index=88;init_disk_cache(true);assert(index_scan_state.need_index_progress==1&&index_scan_state.first_index==0&&index_scan_state.second_index==0&&index_scan_state.last_scan_time==0);}
 index_scan_state_file_t s{7,8,1,1700000000};unsigned char p[37]{};
 assert(encode_scan_checkpoint(s,p));assert(scan_checkpoint_size==36);
 assert(memcmp(p,"KGLSCAN1",8)==0&&p[8]==1&&p[12]==7&&p[16]==8&&p[20]==1);
 raw(p,36);assert(load_index_scan_state());assert(index_scan_state.first_index==7&&index_scan_state.last_scan_time==1700000000);
 // All lengths including native legacy 20/24 and trailing bytes are rejected.
 for(size_t n=0;n<=37;++n)if(n!=36)reject(p,n);
 for(int field: {8,12,16,20,28}){unsigned char q[36];memcpy(q,p,36);scan_put32(q+field,0xffffffffu);scan_put32(q+32,scan_checksum(q));reject(q,36);}
 unsigned char q[36];memcpy(q,p,36);q[24]^=1;reject(q,36);
 s.first_index=-1;assert(!encode_scan_checkpoint(s,p));s.first_index=256;s.second_index=1;assert(!encode_scan_checkpoint(s,p));
 s.second_index=0;assert(encode_scan_checkpoint(s,p));raw(p,36);init_disk_cache(true);assert(index_scan_state.first_index==256&&index_scan_state.need_index_progress==1);
 s.need_index_progress=0;assert(encode_scan_checkpoint(s,p));raw(p,36);init_disk_cache(true);assert(index_scan_state.first_index==256&&index_scan_state.need_index_progress==0);s.need_index_progress=1;
 s.first_index=7;s.second_index=8;s.need_index_progress=2;assert(!encode_scan_checkpoint(s,p));s.need_index_progress=1;
 s.last_scan_time=-1;assert(!encode_scan_checkpoint(s,p));s.last_scan_time=253402300800LL;assert(!encode_scan_checkpoint(s,p));s.last_scan_time=1700000000;
 assert(encode_scan_checkpoint(s,p));raw(p,36);std::string old=bytes();
 index_scan_state.first_index=9;index_scan_state.second_index=10;index_scan_state.need_index_progress=1;index_scan_state.last_scan_time=1700000010;
 for(int f=1;f<=4;++f){fault=f;assert(!save_index_scan_state());fault=0;assert(bytes()==old);assert(load_index_scan_state());assert(index_scan_state.first_index==7);index_scan_state.first_index=9;}
#ifdef _WIN32
 // Real OS sharing violation rejects replace after a successful full write.
 HANDLE held=CreateFileA(checkpoint.c_str(),GENERIC_READ,FILE_SHARE_READ,NULL,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,NULL);
 assert(held!=INVALID_HANDLE_VALUE);assert(!save_index_scan_state());assert(bytes()==old);assert(CloseHandle(held));
#endif
 // A crash-left temporary file is never considered by load.
 std::string leftover=checkpoint+".orphan.tmp";FILE* orphan=fopen(leftover.c_str(),"wb");assert(orphan);assert(fwrite("short",1,5,orphan)==5);assert(fclose(orphan)==0);
 assert(load_index_scan_state());assert(index_scan_state.first_index==7);assert(remove(leftover.c_str())==0);index_scan_state.first_index=9;
 assert(save_index_scan_state());assert(bytes()!=old);index_scan_state.reset();assert(load_index_scan_state());assert(index_scan_state.first_index==9&&index_scan_state.need_index_progress==1);
 puts("PASS: fixed LE layout, legacy/damage/state rejection, four publication failures retain old checkpoint, normal recovery");
}
'''
# Keep adapters outside production source, so both native branches compile unchanged.
with tempfile.TemporaryDirectory(prefix='kangle-checkpoint-') as tmp:
    path = pathlib.Path(tmp)
    cpp = path / 'checkpoint.cpp'
    cpp.write_text(preamble + state + '\nindex_scan_state_t index_scan_state;\n' + code + main, encoding='utf-8')
    exe = path / 'checkpoint.exe'
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror', '-I', str(ROOT / 'include'), str(cpp), '-o', str(exe)] + (['-ladvapi32'] if sys.platform == 'win32' else []), check=True, timeout=60)
    subprocess.run([str(exe), str(path / 'index.scan')], check=True, timeout=20)
    assert sorted(p.name for p in path.iterdir()) == ['checkpoint.cpp', 'checkpoint.exe', 'index.scan'], 'temporary file leaked'
