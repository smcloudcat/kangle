"""Compile the production move/guard/result code against dependency-free test doubles.

This does not replace a full kangle build with kasync/khttpd initialized.
Run: python test/cache_move_regression.py
"""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
header = (ROOT / "include/KCache.h").read_text(encoding="utf-8")
source = (ROOT / "src/KObjectList.cpp").read_text(encoding="utf-8")

def function(name):
    start = source.index(name)
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]

guard = header[header.index("\tclass MoveGuard"):header.index("\tvoid lock()", header.index("\tclass MoveGuard"))]
assert "move_in_progress = false" in (ROOT / "src/KCache.cpp").read_text()
assert "KCache::MoveGuard move_guard(cache)" in function("void KObjectList::swap_all_obj()")
move_body = function("int KObjectList::move(")
result_body = function("bool KObjectList::swapout_result(")
# The batch must not start I/O on an object a request has acquired meanwhile, and
# must mark it while it does, so finders cannot pick it up mid-eviction.
assert "obj->set_evicting(true)" in move_body
assert "obj->getRefs() > 1 || obj->list_state != this->list_state" in move_body
assert move_body.index("obj->set_evicting(true)") < move_body.index("swapout(thead")
assert result_body.count("obj->set_evicting(false)") == 2
hash_header = (ROOT / "include/KHttpObjectHash.h").read_text(encoding="utf-8")
get_body = hash_header[hash_header.index("inline KHttpObject *get(KHttpRequest *rq)"):]
get_body = get_body[:get_body.index("return hit_obj;")]
assert "obj->is_evicting()" in get_body
assert "is_evicting" in (ROOT / "include/KHttpObject.h").read_text(encoding="utf-8")
code = r'''
#include <cassert>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <string>
#include <mutex>
#include <thread>
#include <iostream>
#include <vector>
#if defined(_WIN32) && !defined(_GLIBCXX_HAS_GTHREADS)
// MinGW's win32-thread build has no std::thread/mutex implementation.
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <windows.h>
#include <functional>
namespace std {
class mutex {
public:
    CRITICAL_SECTION cs;
    mutex(){InitializeCriticalSection(&cs);}
    ~mutex(){DeleteCriticalSection(&cs);}
    void lock(){EnterCriticalSection(&cs);}
    void unlock(){LeaveCriticalSection(&cs);}
};
class condition_variable {
    CONDITION_VARIABLE cv = CONDITION_VARIABLE_INIT;
public:
    void notify_all(){WakeAllConditionVariable(&cv);}
    template<class P> void wait(unique_lock<mutex> &l, P p){
        while(!p()) SleepConditionVariableCS(&cv, &l.mutex()->cs, INFINITE);
    }
};
class thread {
    HANDLE h;
    static DWORD WINAPI run(void *p){
        auto f = static_cast<function<void()> *>(p); (*f)(); delete f; return 0;
    }
public:
    template<class F> explicit thread(F f){h=CreateThread(nullptr,0,run,new function<void()>(f),0,nullptr); assert(h);}
    void join(){assert(WaitForSingleObject(h,20000)==WAIT_OBJECT_0); CloseHandle(h);}
};
}
#endif
#define ENABLE_DISK_CACHE
#define GC_SLEEP_MSEC 1000
#define MAX_CLEAN_DEAD_COUNT 1024
#define CLEAN_CACHE 0
#define DROP_DEAD 1
#define MEMORY_OBJECT 0
#define LIST_IN_NONE -1
#define LIST_IN_MEM 0
#define LIST_IN_DISK 1
#define FLAG_DEAD 1
#define FLAG_NO_DISK_CACHE 2
#define FLAG_IN_DISK 4
#define FLAG_IN_MEM 8
#define KBIT_TEST(x,b) ((x)&(b))
#define KBIT_SET(x,b) ((x)|=(b))
#define KBIT_CLR(x,b) ((x)&=~(b))
using INT64 = long long;
INT64 kgl_monotonic_msec(){return 0;}
#define INT64_FORMAT "%lld"
char last_log[512];
#define klog(level, ...) std::snprintf(last_log, sizeof(last_log), __VA_ARGS__)
struct KMutex { std::mutex m; void Lock(){m.lock();} void Unlock(){m.unlock();} };
struct KBufferFile {};
struct Data { struct { int type = MEMORY_OBJECT; } i; };
std::mutex io_mutex;
std::condition_variable io_cv;
bool io_entered = false, io_resume = false, pause_io = false, io_result = true;
std::atomic<int> io_calls(0), releases(0), removals(0);
struct KHttpObject {
    struct { int flags = FLAG_IN_MEM; INT64 head_size = 1, content_length = 1; } index;
    KHttpObject *lnext = nullptr, *lprev = nullptr;
    Data *data = new Data;
    std::atomic<int> refs{1};
    int list_state = LIST_IN_MEM, h = 0;
    KMutex object_lock;
    ~KHttpObject(){delete data;}
    int getRefs(){
        int r = refs.load();
        if (acquire_after_scan) {
            // A request finds and refs the object right after the batch was built.
            acquire_after_scan = false;
            refs.store(2);
        }
        return r;
    }
    bool is_evicting() const {return evicting;}
    void set_evicting(bool value){evicting = value;}
    bool evicting = false;
    static bool acquire_after_scan;
    static bool evicting_during_io;
    KMutex *getLock(){return &object_lock;}
    void release(){assert(refs.fetch_sub(1) > 0); ++releases;}
    bool swapout(KBufferFile *, bool) {
        ++io_calls;
        std::unique_lock<std::mutex> l(io_mutex);
        evicting_during_io = evicting;
        io_entered = true; io_cv.notify_all();
        if (pause_io) io_cv.wait(l, []{return io_resume;});
        assert(refs > 0); assert(data);
        return io_result;
    }
};
bool KHttpObject::acquire_after_scan = false;
bool KHttpObject::evicting_during_io = false;
struct KTempHttpObject { KHttpObject *obj; bool is_dead; INT64 decSize; KTempHttpObject *next; };
struct KObjectList {
    int list_state = 0, cache_model = DROP_DEAD;
    KHttpObject *l_head = nullptr, *l_end = nullptr;
    void checkList(){
        assert((l_head == nullptr) == (l_end == nullptr));
        if (l_head) assert(!l_head->lprev && !l_end->lnext);
    }
    void remove(KHttpObject *o){++removals; unlink_node(o);}
    void unlink_node(KHttpObject *);
    void add(KHttpObject *);
    void dead(KHttpObject *);
    int move(KBufferFile *, int64_t, INT64, bool);
    bool swapout(KTempHttpObject *, KBufferFile *, int);
    bool swapout_result(KTempHttpObject *, int, bool);
};
struct Hash {
    KMutex lock;
    bool remove(KHttpObject *){return true;}
    void DecMemObjectSize(KHttpObject *){}
};
struct KCache {
    bool move_in_progress = false, clean_blocked = false;
    int count = 1;
    KMutex cacheLock;
    KObjectList objList[2];
    Hash objHash[1];
    void lock(){cacheLock.Lock();}
    void unlock(){cacheLock.Unlock();}
    bool is_disk_shutdown(){return false;}
'''
code += guard + "\n} cache;\n"
code += function("void KObjectList::remove(").replace("::remove(", "::unlink_node(") + "\n"
for name in ("void KObjectList::add(", "void KObjectList::dead(", "int KObjectList::move(",
             "bool KObjectList::swapout(", "bool KObjectList::swapout_result("):
    code += function(name) + "\n"
