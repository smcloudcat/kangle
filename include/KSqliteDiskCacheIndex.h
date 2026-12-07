#ifndef KSQLITEDISKCACHEINDEX_H
#define KSQLITEDISKCACHEINDEX_H
#include "KDiskCacheIndex.h"
#ifdef ENABLE_SQLITE_DISK_INDEX
#include "sqlite3.h"
#include "klog.h"
class KSqliteDiskCacheIndex : public KDiskCacheIndex
{
public:
	KSqliteDiskCacheIndex()
	{
		db = NULL;
		fileName = NULL;
	}
	~KSqliteDiskCacheIndex()
	{
		close();
		if (fileName) {
			xfree(fileName);
		}
	}
	void close()
	{
		if (db) {
			int ret = sqlite3_close(db);
			if (ret == SQLITE_OK) {
				db = NULL;
			} else {
				klog(KLOG_ERR, "disk cache index close failed (sqlite=%d)\n", ret);
			}
		}
	}
	bool begin();
	bool commit();
	bool rollback();
	bool create(const char *indexFileName);
	bool open(const char *indexFileName);
	INT64 memory_used();
protected:
	bool finishCleanShutdown();
	bool add(unsigned filename1,unsigned filename2,const char *url,const char *data,int dataLen);
	bool del(unsigned filename1,unsigned filename2);
	bool update(unsigned filename1,unsigned filename2,const char *buf,int len);
	
	bool load(loadDiskCacheIndexCallBack callBack);
private:
	bool acquireDirtyMarker();
	bool check();
	bool setting();
	sqlite3 *db;
	char *fileName;
};
#endif
#endif
