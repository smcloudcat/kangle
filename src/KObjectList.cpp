#include <vector>
#include "KHttpObjectHash.h"
#include "KObjectList.h"
#include "cache.h"
#include "KReg.h"
#ifdef ENABLE_DB_DISK_INDEX
#include "KDiskCacheIndex.h"
#endif
#include "kmalloc.h"
#include "KCache.h"
#define CLEAN_CACHE		0
#define DROP_DEAD		1
#define MAX_LOCK_MOVE_SIZE 1
#define MAX_CLEAN_DEAD_COUNT 1024

KObjectList::KObjectList()
{
	l_head = l_end = NULL;
	this->list_state = 0;
	cache_model = CLEAN_CACHE;
}
void KObjectList::add(KHttpObject *m_list)
{	 
	assert(m_list->list_state == LIST_IN_NONE);
	m_list->list_state = list_state;
	if (l_end == NULL) {
		l_end = m_list;
		l_head = m_list;
		m_list->lnext = NULL;
		m_list->lprev = NULL;
	} else {
		l_end->lnext = m_list;
		m_list->lprev = l_end;
		l_end = m_list;
		l_end->lnext = NULL;
	}
	// A request completing after purge can refresh its LRU position, or a
	// pending disk write can move the entry. Keep it in the dead prefix.
	if (KBIT_TEST(m_list->index.flags, FLAG_DEAD)) {
		dead(m_list);
	}
#ifndef NDEBUG
	checkList();
#endif
}
#ifdef ENABLE_DISK_CACHE
#if 0
int KObjectList::save_disk_index(KFile *fp)
{
	int save_count = 0;
	KHttpObject *obj = l_end;
	while(obj){
		if(KBIT_TEST(obj->index.flags,FLAG_IN_DISK)){
			if(!obj->saveIndex(fp)){
				return -1;
			}
			save_count++;
		}
		obj = obj->lprev;
	}
	return save_count;
}
#endif
void KObjectList::swap_all_obj()
{
	KCache::MoveGuard move_guard(cache);
	if (!move_guard.entered()) {
		return;
	}
	KBufferFile bf;
	cache.lock();
	KHttpObject *obj = l_head;
	while (obj) {
		if (!KBIT_TEST(obj->index.flags, FLAG_DEAD)) {
			obj->swapout(&bf,true);
		}
		obj = obj->lnext;
	}
	cache.unlock();
}
#endif
void KObjectList::remove(KHttpObject *m_list)
{
	assert(m_list->list_state == this->list_state);
	if (m_list == l_head){
		l_head = l_head->lnext;
	}
	if (m_list == l_end) {
		l_end = m_list->lprev;
	}
	if (m_list->lnext){
		m_list->lnext->lprev = m_list->lprev;
	}
	if (m_list->lprev){
		m_list->lprev->lnext = m_list->lnext;
	}
#ifndef NDEBUG	
	m_list->list_state = LIST_IN_NONE;
	checkList();
#endif
}
void KObjectList::dump_refs_obj(std::stringstream &s)
{
	int max_dump = 50;
	KHttpObject *obj = l_head;
	while (obj) {
		if (obj->refs>1) {
			s << obj->refs << " " << obj->uk.url->host << obj->uk.url->path;
			if (obj->uk.url->param) {
				s << "?" << obj->uk.url->param;
			}
			s << "\r\n";
			if (max_dump--<=0) {
				break;
			}
		}
		obj = obj->lnext;
	}
}
void KObjectList::dead(KHttpObject *m_list)
{
	assert(m_list->list_state == this->list_state);
	cache_model = DROP_DEAD;
	if (m_list == l_head) {
		return;
	}
	if (m_list == l_end) {
		l_end = m_list->lprev;
	}
	if (m_list->lnext) {
		m_list->lnext->lprev = m_list->lprev;
	}
	if (m_list->lprev) {
		m_list->lprev->lnext = m_list->lnext;
	}
	l_head->lprev = m_list;
	m_list->lnext = l_head;
	l_head = m_list;
	l_head->lprev = NULL;
#ifndef NDEBUG
	checkList();
#endif
}
#ifdef MALLOCDEBUG
void KObjectList::free_all_cache()
{
	KHttpObject *obj = l_head;
	while (obj) {
		assert(obj->refs==1);
		KHttpObject *next = obj->lnext;
		KBIT_CLR(obj->index.flags,FLAG_IN_DISK);
		cache.objHash[obj->h].remove(obj);
		obj->release();
		obj = next;
	}
}
#endif
void KObjectList::dead_all_obj()
{
	cache_model = DROP_DEAD;
	KHttpObject *obj = l_head;
	while (obj) {
		obj->Dead();
		obj = obj->lnext;
	}
}
void KObjectList::dead_count(int &count)
{
	cache_model = DROP_DEAD;
	KHttpObject *obj = l_head;
	while (obj && count>0) {
		obj->Dead();
		obj = obj->lnext;
		count--;
	}
}
int KObjectList::move(KBufferFile *bf, int64_t begin_msec,INT64 m_size,bool swapout_flag)
{
	// Keep admission until every raw pointer in the temporary batch has been
	// processed, including swapout_result() and its final release(). Other
	// purge/clean operations can reorder dead objects but do not remove them.
	KCache::MoveGuard move_guard(cache);
	if (!move_guard.entered()) {
		return 0;
	}
	bool is_dead = true;
	int dead_obj_count = 0;
	int scanned = 0, referenced = 0, selected = 0;
	const auto started = kgl_monotonic_msec();
	cache.lock();
	const auto acquired = kgl_monotonic_msec();
	if (m_size<=0 && cache_model==CLEAN_CACHE) {
		cache.unlock();
		return 0;
	}
	KTempHttpObject *thead = NULL;
	KHttpObject * obj = l_head;
	while (obj) {
		scanned++;
		if (obj->getRefs() > 1) {
			referenced++;
			obj = obj->lnext;
			continue;
		}
		is_dead = (KBIT_TEST(obj->index.flags,FLAG_DEAD)>0);
		if (m_size <= 0 && is_dead) {
			if (dead_obj_count++ > MAX_CLEAN_DEAD_COUNT) {
				//一次性最大清理死亡物件，防止点清理所有缓存时，而卡住非常长的时间
				break;
			}
		}
		if (!is_dead && m_size <= 0) {
			// A referenced entry or a batch skipped at recheck still needs
			// another pass, even if no new purge arrives and we're under quota.
			if (referenced == 0 && !thead) {
				cache_model = CLEAN_CACHE;
			}
			break;
		}
		KTempHttpObject *to = new KTempHttpObject;
		selected++;
		to->decSize = obj->index.head_size;
		if (!swapout_flag || (obj->data && obj->data->i.type == MEMORY_OBJECT)) {
			//磁盘缓存清理或者是内存交换大物件
			to->decSize += obj->index.content_length;
		}
		if (swapout_flag && KBIT_TEST(obj->index.flags, FLAG_NO_DISK_CACHE)) {
			//标记为不使用磁盘缓存的，直接dead
			is_dead = true;
		}
		m_size -= to->decSize;
		//加入到临时链表中
		to->next = thead;
		thead = to;
		assert(obj->list_state == this->list_state);
		to->obj = obj;
		to->is_dead = is_dead;		
		obj = obj->lnext;
	}
	cache.unlock();
	//实际发生磁盘IO
	int count = 0, moved = 0;
	INT64 moved_bytes = 0;
	while (thead) {
		KTempHttpObject *tnext = thead->next;
		KHttpObject *obj = thead->obj;
		/* The batch was built while holding the cache lock, but it does yielding
		 * I/O afterwards. Re-validate each entry under the owning hash lock right
		 * before the I/O: if a request has acquired it meanwhile, leave it for a
		 * later round instead of rewriting a live object. Setting evicting under
		 * that lock stops new readers from acquiring it for the duration. */
		{
			KMutex *hash_lock = &cache.objHash[obj->h].lock;
			hash_lock->Lock();
			if (obj->getRefs() > 1 || obj->list_state != this->list_state) {
				hash_lock->Unlock();
				delete thead;
				thead = tnext;
				continue;
			}
			obj->set_evicting(true);
			hash_lock->Unlock();
		}
		count++;
		int gc_used_msec = (int)(kgl_monotonic_msec() - begin_msec);
		// Completion consumes the batch entry. Only count its estimated size
		// when the object actually left this list, including memory-to-disk moves.
		const auto bytes = thead->decSize;
		bool left_list;
		if (swapout_flag && !cache.is_disk_shutdown() && !thead->is_dead) {
			left_list = swapout(thead, bf,gc_used_msec);
		} else {
			left_list = swapout_result(thead, gc_used_msec, false);
		}
		if (left_list) {
			moved++;
			moved_bytes += bytes;
		}
		thead = tnext;
	}
	klog(KLOG_DEBUG, "cache move list=%d scanned=%d referenced=%d selected=%d recheck_skipped=%d "
		"moved=%d moved_estimate_bytes=" INT64_FORMAT " scan_lock_wait_ms=" INT64_FORMAT " elapsed_ms=" INT64_FORMAT "\n",
		list_state, scanned, referenced, selected, selected - count, moved, moved_bytes,
		acquired - started, kgl_monotonic_msec() - started);
	return count;
}
bool KObjectList::swapout(KTempHttpObject *thead, KBufferFile *bf,int gc_used_msec)
{
#ifdef ENABLE_DISK_CACHE
	if (bf == NULL) {
		bf = new KBufferFile;
	}
	bool result = thead->obj->swapout(bf,gc_used_msec > GC_SLEEP_MSEC);
#else
	bool result = false;
#endif
	return swapout_result(thead, gc_used_msec,result);
}
bool KObjectList::swapout_result(KTempHttpObject *thead,int gc_used_msec,bool result)
{
	KMutex * lock = NULL;
	KHttpObject *obj = thead->obj;
	cache.lock();
	cache.clean_blocked = (gc_used_msec > (GC_SLEEP_MSEC + 5000));
#ifdef ENABLE_DISK_CACHE
	if (result) {
		KMutex* hash_lock = &cache.objHash[obj->h].lock;
		hash_lock->Lock();
		lock = obj->getLock();
		lock->Lock();
		KBIT_SET(obj->index.flags, FLAG_IN_DISK);
		const bool moved = obj->list_state == this->list_state && obj->refs <= 1;
		if (moved) {
			remove(obj);
			KBIT_CLR(obj->index.flags, FLAG_IN_MEM);
			cache.objHash[obj->h].DecMemObjectSize(obj);
			cache.objList[LIST_IN_DISK].add(obj);
			delete obj->data;
			obj->data = NULL;
		}
		// The object stays reachable either way, so release readers again.
		obj->set_evicting(false);
		lock->Unlock();
		hash_lock->Unlock();
		cache.unlock();
		delete thead;
		return moved;
	}
#endif
	bool removed_result = false;
	lock = &cache.objHash[obj->h].lock;
	lock->Lock();
	//这里为什么要判断一下list_state呢？
	//因为有可能在中间，obj被其它请求使用，如调用swap_in而改变了list_state.
	if (obj->list_state == this->list_state && obj->getRefs() <= 1) {
		remove(obj);
		removed_result = cache.objHash[obj->h].remove(obj);
		cache.count--;
	}
	obj->set_evicting(false);
	lock->Unlock();
	cache.unlock();
	if (removed_result) {
		obj->release();
	}
	delete thead;
	return removed_result;
}
int KObjectList::clean_cache(KReg *reg,int flag)
{
	KHttpObject *obj = l_head;
	int result = 0;
	while (obj) {
		KHttpObject *next = obj->lnext;
		if (!KBIT_TEST(obj->index.flags,FLAG_DEAD)) {
			KStringBuf url;
			if (obj->uk.url->GetUrl(url) && reg->match(url.c_str(),url.size(),flag)>0) {
				result++;
				obj->Dead();
				dead(obj);
			}
		}
		obj = next;
	}
	return result;
}
void KObjectList::getSize(INT64 &csize,INT64 &cdsiz)
{
	KHttpObject *obj = l_head;
	while (obj) {
		if (KBIT_TEST(obj->index.flags,FLAG_IN_MEM)) {
			csize += obj->index.content_length + obj->index.head_size;			
		}
		if (KBIT_TEST(obj->index.flags,FLAG_IN_DISK)) {
			cdsiz += obj->index.content_length + obj->index.head_size;
		}		
		obj = obj->lnext;
	}
}
