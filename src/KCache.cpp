#include "KCache.h"
KCache cache;
void init_cache() {
	cache.init();
}
KCache::KCache() : disk_shutdown(disk_disabled), scan_restart(false), disk_io_count(0)
{
	count = 0;
	mem_count = 0;
	disk_count = 0;
	clean_blocked = false;
	move_in_progress = false;
}
void KCache::init(bool firstTime)
{
	if (firstTime) {
		//for(u_short i=0;i<HASH_SIZE;i++){
			//objHash[i].id = i;
		//}
		for(unsigned char i=0;i<2;i++){
			objList[i].list_state = i;
		}
	}
#ifdef ENABLE_DISK_CACHE
	if (conf.disk_cache>0) {
		init_disk_cache(firstTime);
	}
#endif
}
void KCache::UpdateVary(KHttpObject *obj, KVary *vary)
{
	objHash[obj->h].UpdateVary(obj, vary);
}
int KCache::clean_cache(KUrl *url, bool wide)
{
	const auto mark = [](KHttpObject *obj, void *param) {
		obj->Dead();
		static_cast<KObjectList *>(param)[obj->list_state].dead(obj);
	};
	int matched = 0;
	for (int i = 0; i < HASH_SIZE; ++i) {
		// Match the insertion/removal lock order. The callback runs under
		// the hash lock, so it cannot acquire the list lock itself.
		cacheLock.Lock();
		matched += objHash[i].purge(url, wide, mark, objList);
		cacheLock.Unlock();
	}
	return matched;
}
void handle_cache_info(KHttpObject *obj,void *param)
{
	KCacheInfo *ci = (KCacheInfo *)param;
	obj->CountSize(ci->mem_size,ci->disk_size,ci->mem_count,ci->disk_count);
}
