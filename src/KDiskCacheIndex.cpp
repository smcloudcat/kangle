#include "KDiskCacheIndex.h"
#include "KHttpObject.h"
#include "KCache.h"
#ifdef ENABLE_DB_DISK_INDEX
#define AUTO_FLUSH_COUNT   10000
KDiskCacheIndex *dci = NULL;
bool loadDiskCacheIndex(unsigned filename1, unsigned filename2, const char *url,const char *data,int dataLen)
{
	if (!url || !data || dataLen!=sizeof(KHttpObjectDbIndex)) {
		klog(KLOG_ERR,"disk cache index contains invalid object metadata\n");
		return false;
	}
	KHttpObjectDbIndex db_index;
	kgl_memcpy(&db_index, data, sizeof(db_index));
	KHttpObject *obj = new KHttpObject;
	obj->dk.filename1 = filename1;
	obj->dk.filename2 = filename2;
	kgl_memcpy(&obj->index, &db_index.index,sizeof(obj->index));
	cor_result result = create_http_object(obj,url,db_index.url_flag_encoding);
	if (result==cor_success) {
		dci->load_count++;
	}
	obj->release();
	return result == cor_success || result == cor_incache;
}
kev_result diskCacheIndexCallBack(void *data,int msec)
{
	diskCacheOperatorParam *param = (diskCacheOperatorParam *)data;
	param->owner->work(param);
	delete param;
	return kev_ok;
}
KDiskCacheIndex::KDiskCacheIndex()
{
	worker = kasync_worker_init(1, 0);
	load_count = 0;
	shutdown_flag = false;
	failed_flag = false;
	terminal_requested = false;
	transaction_count = 0;
	transaction_active = false;
}
KDiskCacheIndex::~KDiskCacheIndex()
{
	kasync_worker_release(worker);
}
void KDiskCacheIndex::fail(const char *operation)
{
	klog(KLOG_ERR, "disk cache index %s failed; disabling disk cache index\n", operation);
	failed_flag = true;
	shutdown_flag = true;
	cache.shutdown_disk(true);
	if (transaction_active) {
		if (!rollback()) {
			klog(KLOG_ERR, "disk cache index rollback failed\n");
		}
		transaction_active = false;
	}
	// Keep the failed batch count for diagnostics; never report it committed.
	close();
}
bool KDiskCacheIndex::beginTransaction()
{
	if (!begin()) {
		fail("begin");
		return false;
	}
	transaction_active = true;
	return true;
}
bool KDiskCacheIndex::flushTransaction()
{
	if (!commit()) {
		fail("commit");
		return false;
	}
	transaction_active = false;
	transaction_count = 0;
	return true;
}
void KDiskCacheIndex::work(diskCacheOperatorParam *param)
{
	// Failure is terminal for this instance. Drain queued work without reopening
	// a partial/stale index or racing the worker's owner lifetime.
	if (shutdown_flag) {
		return;
	}
	if (param->op == ci_close || param->op == ci_close_clean) {
		if (transaction_active && !flushTransaction()) {
			return;
		}
		// Closing the index queue alone does not drain disk I/O or scanners.
		// Only an explicitly ordered clean close can certify this snapshot.
		shutdown_flag = true;
		cache.shutdown_disk(true);
		if (param->op == ci_close_clean && !finishCleanShutdown()) {
			fail("clean shutdown marker");
			return;
		}
		if (param->op == ci_close) {
			klog(KLOG_ERR, "disk cache index closed without disk-writer barrier; dirty marker retained; offline verified rebuild required (manual recovery TODO)\n");
		}
		close();
		return;
	}
	if (param->op == ci_load) {
		cache.shutdown_disk(true);
		if (!load(loadDiskCacheIndex)) {
			fail("load");
			return;
		}
		if (beginTransaction()) {
			cache.shutdown_disk(false);
		}
		return;
	}
	if (!transaction_active && !beginTransaction()) {
		return;
	}
	if (param->op == ci_flush || transaction_count >= AUTO_FLUSH_COUNT) {
		if (transaction_count > 0 &&
			(!flushTransaction() || !beginTransaction())) {
			return;
		}
		if (param->op == ci_flush) {
			return;
		}
	}
	bool result;
	const char *operation;
	switch (param->op) {
	case ci_add:
		operation = "add";
		result = param->url.get() && add(param->filename1,param->filename2,param->url.get(),(char *)&param->data,sizeof(param->data));
		break;
	case ci_update:
		operation = "update";
		result = update(param->filename1,param->filename2,(char *)&param->data,sizeof(param->data));
		break;
	case ci_del:
		operation = "delete";
		result = del(param->filename1,param->filename2);
		break;
	default:
		return;
	}
	if (!result) {
		fail(operation);
		return;
	}
	transaction_count++;
}
void KDiskCacheIndex::start(ci_operator op,KHttpObject *obj)
{
	// Serialize the entire producer-side copy and submission with terminal
	// admission. Once a close command is queued, no later command may follow it,
	// even while the worker is still processing earlier commands. Do not set
	// shutdown_flag here: work() must execute the already admitted prefix first.
	KLocker guard(&admission_mutex);
	if (terminal_requested || shutdown_flag.load()) {
		return;
	}
	diskCacheOperatorParam *param = new diskCacheOperatorParam();
	param->owner = this;
	param->op = op;
	switch (op) {
	case ci_add:
		param->url = get_obj_url_key(obj,NULL);
	case ci_update:
		param->filename1 = obj->dk.filename1;
		param->filename2 = obj->dk.filename2;
		param->data.url_flag_encoding = obj->uk.url->flag_encoding;
		kgl_memcpy(&param->data.index,&obj->index,sizeof(param->data.index));
		break;
	case ci_del:
		param->filename1 = obj->dk.filename1;
		param->filename2 = obj->dk.filename2;
		break;
	case ci_close:
	case ci_close_clean:
	case ci_load:
	case ci_flush:
		break;
	default:
		delete param;
		return;
	}
	if (op == ci_close || op == ci_close_clean) {
		terminal_requested = true;
	}
	kasync_worker_start(worker, param, diskCacheIndexCallBack);
}
#endif