code += r'''
void reset(KHttpObject &o) {
    cache.objList[0].l_head = cache.objList[0].l_end = &o;
    cache.objList[0].list_state = LIST_IN_MEM;
    cache.objList[0].cache_model = DROP_DEAD;
    cache.objList[1].l_head = cache.objList[1].l_end = nullptr;
    cache.objList[1].list_state = LIST_IN_DISK;
    cache.objList[1].cache_model = CLEAN_CACHE;
    cache.count = 1;
    io_calls = releases = removals = 0;
    io_entered = io_resume = pause_io = false;
    io_result = true;
    o.evicting = false;
    KHttpObject::acquire_after_scan = false;
    KHttpObject::evicting_during_io = false;
}
int main(){
    KBufferFile bf;
    // Hold the actual production move in I/O. Both same-list and cross-list
    // reentry must return immediately, without taking/deleting this batch.
    {
        KHttpObject o; reset(o); pause_io = true;
        std::thread active([&]{assert(cache.objList[0].move(&bf,0,1,true)==1);});
        {std::unique_lock<std::mutex> l(io_mutex); io_cv.wait(l,[]{return io_entered;});}
        assert(cache.objList[0].move(&bf,0,1,true)==0);
        assert(cache.objList[1].move(&bf,0,1,false)==0);
        assert(releases==0 && removals==0 && io_calls==1);
        // Simulate purge/regex-clean while I/O is suspended: only mark dead.
        {std::lock_guard<std::mutex> l(cache.cacheLock.m); o.index.flags |= FLAG_DEAD;}
        {std::lock_guard<std::mutex> l(io_mutex); io_resume=true; io_cv.notify_all();}
        active.join();
        assert(!cache.move_in_progress && io_calls==1 && removals==1);
        assert(o.list_state==LIST_IN_DISK && !o.data && releases==0);
        io_result=false;
        assert(cache.objList[1].move(&bf,0,0,false)==1);
        assert(releases==1 && cache.count==0 && !cache.move_in_progress);
    }
    // A reader appearing during I/O must preserve data/list membership.
    {
        KHttpObject o; reset(o); pause_io=true;
        std::thread active([&]{cache.objList[0].move(&bf,0,1,true);});
        {std::unique_lock<std::mutex> l(io_mutex); io_cv.wait(l,[]{return io_entered;}); o.refs=2; io_resume=true; io_cv.notify_all();}
        active.join();
        assert(o.data && removals==0 && releases==0 && !cache.move_in_progress);
        assert(o.evicting_during_io && !o.evicting);
        assert(std::string(last_log).find("recheck_skipped=0 moved=0 moved_estimate_bytes=0") != std::string::npos);
    }
    // A reader that acquires the object after the batch was built but before any
    // I/O must make the batch skip it: no write, no removal, marker left clear.
    {
        KHttpObject o; reset(o);
        o.acquire_after_scan = true;
        assert(cache.objList[0].move(&bf,0,1,true)==0);
        assert(io_calls==0 && removals==0 && releases==0 && !o.evicting);
        assert(o.data && o.list_state==LIST_IN_MEM && !cache.move_in_progress);
        assert(cache.count==1);
        assert(std::string(last_log).find("selected=1 recheck_skipped=1 moved=0") != std::string::npos);
    }
    // The same recheck protects the dead/purge path used when disk is off.
    {
        KHttpObject o, live; reset(o);
        live.list_state = LIST_IN_NONE;
        cache.objList[0].add(&live);
        ++cache.count;
        o.index.flags |= FLAG_DEAD;
        o.acquire_after_scan = true;
        assert(cache.objList[0].move(&bf,0,0,false)==0);
        assert(io_calls==0 && removals==0 && releases==0 && !o.evicting && o.data);
        assert(cache.objList[0].move(&bf,0,0,false)==0);
        o.refs=1;
        assert(cache.objList[0].move(&bf,0,0,false)==1);
        assert(cache.objList[0].l_head==&live && live.refs==1 && cache.count==1);
    }
    // Under budget, move stops at a live head. A late LRU update must
    // not hide the purged object behind either of the live neighbours.
    {
        KHttpObject first, stale, last; reset(first);
        auto &list = cache.objList[0];
        list.cache_model = CLEAN_CACHE;
        stale.list_state = last.list_state = LIST_IN_NONE;
        list.add(&stale); list.add(&last); cache.count = 3;
        stale.index.flags |= FLAG_DEAD;
        list.dead(&stale);
        assert(list.l_head==&stale && stale.lnext==&first && first.lnext==&last);
        list.remove(&stale); list.add(&stale);
        assert(list.move(&bf,0,0,true)==1);
        assert(stale.refs==0 && releases==1 && cache.count==2 && io_calls==0);
        assert(list.l_head==&first && list.l_end==&last && first.lnext==&last && last.lprev==&first);
        assert(list.move(&bf,0,0,true)==0 && list.cache_model==CLEAN_CACHE);
    }
    // Failed disk write takes the original unreferenced eviction path.
    {
        KHttpObject o; reset(o); io_result=false;
        assert(cache.objList[0].move(&bf,0,1,true)==1);
        assert(releases==1 && removals==1 && cache.count==0 && !cache.move_in_progress);
    }
    // Early return and reentrant admission must not clear someone else's gate.
    {
        KHttpObject o; reset(o); cache.objList[0].cache_model=CLEAN_CACHE;
        assert(cache.objList[0].move(&bf,0,0,true)==0);
        assert(!cache.move_in_progress);
        {KCache::MoveGuard outer(cache); assert(outer.entered());
         {KCache::MoveGuard inner(cache); assert(!inner.entered());}
         assert(cache.move_in_progress);}
        assert(!cache.move_in_progress);
    }
    // A mass expiry is drained in batches, not in one pass: the loop stops
    // after MAX_CLEAN_DEAD_COUNT dead objects.  The cap is written as
    // `dead_obj_count++ > MAX_CLEAN_DEAD_COUNT`, so the pass handles 1025 of
    // them, not 1024 - one per GC interval leaves the rest for later rounds.
    {
        const int total = 1100;
        std::vector<KHttpObject> objs(total);
        for (int i = 0; i < total; i++) {
            reset(objs[i]);
            objs[i].index.flags |= FLAG_DEAD;
            objs[i].list_state = LIST_IN_MEM;
            objs[i].lnext = (i + 1 < total) ? &objs[i + 1] : nullptr;
            objs[i].lprev = i ? &objs[i - 1] : nullptr;
        }
        cache.objList[0].l_head = &objs[0];
        cache.objList[0].l_end = &objs.back();
        cache.objList[0].cache_model = DROP_DEAD;
        cache.count = total;
        assert(cache.objList[0].move(&bf, 0, 0, false) == 1025);
        assert(removals == 1025 && releases == 1025);
        assert(std::string(last_log).find("selected=1025 recheck_skipped=0 moved=1025 moved_estimate_bytes=2050") != std::string::npos);
        int left = 0;
        for (KHttpObject *o = cache.objList[0].l_head; o; o = o->lnext) left++;
        assert(left == total - 1025);
    }
    std::cout << "cache move concurrency/result regression passed\n";
}
'''
with tempfile.TemporaryDirectory(prefix="kangle-cache-move-") as tmp:
    cpp = Path(tmp) / "cache_move.cpp"
    exe = Path(tmp) / ("cache_move.exe" if os.name == "nt" else "cache_move")
    cpp.write_text(code, encoding="utf-8")
    compile_result = subprocess.run(
        ["g++", "-std=c++11", "-D_WIN32_WINNT=0x0600", "-Wall", "-Wextra", "-pthread",
         str(cpp), "-o", str(exe)],
        text=True, capture_output=True)
    if compile_result.returncode != 0:
        raise SystemExit('compile failed:\n' + compile_result.stderr)
    subprocess.run([str(exe)], check=True, timeout=20)
