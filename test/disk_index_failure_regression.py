"""Compile production index/save functions with fault-injected surroundings.
SQLite tests use the repository amalgamation. Worker scheduling is an explicit
single-threaded test adapter, not evidence of the missing kasync drain contract.
"""
import pathlib
from contextlib import closing
import sqlite3
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
source = (ROOT / 'src/KDiskCacheIndex.cpp').read_text(encoding='utf-8')
body = source[source.index('void KDiskCacheIndex::fail('):source.index('void KDiskCacheIndex::start(')]
harness = r'''
#include <atomic>
#include <cassert>
#include <cstdio>
#include <cstring>
#define AUTO_FLUSH_COUNT 10000
#define KLOG_ERR 1
#define klog(level, ...) ((void)std::snprintf(log_buffer, sizeof(log_buffer), __VA_ARGS__))
char log_buffer[256];
enum ci_operator {ci_add, ci_del, ci_update, ci_close, ci_flush, ci_load, ci_close_clean};
struct URL { const char *get() {return "private-url";} };
struct diskCacheOperatorParam {ci_operator op; unsigned filename1=0,filename2=0; URL url; int data=0;};
struct Cache { bool disabled=true; void shutdown_disk(bool b) {disabled=b;} } cache;
bool loadDiskCacheIndex(unsigned,unsigned,const char*,const char*,int) {return true;}
class KDiskCacheIndex {
public:
 std::atomic<bool> shutdown_flag{false}, failed_flag{false};
 bool transaction_active=false;
 int transaction_count=0;
 bool begin_ok=true, commit_ok=true, crud_ok=true, load_ok=true, rollback_ok=true;
 int begins=0,commits=0,rollbacks=0,closes=0,cruds=0,loads=0;
 bool begin() {++begins; return begin_ok;}
 bool commit() {++commits; return commit_ok;}
 bool rollback() {++rollbacks; return rollback_ok;}
 bool clean_ok=true; int clean_calls=0;
 bool finishCleanShutdown() {++clean_calls; return clean_ok;}
 void close() {++closes;}
 bool load(bool (*)(unsigned,unsigned,const char*,const char*,int)) {++loads; return load_ok;}
 bool add(unsigned,unsigned,const char*,const char*,int) {++cruds; return crud_ok;}
 bool update(unsigned,unsigned,const char*,int) {++cruds; return crud_ok;}
 bool del(unsigned,unsigned) {++cruds; return crud_ok;}
 void fail(const char*);
 bool beginTransaction(); bool flushTransaction(); void work(diskCacheOperatorParam*);
 void run(ci_operator op) { diskCacheOperatorParam p; p.op=op; work(&p); }
};
'''
tests = r'''
int main() {
 for (auto op : {ci_add,ci_update,ci_del}) {
  KDiskCacheIndex d; cache.disabled=false; d.crud_ok=false; d.run(op);
  assert(d.shutdown_flag && cache.disabled && d.rollbacks==1 && d.closes==1);
  assert(d.transaction_count==0); d.run(ci_add); d.run(ci_load); d.run(ci_close);
  assert(d.cruds==1 && d.loads==0 && d.closes==1);
 }
 {KDiskCacheIndex d; d.run(ci_add); d.commit_ok=false; d.run(ci_flush);
  assert(d.shutdown_flag && d.transaction_count==1 && d.begins==1 && d.rollbacks==1);}
 {KDiskCacheIndex d; d.run(ci_add); d.begin_ok=false; d.run(ci_flush);
  assert(d.shutdown_flag && d.transaction_count==0 && d.commits==1 && d.rollbacks==0);}
 {KDiskCacheIndex d; d.begin_ok=false; d.run(ci_add);
  assert(d.shutdown_flag && d.cruds==0 && d.commits==0);}
 {KDiskCacheIndex d; d.load_ok=false; cache.disabled=false; d.run(ci_load);
  assert(cache.disabled && d.shutdown_flag && d.begins==0);}
 {KDiskCacheIndex d; d.begin_ok=false; cache.disabled=false; d.run(ci_load);
  assert(cache.disabled && d.shutdown_flag && d.loads==1);}
 {KDiskCacheIndex d; cache.disabled=true; d.run(ci_load);
  assert(!cache.disabled && !d.shutdown_flag && d.transaction_active);}
 {KDiskCacheIndex d; for(int i=0;i<10000;++i) d.run(ci_add);
  assert(d.transaction_count==10000 && d.commits==0); d.run(ci_add);
  assert(d.transaction_count==1 && d.commits==1 && d.begins==2);
  d.run(ci_close); assert(d.commits==2 && d.closes==1 && d.shutdown_flag);}
 {KDiskCacheIndex d; d.run(ci_add); d.commit_ok=false; d.rollback_ok=false; d.run(ci_close);
  assert(d.shutdown_flag && d.closes==1 && d.transaction_count==1);}
 {KDiskCacheIndex d; d.run(ci_add); d.run(ci_close);
  assert(d.clean_calls==0 && d.closes==1 && d.shutdown_flag);}
 {KDiskCacheIndex d; d.run(ci_add); d.run(ci_close_clean);
  assert(d.clean_calls==1 && d.closes==1 && d.shutdown_flag);}
 {KDiskCacheIndex d; d.run(ci_add); d.clean_ok=false; d.run(ci_close_clean);
  assert(cache.disabled && d.shutdown_flag && d.clean_calls==1 && d.closes==1);}
 {KDiskCacheIndex d; d.run(ci_add); d.commit_ok=false; d.run(ci_close_clean);
  assert(d.clean_calls==0);}
 puts("disk index state-machine fault regressions passed");
}
'''
# initializer_list is explicitly included for older compilers.
with tempfile.TemporaryDirectory(prefix='kangle-index-test-') as directory:
    path = pathlib.Path(directory)
    cpp = path / 'index.cpp'
    cpp.write_text('#include <initializer_list>\n' + harness + body + tests)
    binary = path / 'index-test.exe'
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror', str(cpp), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, cwd=path)
    # Compile the actual SQLite implementation and class with only surrounding
    # server types stubbed. Use the repository's SQLite amalgamation.
    sqlite_source = (ROOT / 'src/KSqliteDiskCacheIndex.cpp').read_text(encoding='utf-8')
    sqlite_source = '\n'.join(line for line in sqlite_source.splitlines() if not line.startswith('#include'))
    sqlite_header = (ROOT / 'include/KSqliteDiskCacheIndex.h').read_text(encoding='utf-8')
    sqlite_header = '\n'.join(line for line in sqlite_header.splitlines() if not line.startswith('#include'))
    sqlite_stub = r'''
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <atomic>
#include <cassert>
#include "sqlite3.h"
#define ENABLE_SQLITE_DISK_INDEX
#define KLOG_ERR 1
#define klog(level, ...) ((void)std::fprintf(stderr, __VA_ARGS__))
#define xfree free
using INT64 = long long;
struct KHttpObjectDbIndex { int data; };
using loadDiskCacheIndexCallBack = bool (*)(unsigned,unsigned,const char*,const char*,int);
struct Cache {bool disabled=true; void shutdown_disk(bool b){disabled=b;}} cache;
void my_msleep(int) {}
class KDiskCacheIndex {
protected:
 virtual bool begin()=0;
 bool beginTransaction(){return begin();}
};
'''
    sqlite_tests = r'''
class Index : public KSqliteDiskCacheIndex {
public:
 using KSqliteDiskCacheIndex::finishCleanShutdown;
 using KSqliteDiskCacheIndex::add;
 using KSqliteDiskCacheIndex::del;
 using KSqliteDiskCacheIndex::update;
 using KSqliteDiskCacheIndex::load;
};
int rows=0;
bool accept(unsigned,unsigned,const char*,const char*,int) {++rows; return true;}
bool reject(unsigned,unsigned,const char*,const char*,int) {return false;}
int main(int argc, char **argv) {
 if (argc == 2) {
  Index crash; assert(crash.open(argv[1])); assert(crash.begin());
  assert(crash.del(1,2)); std::_Exit(0); // no destructors or SQLite close
 }
 std::remove("crud.sqlite");
 Index d; assert(d.create("crud.sqlite") && !cache.disabled);
 KHttpObjectDbIndex data={42};
 assert(d.add(1,2,"sensitive-url",(char*)&data,sizeof(data)));
 assert(d.commit()); assert(d.load(accept) && rows==1);
 assert(!d.load(reject));
 assert(d.begin()); assert(d.update(1,2,(char*)&data,sizeof(data)));
 assert(d.rollback()); assert(!d.commit());
 assert(d.begin()); assert(d.del(1,2)); assert(d.rollback());
 rows=0; assert(d.load(accept) && rows==1);
 assert(d.begin()); assert(d.add(3,4,"bad-row","x",1)); assert(d.commit());
 assert(!d.load(accept)); d.close();
 assert(!d.add(1,2,"x","x",1));
 puts("production SQLite CRUD/rollback/load regressions passed");
 const char *file="index-restart.sqlite";
 std::remove(file);
 {Index fresh; assert(fresh.create(file)); assert(fresh.add(1,2,"kept",(char*)&data,sizeof(data)));
  assert(fresh.commit()); assert(fresh.finishCleanShutdown()); fresh.close();}
 // Open claims dirty durably, before a load can enable disk writes.
 {Index opened; assert(opened.open(file) && cache.disabled);
  Index concurrent; assert(!concurrent.open(file));
  rows=0; assert(opened.load(accept) && rows==1);
  assert(opened.begin()); assert(opened.del(1,2));
  opened.close();} // simulates non-clean close: SQLite rolls back, marker stays dirty
 {Index stale; assert(!stale.open(file) && cache.disabled);}
 sqlite3 *raw=NULL; assert(sqlite3_open(file,&raw)==SQLITE_OK);
 sqlite3_stmt *stmt=NULL;
 assert(sqlite3_prepare_v2(raw,"SELECT count(*) FROM cache",-1,&stmt,NULL)==SQLITE_OK);
 assert(sqlite3_step(stmt)==SQLITE_ROW && sqlite3_column_int(stmt,0)==1);
 sqlite3_finalize(stmt); sqlite3_close(raw); std::remove(file);
 // clean close remains reusable; clean marker cannot be written in a batch.
 {Index fresh; assert(fresh.create(file)); assert(!fresh.finishCleanShutdown());
  assert(fresh.commit()); assert(fresh.finishCleanShutdown()); fresh.close();}
 {Index clean; assert(clean.open(file)); assert(clean.begin()); assert(clean.commit());
  assert(clean.finishCleanShutdown()); clean.close();}
 // A missing marker (legacy/corrupt state) fails closed without upgrading it.
 assert(sqlite3_open(file,&raw)==SQLITE_OK);
 assert(sqlite3_exec(raw,"DROP TABLE cache_index_state",NULL,NULL,NULL)==SQLITE_OK);
 sqlite3_close(raw);
 {Index legacy; assert(!legacy.open(file) && cache.disabled);}
 std::remove(file);
 // Failure creating the marker cannot enable a newly-created database.
 assert(sqlite3_open(file,&raw)==SQLITE_OK);
 assert(sqlite3_exec(raw,"CREATE TABLE cache_index_state(x)",NULL,NULL,NULL)==SQLITE_OK);
 sqlite3_close(raw);
 {Index broken; assert(!broken.create(file) && cache.disabled);}
 std::remove(file);
 // Inject a real SQLite write error on clean-marker removal. The dirty
 // marker must survive; a subsequent process/session cannot reuse it.
 {Index fresh; assert(fresh.create(file)); assert(fresh.commit());
  assert(sqlite3_open(file,&raw)==SQLITE_OK);
  assert(sqlite3_exec(raw,"CREATE TRIGGER reject_clean BEFORE UPDATE ON cache_index_state WHEN NEW.clean=1 BEGIN SELECT RAISE(FAIL,'injected'); END",NULL,NULL,NULL)==SQLITE_OK);
  sqlite3_close(raw); assert(!fresh.finishCleanShutdown()); fresh.close();}
 {Index dirty; assert(!dirty.open(file) && cache.disabled);}
 std::remove(file);
 puts("persistent dirty marker restart/legacy/failure regressions passed");
}
'''
    cpp.write_text(sqlite_stub + sqlite_header + sqlite_source + sqlite_tests)
    obj = path / 'sqlite.o'
    subprocess.run(['gcc', '-c', '-O0', '-DSQLITE_THREADSAFE=0', str(ROOT / 'third_party/sqlite/sqlite3.c'), '-o', str(obj)], check=True)
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-pthread', '-I' + str(ROOT / 'third_party/sqlite'), str(cpp), str(obj), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, cwd=path)
    crash_file = path / 'hard-exit.sqlite'
    with closing(sqlite3.connect(crash_file)) as db:
        db.executescript('CREATE TABLE cache(f1 INTEGER,f2 INTEGER,url TEXT,data BLOB);'
                         "INSERT INTO cache VALUES(1,2,'preserved',X'01000000');"
                         'CREATE TABLE cache_index_state(id INTEGER PRIMARY KEY,clean INTEGER);'
                         'INSERT INTO cache_index_state VALUES(1,1);')
    subprocess.run([str(binary), str(crash_file)], check=True, cwd=path)
    with closing(sqlite3.connect(crash_file)) as db:
        assert db.execute('SELECT clean FROM cache_index_state').fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM cache').fetchone() == (1,)
    print('hard process-exit marker persistence and SQLite rollback passed')

    # Close the production saveCacheIndex -> start -> callback -> work -> SQLite
    # chain. Only the worker scheduler, cache container, and server object types
    # are adapters: this does NOT validate concurrent producer/I/O draining.
    disk_source = (ROOT / 'src/KDiskCache.cpp').read_text(encoding='utf-8')
    save_body = disk_source[disk_source.index('bool saveCacheIndex(bool close_index, bool clean_shutdown)'):disk_source.index('cor_result create_http_object2(')]
    index_header = (ROOT / 'include/KDiskCacheIndex.h').read_text(encoding='utf-8')
    index_header = '\n'.join(line for line in index_header.splitlines() if not line.startswith('#include'))
    worker_body = source[source.index('kev_result diskCacheIndexCallBack('):source.rindex('#endif')]
    combined_stub = r'''
#include <atomic>
#include <pthread.h>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include "sqlite3.h"
#define ENABLE_DB_DISK_INDEX
#define ENABLE_SQLITE_DISK_INDEX
#define AUTO_FLUSH_COUNT 10000
#define KLOG_ERR 1
#define klog(level, ...) ((void)std::fprintf(stderr, __VA_ARGS__))
#define xfree free
#define kgl_memcpy memcpy
using INT64 = long long;
using kev_result = int;
// Server KReMutex wraps recursive Win32 handles or recursive pthread mutexes.
// This harness uses native pthreads even on MinGW, not kforwin32's wrappers.
struct KReMutex {
 pthread_mutex_t mutex;
 KReMutex() {pthread_mutexattr_t attr; pthread_mutexattr_init(&attr);
  pthread_mutexattr_settype(&attr,PTHREAD_MUTEX_RECURSIVE);
  pthread_mutex_init(&mutex,&attr); pthread_mutexattr_destroy(&attr);}
 ~KReMutex() {pthread_mutex_destroy(&mutex);}
};
struct KLocker {
 KReMutex *mutex;
 explicit KLocker(KReMutex *m):mutex(m) {pthread_mutex_lock(&mutex->mutex);}
 ~KLocker() {pthread_mutex_unlock(&mutex->mutex);}
};
const int kev_ok=0;
struct KHttpObjectDbIndex {int url_flag_encoding; int index;};
struct kgl_auto_cstr {const char *value=nullptr; const char *get() const {return value;}
 kgl_auto_cstr &operator=(const char *s) {value=s; return *this;}};
struct KHttpObject {
 struct {unsigned filename1=1,filename2=2;} dk;
 struct Url {int flag_encoding=0;} url;
 struct {Url *url;} uk{&url};
 int index=42;
};
const char *get_obj_url_key(KHttpObject *, void *) {return "test-url";}
struct kasync_worker {
 struct Item {void *data; kev_result (*callback)(void *,int);};
 std::deque<Item> queue;
};
kasync_worker *kasync_worker_init(int,int) {return new kasync_worker;}
void kasync_worker_release(kasync_worker *w) {assert(w->queue.empty()); delete w;}
void kasync_worker_start(kasync_worker *w, void *data, kev_result (*callback)(void *,int)) {
 w->queue.push_back({data,callback});
}
bool kasync_worker_empty(kasync_worker *w) {
 if (!w->queue.empty()) {auto item=w->queue.front(); w->queue.pop_front(); item.callback(item.data,0);}
 return w->queue.empty();
}
struct Cache {
 bool disabled=true; int syncs=0,flushes=0;
 void shutdown_disk(bool b) {disabled=b;}
 bool is_disk_shutdown() const {return disabled;}
 void syncDisk() {++syncs;}
 void flush_mem_to_disk() {++flushes;}
} cache;
void my_msleep(int) {}
bool loadDiskCacheIndex(unsigned,unsigned,const char*,const char*,int) {return true;}
'''
    combined_tests = r'''
bool saveCacheIndex(bool close_index = false, bool clean_shutdown = false);
KDiskCacheIndex *dci=nullptr;
int marker(const char *file) {
 sqlite3 *db=nullptr; assert(sqlite3_open(file,&db)==SQLITE_OK);
 sqlite3_stmt *stmt=nullptr;
 assert(sqlite3_prepare_v2(db,"SELECT clean FROM cache_index_state WHERE id=1",-1,&stmt,nullptr)==SQLITE_OK);
 assert(sqlite3_step(stmt)==SQLITE_ROW); int result=sqlite3_column_int(stmt,0);
 sqlite3_finalize(stmt); sqlite3_close(db); return result;
}
int main(int argc,char **argv) {
 const char *file=argc==2 ? argv[1] : "production-save.sqlite";
 std::remove(file);
 KSqliteDiskCacheIndex index; dci=&index;
 assert(index.create(file)); assert(!cache.disabled);
 KHttpObject object;
 index.start(ci_add,&object);
 if(argc==2) {
  // Execute the actual worker mutation, but leave the transaction uncommitted.
  assert(index.allWorkedDone());
  std::_Exit(0);
 }
 assert(saveCacheIndex());
 assert(cache.syncs==1 && !cache.disabled && !index.isShutdown());
 assert(marker(file)==0); // online flush never certifies a clean snapshot
 // A second add and an update after the management-style save must persist.
 object.dk.filename2=3; object.index=84; index.start(ci_add,&object);
 object.dk.filename2=2; object.index=99; index.start(ci_update,&object);
 assert(saveCacheIndex() && !cache.disabled && !index.isShutdown());
 sqlite3 *raw=nullptr; assert(sqlite3_open(file,&raw)==SQLITE_OK);
 sqlite3_stmt *stmt=nullptr;
 assert(sqlite3_prepare_v2(raw,"SELECT f2,data FROM cache ORDER BY f2",-1,&stmt,nullptr)==SQLITE_OK);
 assert(sqlite3_step(stmt)==SQLITE_ROW && sqlite3_column_int(stmt,0)==2);
 KHttpObjectDbIndex saved;
 assert(sqlite3_column_bytes(stmt,1)==sizeof(saved));
 memcpy(&saved,sqlite3_column_blob(stmt,1),sizeof(saved)); assert(saved.index==99);
 assert(sqlite3_step(stmt)==SQLITE_ROW && sqlite3_column_int(stmt,0)==3);
 memcpy(&saved,sqlite3_column_blob(stmt,1),sizeof(saved)); assert(saved.index==84);
 assert(sqlite3_step(stmt)==SQLITE_DONE); sqlite3_finalize(stmt); sqlite3_close(raw);
 assert(saveCacheIndex(true));
 assert(cache.disabled && index.isShutdown() && !index.hasFailed() && marker(file)==0);
 assert(!saveCacheIndex() && !saveCacheIndex(true));
 object.dk.filename2=4; index.start(ci_add,&object); assert(index.allWorkedDone());
 KSqliteDiskCacheIndex next;
 assert(!next.open(file) && cache.disabled); // terminal close remains dirty/blocked
 assert(sqlite3_open(file,&raw)==SQLITE_OK);
 assert(sqlite3_prepare_v2(raw,"SELECT count(*) FROM cache",-1,&stmt,nullptr)==SQLITE_OK);
 assert(sqlite3_step(stmt)==SQLITE_ROW && sqlite3_column_int(stmt,0)==2);
 sqlite3_finalize(stmt); sqlite3_close(raw);
 // A real SQLite mutation failure must be reported by the save chain.
 {KSqliteDiskCacheIndex failed; dci=&failed;
  assert(failed.create("failed-save.sqlite"));
  failed.start(ci_add,&object); assert(saveCacheIndex());
  assert(sqlite3_open("failed-save.sqlite",&raw)==SQLITE_OK);
  assert(sqlite3_exec(raw,"CREATE TRIGGER reject_update BEFORE UPDATE ON cache BEGIN SELECT RAISE(FAIL,'injected'); END",nullptr,nullptr,nullptr)==SQLITE_OK);
  sqlite3_close(raw);
  failed.start(ci_update,&object);
  assert(!saveCacheIndex() && failed.hasFailed() && failed.isShutdown() && cache.disabled);
  assert(marker("failed-save.sqlite")==0);
  assert(!saveCacheIndex(true));}
 dci=nullptr;
 assert(!saveCacheIndex());
 puts("production online flush/add/update and terminal dirty-close regressions passed (scheduler adapter)");
}
'''
    cpp.write_text('\n'.join((combined_stub, index_header, sqlite_header, worker_body, sqlite_source, save_body, combined_tests)))
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-pthread', '-I' + str(ROOT / 'third_party/sqlite'), str(cpp), str(obj), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, cwd=path)
    combined_crash = path / 'production-work-hard-exit.sqlite'
    subprocess.run([str(binary), str(combined_crash)], check=True, cwd=path)
    with closing(sqlite3.connect(combined_crash)) as db:
        assert db.execute('SELECT clean FROM cache_index_state').fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM cache').fetchone() == (0,)
    # Exercise the actual header, constructor, start, callback and work methods
    # with deterministic concurrent admission. The queue/DB remain adapters:
    # this proves command ordering, NOT disk-writer or real worker draining.
    admission_stub = combined_stub.replace(
        'const char *get_obj_url_key(KHttpObject *, void *) {return "test-url";}', r'''
pthread_mutex_t gate=PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t changed=PTHREAD_COND_INITIALIZER;
bool pause_copy=false, copying=false, resume_copy=false;
int url_copies=0;
const char *get_obj_url_key(KHttpObject *, void *) {
 pthread_mutex_lock(&gate); ++url_copies;
 if (pause_copy) {
  copying=true; pthread_cond_broadcast(&changed);
  while(!resume_copy) pthread_cond_wait(&changed,&gate);
 }
 pthread_mutex_unlock(&gate);
 return "test-url";
}''').replace(
        'void kasync_worker_start(kasync_worker *w, void *data, kev_result (*callback)(void *,int)) {\n w->queue.push_back({data,callback});',
        'bool inline_callback=false;\nvoid kasync_worker_start(kasync_worker *w, void *data, kev_result (*callback)(void *,int)) {\n if(inline_callback) {callback(data,0); return;}\n w->queue.push_back({data,callback});')
    # Compile the production atomic disk gate accessors with the actual index
    # work path. A delayed ci_load must not reopen shutdown_fiber's terminal gate.
    cache_header = (ROOT / 'include/KCache.h').read_text(encoding='utf-8')
    cache_ctor = (ROOT / 'src/KCache.cpp').read_text(encoding='utf-8')
    assert 'KCache::KCache() : disk_shutdown(disk_disabled)' in cache_ctor
    gate_methods = cache_header[cache_header.index('\tbool is_disk_shutdown()'):cache_header.index('\tvoid UpdateVary(')]
    gate_state = cache_header[cache_header.index('\tenum { disk_enabled'):cache_header.index('\tint count;')]
    cache_start = admission_stub.index('struct Cache {')
    cache_end = admission_stub.index('} cache;', cache_start) + len('} cache;')
    admission_stub = (admission_stub[:cache_start] + 'struct Cache {\n' + gate_state
                      + '\nstruct {pthread_mutex_t value=PTHREAD_MUTEX_INITIALIZER; void Lock() {pthread_mutex_lock(&value);} void Unlock() {pthread_mutex_unlock(&value);}} cacheLock;\nCache() : disk_shutdown(disk_disabled) {}\n' + gate_methods
                      + '} cache;' + admission_stub[cache_end:])
    admission_tests = r'''
KDiskCacheIndex *dci=nullptr;
bool pause_load=false, loading=false, resume_load=false;
class Index : public KDiskCacheIndex {
public:
 int cruds=0,closes=0,commits=0;
 bool reenter_load=false;
 bool create(const char *) override {return true;}
 bool open(const char *) override {return true;}
 void close() override {++closes;}
 bool finishCleanShutdown() override {assert(false); return false;}
 bool rollback() override {return true;}
 bool begin() override {return true;}
 bool commit() override {++commits; return true;}
 bool add(unsigned,unsigned,const char*,const char*,int) override {++cruds; return true;}
 bool update(unsigned,unsigned,const char*,int) override {++cruds; return true;}
 bool del(unsigned,unsigned) override {++cruds; return true;}
 bool load(loadDiskCacheIndexCallBack) override {
  pthread_mutex_lock(&gate);
  if (pause_load) {
   loading=true; pthread_cond_broadcast(&changed);
   while(!resume_load) pthread_cond_wait(&changed,&gate);
  }
  pthread_mutex_unlock(&gate);
  if(reenter_load) {KHttpObject obj; start(ci_del,&obj);}
  return true;
 }
};
void drain(Index &index) {while(!index.allWorkedDone()) {}}
struct Producer {Index *index; KHttpObject *obj;};
void *produce(void *data) {
 auto *p=(Producer*)data; p->index->start(ci_add,p->obj); return nullptr;
}
void *request_close(void *data) {
 ((Index*)data)->start(ci_close,nullptr); return nullptr;
}
void *delayed_load(void *data) {
 ((Index*)data)->start(ci_load,nullptr); return nullptr;
}
void *toggle_disk_gate(void *data) {
 auto *c=(Cache*)data;
 for(int i=0;i<100000;++i) {
  c->shutdown_disk(false); c->shutdown_disk(true);
  (void)c->is_disk_shutdown();
 }
 return nullptr;
}
int main() {
 for(int i=0;i<50;++i) {
  Index index; KHttpObject obj;
  pause_copy=true; copying=false; resume_copy=false;
  pthread_t producer,closer; Producer p{&index,&obj};
  assert(pthread_create(&producer,nullptr,produce,&p)==0);
  pthread_mutex_lock(&gate);
  while(!copying) pthread_cond_wait(&changed,&gate);
  pthread_mutex_unlock(&gate);
  assert(pthread_create(&closer,nullptr,request_close,&index)==0);
  pthread_mutex_lock(&gate); resume_copy=true; pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate);
  assert(pthread_join(producer,nullptr)==0 && pthread_join(closer,nullptr)==0); pause_copy=false;
  auto *w=index.getWorker(); assert(w->queue.size()==2);
  assert(((diskCacheOperatorParam*)w->queue[0].data)->op==ci_add);
  assert(((diskCacheOperatorParam*)w->queue[1].data)->op==ci_close);
  assert(!index.isShutdown()); // admitted prefix must still run
  int copies=url_copies;
  // A queued close closes admission BEFORE its callback runs. Null object is
  // intentional: rejected commands must not dereference/copy producer state.
  index.start(ci_add,nullptr); index.start(ci_update,nullptr); index.start(ci_del,nullptr);
  index.start(ci_load,nullptr); index.start(ci_flush,nullptr); index.start(ci_close,nullptr);
  assert(w->queue.size()==2 && url_copies==copies);
  drain(index); assert(index.isShutdown() && index.cruds==1 && index.closes==1 && index.commits==1);
 }
 {Index index; KHttpObject obj; index.start(ci_flush,nullptr); index.start(ci_add,&obj);
  drain(index); assert(!index.isShutdown() && index.cruds==1);
  index.start(ci_close,nullptr); drain(index);}
 // kasync's worker-thread creation failure can call back synchronously. A load
 // callback may produce nested index operations; admission must not deadlock.
 inline_callback=true;
 {Index index; index.reenter_load=true; index.start(ci_load,nullptr);
  assert(index.cruds==1); index.start(ci_close,nullptr);
  assert(index.isShutdown() && index.closes==1); index.start(ci_add,nullptr);}
 // The actual ci_load work method pauses during load while shutdown stops
 // disk admission; its later shutdown_disk(false) must not undo that stop.
 {Index index; pause_load=true; pthread_t loader;
  cache.shutdown_disk(false); assert(!cache.is_disk_shutdown());
  assert(pthread_create(&loader,nullptr,delayed_load,&index)==0);
  pthread_mutex_lock(&gate);
  while(!loading) pthread_cond_wait(&changed,&gate);
  pthread_mutex_unlock(&gate);
  cache.stop_disk();
  pthread_mutex_lock(&gate); resume_load=true; pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate);
  assert(pthread_join(loader,nullptr)==0 && cache.is_disk_shutdown());
  index.start(ci_close,nullptr); assert(cache.is_disk_shutdown());}
 // Repeated concurrent temporary toggles cannot overwrite a terminal stop.
 {Cache local;
  assert(local.is_disk_shutdown());
  local.shutdown_disk(false); assert(!local.is_disk_shutdown());
  local.shutdown_disk(true); assert(local.is_disk_shutdown());
  local.shutdown_disk(false); assert(!local.is_disk_shutdown());
  pthread_t a,b;
  assert(pthread_create(&a,nullptr,toggle_disk_gate,&local)==0);
  assert(pthread_create(&b,nullptr,toggle_disk_gate,&local)==0);
  local.stop_disk();
  for(int i=0;i<100000;++i) assert(local.is_disk_shutdown());
  assert(pthread_join(a,nullptr)==0 && pthread_join(b,nullptr)==0);
  local.shutdown_disk(false); assert(local.is_disk_shutdown());}
 puts("production atomic terminal disk gate resists delayed load and concurrent enable/disable (not a disk-I/O drain)");
 puts("production command admission: 50 concurrent copy/close rounds, late rejection, online flush and inline reentry passed (worker/DB adapters)");
}
'''
    cpp.write_text('\n'.join((admission_stub, index_header, worker_body, admission_tests)))
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-pthread', '-I' + str(ROOT / 'third_party/sqlite'), str(cpp), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, cwd=path, timeout=30)

    # The only clean-close occurrences must be the state-machine implementation
    # and the single gated funnel in saveCacheIndex().
    import re
    for directory in ('src', 'include', 'module'):
        for production in (ROOT / directory).rglob('*'):
            if production.suffix not in ('.cpp', '.h', '.c', '.cc'):
                continue
            text = production.read_text(encoding='utf-8', errors='replace')
            text = re.sub(r'/\*.*?\*/|//[^\n]*', '', text, flags=re.S)
            assert not re.search(r'\bstart\s*\(\s*ci_close_clean\b', text), production
            if production.name not in ('KDiskCacheIndex.cpp', 'KDiskCacheIndex.h', 'KDiskCache.cpp'):
                assert not re.search(r'\bci_close_clean\b', text), production
    # The clean op is reachable only through the explicit parameter.
    assert 'op = clean_shutdown ? ci_close_clean : ci_close;' in save_body
    assert 'dci->start(op, NULL);' in save_body
    assert 'bool saveCacheIndex(bool close_index = false, bool clean_shutdown = false);' in (ROOT / 'include/cache.h').read_text(encoding='utf-8')
    assert 'saveCacheIndex(true, drained)' in (ROOT / 'src/main.cpp').read_text(encoding='utf-8')
    print('production worker hard-exit stays dirty; the clean close is gated on an explicit drain')

    # Execute the production terminal path, not a copied implementation. Pending
    # callbacks and producers deliberately resume only AFTER shutdown_fiber has
    # returned (MALLOCDEBUG branch). A failed save does not wait for callbacks;
    # a successful index save still cannot drain unrelated disk producers.
    main_source = (ROOT / 'src/main.cpp').read_text(encoding='utf-8')
    shutdown_body = main_source[main_source.index('int shutdown_fiber('):main_source.index('void shutdown_safe_process()')]
    shutdown_stub = r'''
#include <atomic>
#include <cassert>
#include <pthread.h>
#include <initializer_list>
#include <cstdio>
#define ENABLE_DISK_CACHE
#define MALLOCDEBUG
#define KLOG_ERR 1
#define klog(...) ((void)0)
const int PROGRAM_QUIT_IMMEDIATE=1, PROGRAM_QUIT_SHUTDOWN=2;
int quit_program_flag=0;
std::atomic<int> destroyed{0}, uses{0};
struct Index {
 ~Index() {++destroyed;}
 void use() {++uses;}
};
Index *dci=nullptr;
struct Cache {void stop_disk() {}} cache;
struct Manager {void shutdown() {}} manager;
struct Config {Manager *gvm=&manager, *dem=nullptr; int default_cache=1, disk_cache=1;} conf;
struct Logger {void close() {}} accessLogger, errorLogger;
struct Program {void deletePid() {}} singleProgram;
namespace kconfig {void shutdown() {}}
bool save_result=false;
bool drain_result=true;
int saves=0;
int clean_saves=0;
bool wait_disk_drain(int) {return drain_result;}
bool saveCacheIndex(bool terminal, bool clean) {assert(terminal); ++saves; if(clean) ++clean_saves; return save_result;}
'''
    shutdown_tests = r'''
pthread_mutex_t gate=PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t ready=PTHREAD_COND_INITIALIZER;
bool resume=false;
Index *pending_owner=nullptr;
void *late_user(void *producer) {
 pthread_mutex_lock(&gate);
 while(!resume) pthread_cond_wait(&ready,&gate);
 pthread_mutex_unlock(&gate);
 assert(destroyed==0 && dci==pending_owner);
 (producer ? dci : pending_owner)->use();
 return nullptr;
}
int main() {
 for (bool result : {false,true}) {
  save_result=result; destroyed=0; uses=0; resume=false;
  dci=new Index; pending_owner=dci;
  // One callback has already captured param->owner. Another producer has not
  // yet read dci. Neither may observe a destroyed or cleared terminal owner.
  pthread_t callback,producer;
  assert(pthread_create(&callback,nullptr,late_user,nullptr)==0);
  assert(pthread_create(&producer,nullptr,late_user,&producer)==0);
  assert(shutdown_fiber(nullptr,0)==0);
  assert(quit_program_flag==PROGRAM_QUIT_SHUTDOWN);
  assert(destroyed==0 && dci==pending_owner);
  pthread_mutex_lock(&gate); resume=true; pthread_cond_broadcast(&ready); pthread_mutex_unlock(&gate);
  assert(pthread_join(callback,nullptr)==0 && pthread_join(producer,nullptr)==0);
  assert(uses==2 && destroyed==0);
  // Only the test's explicit all-producers-joined barrier allows destruction.
  delete dci; dci=nullptr; assert(destroyed==1);
 }
 assert(saves==2);
 assert(clean_saves==2); // drain_result is true, so both terminal closes ask for clean
 puts("production shutdown retains terminal index owner for pending callbacks/producers (failed and successful save)");
}
'''
    cpp.write_text(shutdown_stub + shutdown_body + shutdown_tests)
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-pthread', str(cpp), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, cwd=path)
