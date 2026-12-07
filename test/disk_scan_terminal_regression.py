"""Compile production cache publication and scanner cancellation paths.
Mutex/hash/filesystem/time adapters expose deterministic terminal interleavings.
This is not a real disk-I/O drain, full server shutdown, or restart test.
"""
import pathlib
import subprocess
import sys
import tempfile

if sys.flags.optimize:
    raise SystemExit('disk scan regression requires assertions; do not use -O or PYTHONOPTIMIZE')

ROOT = pathlib.Path(__file__).resolve().parents[1]
header = (ROOT / 'include/KCache.h').read_text(encoding='utf-8')
source = (ROOT / 'src/KDiskCache.cpp').read_text(encoding='utf-8')
index_source = (ROOT / 'src/KDiskCacheIndex.cpp').read_text(encoding='utf-8')

def function(text, marker):
    start = text.index(marker)
    opening = text.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]

methods = '\n'.join(function(header, marker) for marker in (
    '\tbool add(', '\tbool is_disk_shutdown()', '\tvoid shutdown_disk(',
    '\tbool is_disk_terminal()', '\tvoid stop_disk()',
    '\tvoid request_scan_restart()', '\tbool take_scan_restart()'))
state = header[header.index('\tenum { disk_enabled'):header.index('\tint count;')]
enum_source = (ROOT / 'include/KDiskCache.h').read_text(encoding='utf-8')
enum_start = enum_source.index('enum cor_result')
result_enum = enum_source[enum_start:enum_source.index('};', enum_start) + 2]

stub = r'''
#include <atomic>
#include <cassert>
#include <cstdio>
#include <cstring>
#include <cstdlib>
#include <string>
#include <pthread.h>
#include <ctime>
#include <list>
#include <map>
#define ENABLE_BIG_OBJECT_206
std::list<std::string> partfiles;
std::map<std::string,bool> partobjs;
using INT64 = long long;
#define KLOG_NOTICE 1
#define KLOG_ERR 2
#define KLOG_DEBUG 3
#define klog(level, ...) ((void)std::snprintf(log_buffer,sizeof(log_buffer),__VA_ARGS__))
char log_buffer[256];
const int kgl_aio_align_size=512;
#define KBIT_TEST(v,b) ((v)&(b))
#define KBIT_CLR(v,b) ((v)&=~(b))
#define KBIT_SET(v,b) ((v)|=(b))
#define kgl_memcpy memcpy
#define FLAG_IN_DISK 1
#define FLAG_IN_MEM 2
#define FLAG_BIG_OBJECT_PROGRESS 4
#define FLAG_DEAD 8
#define LIST_IN_MEM 0
#define LIST_IN_DISK 1
#define HASH_SIZE 1
#define CACHE_DIR_MASK1 1
#define CACHE_DIR_MASK2 1
#define PATH_SPLIT_CHAR '/'
#define fileRead 0
#define KTHREAD_FUNCTION void
#define KTHREAD_RETURN return
bool pause_put=false, putting=false, resume_put=false;
pthread_mutex_t gate=PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t changed=PTHREAD_COND_INITIALIZER;
struct Mutex {pthread_mutex_t value=PTHREAD_MUTEX_INITIALIZER; std::atomic<int> attempts{0};
 void Lock(){pthread_mutex_lock(&gate);++attempts;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);pthread_mutex_lock(&value);}
 void Unlock(){pthread_mutex_unlock(&value);}
 ~Mutex(){pthread_mutex_destroy(&value);}};
struct Url {char *host=(char*)"host"; unsigned flag_encoding=0; Url(bool){}
 Url *add_ref(){return this;}};
struct KUrl : Url {KUrl(bool b):Url(b){} KUrl *add_ref(){return this;}
 struct Text {const char *get(){return "url";}}; Text getUrl(){return {};}};
struct KSafeUrl {KUrl *value; explicit KSafeUrl(KUrl *v):value(v){}
 KUrl *get(){return value;} KUrl *operator->(){return value;}};
void stop_during_parse();
bool parse_url(char *, KUrl *) {stop_during_parse();return true;}
struct KVary {char *key,*val;};
struct KHttpObject {unsigned h=HASH_SIZE; int in_cache=0;
 struct {int flags; unsigned head_size;} index{};
 KUrl::Text getFileName(){return {}; }
 struct {KUrl *url=nullptr; KVary *vary=nullptr;} uk;
 struct {unsigned filename1,filename2;} dk;
 void release(){assert(!(index.flags&FLAG_IN_DISK) || in_cache); delete this;}};
struct Hash {int puts=0; bool put(KHttpObject *) {
 pthread_mutex_lock(&gate);
 if(pause_put){putting=true; pthread_cond_broadcast(&changed);
 while(!resume_put)pthread_cond_wait(&changed,&gate);}
 ++puts; pthread_mutex_unlock(&gate); return true;}
 bool FindByFilename(void *,const char *){return false;}};
struct List {int adds=0; void add(KHttpObject *){++adds;}};
'''
cache = ('struct KCache {\n' + state + '\nMutex cacheLock; bool clean_blocked=false; '
         'int count=0; Hash objHash[HASH_SIZE]; List objList[2];\n'
         'KCache():disk_shutdown(disk_disabled),scan_restart(false){}\n'
         'unsigned hash_url(KUrl *){return 0;} Hash *getHash(unsigned){return &objHash[0];}\n'
         + methods + '\n} cache;\n')
