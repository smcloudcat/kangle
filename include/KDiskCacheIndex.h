#ifndef KDISKCACHEINDEX_H
#define KDISKCACHEINDEX_H
#include "kasync_worker.h"
#include "KDiskCache.h"
#ifdef ENABLE_DB_DISK_INDEX
#include <atomic>
#include "KMutex.h"
class KHttpObject;
enum ci_operator
{
	ci_add,
	ci_del,
	ci_update,
	ci_close,
	ci_flush,
	ci_load,
	// Only a caller that has stopped/drained all disk writers and scanners
	// may request this; saveCacheIndex() alone does not provide that barrier.
	ci_close_clean
};
class KDiskCacheIndex;
struct diskCacheOperatorParam
{
	KDiskCacheIndex *owner;
	ci_operator op;
	unsigned filename1;
	unsigned filename2;	
	KHttpObjectDbIndex data;
	kgl_auto_cstr url;
};
typedef bool (*loadDiskCacheIndexCallBack) (unsigned filename1, unsigned filename2,const char *url,const char *data,int dataLen);
class KDiskCacheIndex
{
public:
	KDiskCacheIndex();
	virtual ~KDiskCacheIndex();
	void start(ci_operator op,KHttpObject *obj);
	virtual bool create(const char *indexFileName) = 0;
	virtual bool open(const char *indexFileName) = 0;
	virtual INT64 memory_used()
	{
		return 0;
	}
	void work(diskCacheOperatorParam *param);
	bool isShutdown() const { return shutdown_flag.load(); }
	bool hasFailed() const { return failed_flag.load(); }
	bool allWorkedDone()
	{
		// Include producers currently copying/submitting a command. This is only
		// an index-queue observation, not a disk-writer/scanner drain barrier.
		KLocker guard(&admission_mutex);
		return kasync_worker_empty(worker);
	}
	kasync_worker *getWorker()
	{
		return worker;
	}
	virtual void close() = 0;
	int load_count;
protected:
	// Database operations return true only on success.
	bool beginTransaction();
	void fail(const char *operation);
	virtual bool finishCleanShutdown() = 0;
	virtual bool rollback() = 0;
	virtual bool begin() = 0;
	virtual bool commit() = 0;
	virtual bool add(unsigned filename1,unsigned filename2,const char *url,const char *data,int dataLen) = 0;
	virtual bool del(unsigned filename1,unsigned filename2) = 0;
	virtual bool update(unsigned filename1,unsigned filename2,const char *data,int dataLen) = 0;
	virtual bool load(loadDiskCacheIndexCallBack callBack) = 0;
private:
	kasync_worker *worker;
	// kasync may invoke a callback inline when worker creation fails; loading
	// objects can reenter start() on that same thread.
	KReMutex admission_mutex;
	bool terminal_requested;
	int transaction_count;
	std::atomic<bool> shutdown_flag;
	std::atomic<bool> failed_flag;
	bool transaction_active;
	bool flushTransaction();
};
extern KDiskCacheIndex *dci;
#endif
#endif
