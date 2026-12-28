#ifndef KCACHE_H_22
#define KCACHE_H_22
#include "global.h"
#include <atomic>
#include "KMutex.h"
#include "KHttpObject.h"
#include "KObjectList.h"
#include "kselector.h"
#include "kmalloc.h"
#ifdef ENABLE_DB_DISK_INDEX
#include "KDiskCacheIndex.h"
#endif
#include "KHttpObjectHash.h"
extern volatile uint32_t disk_file_base;
void handle_purge_object(KHttpObject *obj,void *param);
void handle_cache_info(KHttpObject *obj,void *param);
struct KCacheInfo
{
	INT64 mem_size;
	INT64 disk_size;
	int mem_count;
	int disk_count;
};

class KCache
{
public:
	KCache();
	void init(bool firstTime = false);
	void rate(KHttpObject *obj)
	{
		if (obj->in_cache == 0) {
			return;
		}
		lock();
		assert(obj->list_state != LIST_IN_NONE);
		objList[obj->list_state].remove(obj);
		if (KBIT_TEST(obj->index.flags, FLAG_IN_MEM)) {
			objList[LIST_IN_MEM].add(obj);
		}
		else {
			objList[LIST_IN_DISK].add(obj);
		}
		unlock();
#ifdef ENABLE_DB_DISK_INDEX
		/*
		if (KBIT_TEST(obj->index.flags, FLAG_IN_DISK) &&
			dci &&
			dci->getWorker()->getQueue()<1024) {
			dci->start(ci_updateLast, obj);
		}
		*/
#endif
	}
	//obj
	void dead(KHttpObject *obj,const char *file,int line)
	{
		if (obj->in_cache == 0) {
			return;
		}
		klog(KLOG_DEBUG, "dead obj=[%p] from [%s:%d]\n", obj, file, line);
		cacheLock.Lock();
		assert(obj->list_state != LIST_IN_NONE);
		obj->Dead();
		objList[obj->list_state].dead(obj);
		cacheLock.Unlock();
	}
	KHttpObject * find(KHttpRequest *rq, u_short url_hash)
	{
		return objHash[url_hash].get(rq);
	}
	void iterator(objHandler handler, void *param);
	bool add(KHttpObject *obj, int list_state)
	{
		if (obj->h == HASH_SIZE) {
			obj->h = hash_url(obj->uk.url);
		}
		assert(obj->in_cache == 0);		
		cacheLock.Lock();
		if (clean_blocked || (list_state == LIST_IN_DISK && is_disk_terminal())) {
			cacheLock.Unlock();
			//klog(KLOG_INFO, "clean_blocked add to cache failed\n");
			return false;
		}
		obj->in_cache = 1;
		if (!objHash[obj->h].put(obj)) {
			obj->in_cache = 0;
			cacheLock.Unlock();
			return false;
		}
		objList[list_state].add(obj);
		count++;
		cacheLock.Unlock();
		return true;
	}
#ifdef ENABLE_DISK_CACHE
#if 0
	int save_disk_index(KFile *fp)
	{
		int save_count = 0;
		lock();
		for (int i = 1; i >= 0; i--) {
			int this_save_count = objList[i].save_disk_index(fp);
			if (this_save_count == -1) {
				break;
			}
			save_count += this_save_count;
		}
		unlock();
		return save_count;
	}
#endif
#endif
	void flush_mem_to_disk()
	{
		KBufferFile bf;
		objList[LIST_IN_MEM].move(&bf,kgl_monotonic_msec(),1, true);
	}
	bool check_count_limit(INT64 maxMemSize)
	{
		int max_count = int(maxMemSize / 1024);
		cacheLock.Lock();
		clean_blocked= false;
		int cache_count = count;
		if (cache_count <= max_count) {
			cacheLock.Unlock();
			return false;
		}
		const int target = cache_count - max_count;
		int remaining = target;
		objList[LIST_IN_DISK].dead_count(remaining);
		objList[LIST_IN_MEM].dead_count(remaining);
		cacheLock.Unlock();
		klog(KLOG_ERR, "cache count limit target=%d visited=%d remaining=%d\n", target, target - remaining, remaining);
		return true;
	}
	void flush(int64_t last_msec,INT64 maxMemSize,INT64 maxDiskSize,bool disk_is_radio)
	{
		INT64 total_size = 0;
		INT64 kill_mem_size=0,kill_disk_size =0;
		INT64 total_disk_size = 0;
		int disk_clean_count = 0;
		katom_inc((void *)&disk_file_base);
		check_count_limit(maxMemSize);
		int mem_count = 0, disk_count = 0;
		getSize(total_size, total_disk_size,mem_count,disk_count);
		kill_mem_size = total_size - maxMemSize;
		int memory_clean_count = objList[LIST_IN_MEM].move(&bf, last_msec,kill_mem_size, true);
#ifdef ENABLE_DISK_CACHE
		if (disk_is_radio) {
			kill_disk_size = get_need_free_disk_size((int)(maxDiskSize));
		} else {
			kill_disk_size = total_disk_size - maxDiskSize;
			INT64 kill_percent_disk_size = get_need_free_disk_size(95);
			if (kill_percent_disk_size > kill_disk_size) {
				//最大不超过磁盘95%
				kill_disk_size = kill_percent_disk_size;
			}
		}
		disk_clean_count = objList[LIST_IN_DISK].move(&bf, last_msec,kill_disk_size, false);
		if (disk_clean_count == 0 && kill_disk_size > 0) {
			//disk list不够，则从mem list删除
			disk_clean_count = objList[LIST_IN_MEM].move(&bf, last_msec, kill_disk_size, false);
			klog(KLOG_INFO, "clean disk list count is zero,now clean it from memory list.\n");
		}
#endif
		klog(KLOG_DEBUG, "cache flush memory_target_bytes=" INT64_FORMAT " memory_processed=%d "
			"disk_target_bytes=" INT64_FORMAT " disk_processed=%d elapsed_ms=" INT64_FORMAT "\n",
			kill_mem_size > 0 ? kill_mem_size : 0, memory_clean_count,
			kill_disk_size > 0 ? kill_disk_size : 0, disk_clean_count, kgl_monotonic_msec() - last_msec);
		return;
	}
	void getSize(INT64 &memSize,INT64 &diskSize,int &mem_count,int &disk_count)
	{
		int i;
		for (i = 0; i < HASH_SIZE; i++) {
			objHash[i].getSize(memSize, diskSize,mem_count,disk_count);
		}
	}
#ifdef MALLOCDEBUG
	void freeAllObject()
	{
		// Debug shutdown must not free an active move's raw-pointer batch.
		// Do not wait here: its fiber may need this same selector to resume.
		MoveGuard move_guard(*this);
		if (!move_guard.entered()) {
			return;
		}
		for (int i=0;i<2;i++) {
			objList[i].free_all_cache();
		}
	}
#endif
	int getCount()
	{
		return count;
	}
	int clean_cache(KReg *reg,int flag)
	{
		int result = 0;
		cacheLock.Lock();
		for (int i=0;i<2;i++) {
			result += objList[i].clean_cache(reg,flag);
		}
		cacheLock.Unlock();
		return result;
	}
	int clean_cache(KUrl *url,bool wide)
	{
		int count = 0;
		for (int i=0;i<HASH_SIZE;i++) {
			count += objHash[i].purge(url,wide,handle_purge_object,NULL);
		}
		return count;
	}
	bool IsCleanBlocked()
	{
		return clean_blocked;
	}
	int get_cache_info(KUrl*url,bool wide,KCacheInfo *ci)
	{
		int count = 0;
		for (int i=0;i<HASH_SIZE;i++) {
			count += objHash[i].purge(url,wide,handle_cache_info,ci);
		}
		return count;
	}
	void dead_all_obj()
	{
		cacheLock.Lock();
		for(int i=0;i<2;i++){
			objList[i].dead_all_obj();
		}
		cacheLock.Unlock();
	}
	void syncDisk()
	{
		cacheLock.Lock();
#ifdef ENABLE_DB_DISK_INDEX
		for (int i=0;i<2;i++) {
			KHttpObject *obj = objList[i].getHead();
			while (obj) {
				if (KBIT_TEST(obj->index.flags,FLAG_IN_DISK) && obj->dc_index_update) {
					obj->dc_index_update = 0;
					if (dci && obj->data) {
						dci->start(ci_update,obj);
					}
				}
				obj = obj->lnext;
			}
		}
#endif
		cacheLock.Unlock();
	}
	bool IsDiskCacheReady()
	{
		if (is_disk_shutdown()) {
			return false;
		}
		if (clean_blocked) {
			return false;
		}
#ifdef ENABLE_DB_DISK_INDEX
		if (dci == NULL) {
			return false;
		}
#endif
		return true;
	}
	bool is_disk_shutdown()
	{
		return disk_shutdown.load() != disk_enabled;
	}
	void shutdown_disk(bool shutdown_flag)
	{
		// Loading/creating an index may finish after process shutdown starts.
		// A temporary disable/enable must never reopen the terminal gate.
		int state = disk_shutdown.load();
		while (state != disk_terminal &&
			!disk_shutdown.compare_exchange_weak(state,
				shutdown_flag ? disk_disabled : disk_enabled)) {
		}
	}
	bool is_disk_terminal()
	{
		return disk_shutdown.load() == disk_terminal;
	}
	void stop_disk()
	{
		// Serialize with disk-object publication, but not yielding disk I/O.
		// Admission only: existing writers/scanners/unlinks still need draining.
		cacheLock.Lock();
		disk_shutdown.store(disk_terminal);
		cacheLock.Unlock();
	}
	/* Disk cache file I/O admission. A producer enters before it can create,
	 * truncate, write or unlink a cache file, and leaves only after the file
	 * mutation and its index submission are complete. A clean index marker may
	 * be published only when this reaches zero after admission was stopped, so
	 * the marker can never cover a later writer, unlink or index row. */
	void disk_io_enter()
	{
		disk_io_count.fetch_add(1, std::memory_order_acq_rel);
	}
	void disk_io_leave()
	{
		disk_io_count.fetch_sub(1, std::memory_order_acq_rel);
	}
	bool is_disk_io_idle() const
	{
		return disk_io_count.load(std::memory_order_acquire) == 0;
	}
	// A scanner owns admission for its whole lifetime. A rescan requested while
	// it runs must restart that scan from the first directory; otherwise the
	// scanner's next checkpoint silently overwrites the reset cursors. This flag
	// only covers scans admitted in this process (cross-process rescan still
	// relies on the persisted state file and is not a drain contract).
	void request_scan_restart()
	{
		scan_restart.store(true);
	}
	bool take_scan_restart()
	{
		return scan_restart.exchange(false);
	}
	void UpdateVary(KHttpObject *obj, KVary *vary);
	KHttpObjectHash *getHash(u_short h)
	{
		return &objHash[h];
	}
	u_short hash_url(KUrl *url) {
#ifdef MULTI_HASH
        u_short res = 0;
        res = string_hash(url->host,1);
        res = string_hash(url->path, res) & HASH_MASK;
        return res;
#else
        return 0;
#endif
}
	friend class KObjectList;
private:
	// A move batch retains raw pointers while doing yielding disk I/O. Admit
	// only one batch across both lists; never hold an OS mutex across that I/O.
	// A concurrent/reentrant caller skips this round rather than blocking the
	// selector thread that may be needed to resume the active batch.
	class MoveGuard
	{
	public:
		explicit MoveGuard(KCache &owner) : owner(owner), acquired(false)
		{
			owner.lock();
			if (!owner.move_in_progress) {
				owner.move_in_progress = true;
				acquired = true;
			}
			owner.unlock();
		}
		~MoveGuard()
		{
			if (acquired) {
				owner.lock();
				owner.move_in_progress = false;
				owner.unlock();
			}
		}
		bool entered() const { return acquired; }
	private:
		MoveGuard(const MoveGuard &);
		MoveGuard &operator=(const MoveGuard &);
		KCache &owner;
		bool acquired;
	};
	void lock()
	{
		cacheLock.Lock();
	}
	void unlock()
	{
		cacheLock.Unlock();
	}
	volatile bool clean_blocked;
	enum { disk_enabled = 0, disk_disabled = 1, disk_terminal = 2 };
	std::atomic<int> disk_shutdown;
	std::atomic<bool> scan_restart;
	std::atomic<int> disk_io_count;
	int count;
	int mem_count;
	int disk_count;
	bool move_in_progress; // protected by cacheLock, including admission/release
	KMutex cacheLock;
	KObjectList objList[2];
	KHttpObjectHash objHash[HASH_SIZE];
	KBufferFile bf;
};
extern KCache cache;
#endif