scanner_stub = r'''
bool stop_in_parse=false;
void stop_during_parse(){if(stop_in_parse)cache.stop_disk();}
bool stored_obj(KHttpObject *o,int list){return cache.add(o,list);}
struct KStringBuf {std::string s; template<class T>KStringBuf &operator<<(T t){s+=t;return *this;}
 const char *c_str(){return s.c_str();} void clear(){s.clear();}
 void add_as_hex(int n){s+=char('0'+n);}};
using KString=std::string;
bool pause_time=false, time_entered=false, resume_time=false;
struct KTimeMatch {bool allowed=true; bool checkTime(time_t){
 pthread_mutex_lock(&gate);
 if(pause_time){time_entered=true;pthread_cond_broadcast(&changed);
  while(!resume_time)pthread_cond_wait(&changed,&gate);}
 pthread_mutex_unlock(&gate);return allowed;}};
struct {const char *disk_cache_dir="cache/",*path=""; KTimeMatch diskWorkTime;} conf;
struct {std::atomic<int> first_index{0};std::atomic<int> second_index{0};
 std::atomic<int> need_index_progress{1};std::atomic<long long> last_scan_time{0};} index_scan_state;
std::atomic<bool> index_progress(false);
int saves=0,dirs=0,opens=0,unlinks=0,stops_in_dir=0;
INT64 recreate_start_time=0;
int load_count=0;
bool save_index_scan_state(){++saves;return true;}
struct KHttpObjectFileHeader {struct {decltype(KHttpObject::index) index; unsigned url_flag_encoding;} dbi;};
struct KFile {~KFile(){} bool open(const char *,int){++opens;return true;}
 int read(char *b,int n){memset(b,0,n);return n;} void close(){} INT64 getCreateTime(){return 0;}};
bool is_valide_dc_head_size(unsigned){return true;}
bool is_valide_dc_sign(KHttpObjectFileHeader *){return true;}
int unlink(const char *){++unlinks;return 0;}
'''
create = function(source, 'cor_result create_http_object2(')
file_stub = r'''
bool stop_in_create=false;
cor_result create_http_object(KFile *,KHttpObject *obj,unsigned,const char *file){
 if(stop_in_create)cache.stop_disk();
 char url[]="http://host";
 return create_http_object2(obj,url,0,file);}
bool pause_dir=false, dir_entered=false, resume_dir=false;
int pause_at=0;
void recreate_index_dir(const char *){
 pthread_mutex_lock(&gate);
 ++dirs;if(pause_dir&&(pause_at==0||dirs==pause_at)){dir_entered=true;pthread_cond_broadcast(&changed);
  while(!resume_dir)pthread_cond_wait(&changed,&gate);}
 pthread_mutex_unlock(&gate);
 if(stops_in_dir)cache.stop_disk();}
int submissions=0;bool submit_ok=true;void (*queued_scan)(void *)=nullptr;
bool kthread_pool_start(void (*callback)(void *),void *){
 ++submissions;if(submit_ok)queued_scan=callback;return submit_ok;}
'''
loops = function(source, 'bool recreate_index(const char* path,')
rebuild = function(source, 'void recreate_index(time_t start_time)')
thread = function(source, 'KTHREAD_FUNCTION scan_disk_cache_thread(')
scan = function(source, 'void scan_disk_cache()')
rescan = function(source, 'void rescan_disk_cache()')
assert 'extern std::atomic<bool> index_progress;' in enum_source
assert 'std::atomic<bool> index_progress(false);' in source
file_index = function(source, 'int create_file_index(')
orphan_cleanup = function(source, 'void clean_disk_orphan_files(')
load = function(index_source, 'bool loadDiskCacheIndex(')
# The load callback shares the production cor_result contract, including cancellation.
load_stub = r'''
struct KHttpObjectDbIndex {decltype(KHttpObject::index) index; unsigned url_flag_encoding;};
struct {int load_count=0;} index_owner;
auto *dci=&index_owner;
cor_result load_result=cor_cancelled;
cor_result create_http_object(KHttpObject *obj,const char *,unsigned){
 if(load_result==cor_success)obj->in_cache=1;
 else obj->index.flags&=~FLAG_IN_DISK;
 return load_result;}
'''
tests = r'''
struct AddArgs {KCache *c; KHttpObject *o; bool result=false;};
void *add(void *p){auto *a=(AddArgs*)p;a->result=a->c->add(a->o,LIST_IN_DISK);return nullptr;}
void *stop(void *p){((KCache*)p)->stop_disk();return nullptr;}
int main(){
 {KCache local;KHttpObject obj;assert(local.is_disk_shutdown()&&!local.is_disk_terminal());
  assert(local.add(&obj,LIST_IN_DISK));assert(local.count==1);}
 for(int i=0;i<50;++i){
  KCache local;KHttpObject obj,late,memory;AddArgs a;a.c=&local;a.o=&obj;
  pthread_t producer,stopper;pause_put=true;putting=false;resume_put=false;
  assert(pthread_create(&producer,nullptr,add,&a)==0);
  pthread_mutex_lock(&gate);while(!putting)pthread_cond_wait(&changed,&gate);pthread_mutex_unlock(&gate);
  assert(pthread_create(&stopper,nullptr,stop,&local)==0);
  pthread_mutex_lock(&gate);while(local.cacheLock.attempts<2)pthread_cond_wait(&changed,&gate);
  assert(!local.is_disk_terminal());resume_put=true;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);
  assert(pthread_join(producer,nullptr)==0);assert(pthread_join(stopper,nullptr)==0);pause_put=false;
  assert(a.result&&local.count==1&&local.objHash[0].puts==1);
  assert(!local.add(&late,LIST_IN_DISK)&&!late.in_cache&&local.count==1);
  assert(local.add(&memory,LIST_IN_MEM));local.shutdown_disk(false);assert(local.is_disk_terminal());
 }
 // A queued scanner may first execute only after terminal stop.
 cache.stop_disk();index_progress=true;scan_disk_cache_thread(nullptr);
 assert(!index_progress&&dirs==0&&saves==0&&index_scan_state.need_index_progress.load()==1);
 KHttpObject obj;obj.index.flags=FLAG_IN_DISK;char url[]="http://host";
 assert(create_http_object2(&obj,url,0,nullptr)==cor_cancelled);
 assert(!(obj.index.flags&FLAG_IN_DISK)&&cache.count==0);
 assert(create_file_index("1_2",(void*)"cache")==0&&opens==0&&unlinks==0);
 partfiles.push_back("orphan");clean_disk_orphan_files("cache");
 assert(unlinks==0&&partfiles.empty()&&partobjs.empty());
 // Use a separate process mode below for mid-directory cancellation.
 KHttpObjectDbIndex data{};
 for(auto result:{cor_cancelled,cor_failed,cor_incache,cor_success}){
  load_result=result;assert(loadDiskCacheIndex(1,2,"url",(const char*)&data,sizeof(data))==
   (result==cor_success||result==cor_incache));}
 assert(index_owner.load_count==1);
 puts("production terminal publication/scanner/load-cancellation tests passed (50 mutex interleavings; adapters, not drain)");
}
'''
mid_tests = r'''
int main(){
 cache.shutdown_disk(false);stops_in_dir=1;
 index_progress=true;scan_disk_cache_thread(nullptr);
 assert(cache.is_disk_terminal()&&!index_progress&&dirs==1&&saves==0);
 assert(index_scan_state.need_index_progress.load()==1&&index_scan_state.last_scan_time==0);
 puts("production scanner stops mid-directory without recording completion");
}
'''
file_tests = r'''
int main(){
 cache.shutdown_disk(false);stop_in_parse=true;
 assert(create_file_index("1_2",(void*)"cache")==0);
 assert(cache.is_disk_terminal()&&opens==1&&unlinks==0&&load_count==0&&cache.count==0);
 puts("production scanner cancellation preserves valid existing file without publish/unlink");
}
'''
normal_tests = r'''
int main(){
 // Initial loading is temporarily disabled, not terminal: preserve startup publication.
 assert(cache.is_disk_shutdown()&&!cache.is_disk_terminal());
 KHttpObject obj;char url[]="http://host";
 assert(create_http_object2(&obj,url,0,nullptr)==cor_success&&obj.in_cache);
 cache.shutdown_disk(false);index_progress=true;scan_disk_cache_thread(nullptr);
 assert(!index_progress&&dirs==4&&saves==5);
 assert(index_scan_state.need_index_progress.load()==0&&index_scan_state.last_scan_time>0);
 partfiles.push_back("orphan");partfiles.push_back("owned");partobjs["owned"]=true;
 clean_disk_orphan_files("cache");assert(unlinks==1&&partfiles.empty()&&partobjs.empty());
 puts("production nonterminal load publication and complete scanner checkpoint remain functional");
}
'''
rebuild_tests = r'''
int main(){
 cache.shutdown_disk(false);stops_in_dir=1;recreate_index((time_t)123);
 assert(cache.is_disk_terminal()&&!index_progress&&dirs==1&&saves==0);
 assert(index_scan_state.need_index_progress.load()==1&&index_scan_state.last_scan_time==0);
 assert(strstr(log_buffer,"cancelled")&& !strstr(log_buffer,"done"));
 puts("production synchronous rebuild reports cancellation instead of completion");
}
'''
time_window_tests = r'''
int main(){
 cache.shutdown_disk(false);conf.diskWorkTime.allowed=false;
 index_progress=true;scan_disk_cache_thread(nullptr);
 assert(!cache.is_disk_terminal()&&!index_progress&&dirs==0&&saves==0);
 assert(index_scan_state.need_index_progress.load()==1&&index_scan_state.last_scan_time==0);
 conf.diskWorkTime.allowed=true;index_progress=true;scan_disk_cache_thread(nullptr);
 assert(!index_progress&&dirs==4&&saves==5&&index_scan_state.need_index_progress.load()==0);
 puts("production scan time-window pause remains resumable, not terminal cancellation");
}
'''
restart_tests = r'''
void *scan_entry(void *){scan_disk_cache_thread(nullptr);return nullptr;}
int main(){
 cache.shutdown_disk(false);
 // Idle rescan publishes the reset checkpoint immediately.
 index_scan_state.first_index.store(1);index_scan_state.second_index.store(1);
 index_scan_state.need_index_progress.store(0);
 rescan_disk_cache();
 assert(index_scan_state.first_index.load()==0&&index_scan_state.second_index==0);
 assert(index_scan_state.need_index_progress.load()==1&&saves==1);

 // A rescan requested while this process owns the scan must restart it from
 // the first directory instead of being overwritten by the next checkpoint.
 saves=0;dirs=0;index_scan_state.first_index.store(0);index_scan_state.second_index.store(0);
 index_scan_state.need_index_progress.store(1);index_scan_state.last_scan_time.store(0);
 index_progress=true;pause_dir=true;pause_at=2;dir_entered=false;resume_dir=false;
 pthread_t owner;assert(pthread_create(&owner,nullptr,scan_entry,nullptr)==0);
 pthread_mutex_lock(&gate);while(!dir_entered)pthread_cond_wait(&changed,&gate);pthread_mutex_unlock(&gate);
 // The first directory was checkpointed; rescan must not write its own state.
 assert(dirs==2&&saves==1);
 rescan_disk_cache();
 assert(saves==1);
 pthread_mutex_lock(&gate);resume_dir=true;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);
 assert(pthread_join(owner,nullptr)==0);pause_dir=false;pause_at=0;
 // Second directory completes, then the restart rewinds and all four run again.
 assert(dirs==6&&saves==8);
 assert(!index_progress&&index_scan_state.need_index_progress.load()==0);
 assert(index_scan_state.last_scan_time>0);
 puts("production rescan during an admitted scan restarts from the first directory");
}
'''
admission_tests = r'''
void *background_entry(void *){scan_disk_cache();return nullptr;}
void *rebuild_entry(void *){recreate_index((time_t)123);return nullptr;}
int main(){
 cache.shutdown_disk(false);
 // Hold the first real scan entry in its time predicate. The second entry
 // must not read scanner-owned state, submit work, or overlap a rebuild.
 for(int i=0;i<50;++i){
  index_scan_state.first_index.store(0);index_scan_state.second_index.store(0);
  index_scan_state.need_index_progress.store(1);pause_time=true;time_entered=false;resume_time=false;
  pthread_t owner;assert(pthread_create(&owner,nullptr,background_entry,nullptr)==0);
  pthread_mutex_lock(&gate);while(!time_entered)pthread_cond_wait(&changed,&gate);pthread_mutex_unlock(&gate);
  assert(index_progress);int before=submissions,old_dirs=dirs;
  scan_disk_cache();recreate_index((time_t)999);
  assert(submissions==before&&dirs==old_dirs&&recreate_start_time==0);
  pthread_mutex_lock(&gate);resume_time=true;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);
  assert(pthread_join(owner,nullptr)==0);pause_time=false;
  assert(index_progress&&submissions==before+1&&queued_scan);
  // Successful submission owns admission even before callback starts.
  scan_disk_cache();recreate_index((time_t)999);assert(submissions==before+1&&dirs==old_dirs);
  queued_scan(nullptr);assert(!index_progress&&dirs==old_dirs+4);
 }
 // The synchronous entry also owns the same gate throughout directory I/O.
 index_scan_state.need_index_progress.store(1);pause_dir=true;dir_entered=false;resume_dir=false;
 pthread_t owner;assert(pthread_create(&owner,nullptr,rebuild_entry,nullptr)==0);
 pthread_mutex_lock(&gate);while(!dir_entered)pthread_cond_wait(&changed,&gate);pthread_mutex_unlock(&gate);
 int before=submissions;assert(index_progress&&recreate_start_time==123);
 scan_disk_cache();recreate_index((time_t)999);assert(submissions==before&&recreate_start_time==123);
 pthread_mutex_lock(&gate);resume_dir=true;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);
 assert(pthread_join(owner,nullptr)==0);pause_dir=false;assert(!index_progress);
 // Failed submission, time-window refusal and no-work each release admission.
 submit_ok=false;scan_disk_cache();assert(!index_progress&&submissions==before+1);
 submit_ok=true;conf.diskWorkTime.allowed=false;scan_disk_cache();assert(!index_progress&&submissions==before+1);
 conf.diskWorkTime.allowed=true;index_scan_state.need_index_progress.store(0);
 scan_disk_cache();assert(!index_progress&&submissions==before+1);
 index_scan_state.need_index_progress.store(1);scan_disk_cache();assert(index_progress&&submissions==before+2);
 // Queued-before-stop admission cancels without scan I/O, and does not reopen.
 int old_dirs=dirs;cache.stop_disk();queued_scan(nullptr);
 assert(!index_progress&&dirs==old_dirs&&index_scan_state.need_index_progress.load()==1);
 scan_disk_cache();recreate_index((time_t)999);assert(!index_progress&&submissions==before+2);
 puts("production atomic scan admission: 50 competing entries, queued ownership, sync/async exclusion, submit failure/retry, cancellation passed (adapters, not I/O drain)");
}
'''
with tempfile.TemporaryDirectory(prefix='kangle-scan-terminal-') as directory:
    path = pathlib.Path(directory)
    for name, main in [('publication', tests), ('mid-scan', mid_tests), ('file-cancel', file_tests), ('normal', normal_tests), ('rebuild-cancel', rebuild_tests), ('time-window', time_window_tests), ('restart', restart_tests), ('admission', admission_tests)]:
        cpp, binary = path / (name + '.cpp'), path / (name + '.exe')
        cpp.write_text('\n'.join((stub, result_enum, cache, scanner_stub, create,
                                  file_stub, file_index, orphan_cleanup, loops, rebuild, thread, scan, rescan, load_stub, load, main)), encoding='utf-8')
        subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                        '-UNDEBUG', '-pthread', str(cpp), '-o', str(binary)], check=True, timeout=60)
        subprocess.run([str(binary)], check=True, timeout=30)
