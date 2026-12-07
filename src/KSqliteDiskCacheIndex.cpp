#include "KSqliteDiskCacheIndex.h"
#include "KHttpLib.h"
#include "KCache.h"
#include "utils.h"

#ifdef ENABLE_SQLITE_DISK_INDEX
#define CREATE_SQL "CREATE TABLE [cache] ([f1] INTEGER  NULL,[f2] INTEGER  NULL,[url] VARCHAR(1024)  NULL,[data] BLOB  NULL,PRIMARY KEY ([f1],[f2]))"
static int sqliteBusyHandle(void *,int count)
{
	if (count>20) {
		return 0;
	}
	my_msleep(100);
	return 1;
}
// Log only fixed operation names and numeric codes, never SQL/data/paths.
static bool sqliteIndexResult(const char *operation, int result, int expected)
{
	if (result == expected) {
		return true;
	}
	klog(KLOG_ERR, "disk cache index %s failed (sqlite=%d)\n", operation, result);
	return false;
}
static bool sqliteIndexFinish(sqlite3_stmt *stmt, int result)
{
	bool ok = sqliteIndexResult("step", result, SQLITE_DONE);
	int finalResult = sqlite3_finalize(stmt);
	return sqliteIndexResult("finalize", finalResult, SQLITE_OK) && ok;
}
bool KSqliteDiskCacheIndex::create(const char *fileName)
{
	cache.shutdown_disk(true);
	if (this->fileName==NULL) {
		this->fileName = strdup(fileName);
		if (this->fileName == NULL) {
			klog(KLOG_ERR, "disk cache index create allocation failed\n");
			return false;
		}
	}
	assert(db==NULL);
	int ret = sqlite3_open(fileName,&db);
	if (!sqliteIndexResult("create open", ret, SQLITE_OK) || db==NULL) {
		close();
		return false;
	}
	sqlite3_stmt *stmt = NULL;
	ret = sqlite3_prepare(db,CREATE_SQL,-1,&stmt,NULL);
	if (!sqliteIndexResult("create prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		close();
		return false;
	}
	if (!sqliteIndexFinish(stmt, sqlite3_step(stmt))) {
		close();
		return false;
	}
	if (!setting() || !sqliteIndexResult("create marker", sqlite3_exec(db,
		"CREATE TABLE cache_index_state (id INTEGER PRIMARY KEY CHECK(id=1), clean INTEGER NOT NULL CHECK(clean IN (0,1)));"
		"INSERT INTO cache_index_state VALUES(1,0)", NULL, NULL, NULL), SQLITE_OK)) {
		close();
		return false;
	}
	// The initial dirty marker is durable before any cache file can change.
	// A newly created index is not followed by ci_load at startup.
	if (!beginTransaction()) {
		return false;
	}
	cache.shutdown_disk(false);
	return true;
}
bool KSqliteDiskCacheIndex::load(loadDiskCacheIndexCallBack callBack)
{
	// An integrity failure is not proof that unlink/recreate/rescan succeeded.
	// Preserve the database and let the worker disable disk cache on failure.
	if (!check()) {
		return false;
	}
	const char *sql = "select f1,f2,url,data from cache";
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare(db,sql,-1,&stmt,NULL);
	if (!sqliteIndexResult("load prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	bool valid = true;
	while (SQLITE_ROW == (ret = sqlite3_step(stmt))) {
		unsigned f1 = (unsigned)sqlite3_column_int(stmt, 0);
		unsigned f2 = (unsigned)sqlite3_column_int(stmt, 1);
		const char *url = (const char *)sqlite3_column_text(stmt,2);
		int dataLen = sqlite3_column_bytes(stmt,3);
		const char *data = (const char *)sqlite3_column_blob(stmt,3);
		if (url == NULL || data == NULL || dataLen != sizeof(KHttpObjectDbIndex)) {
			klog(KLOG_ERR, "disk cache index contains an invalid row\n");
			valid = false;
			break;
		}
		if (!callBack(f1,f2,url,data,dataLen)) {
			klog(KLOG_ERR, "disk cache index object load failed\n");
			valid = false;
			break;
		}
	}
	return sqliteIndexFinish(stmt, ret) && valid;
}
INT64 KSqliteDiskCacheIndex::memory_used()
{
	return sqlite3_memory_used();
}
bool KSqliteDiskCacheIndex::check()
{
	if (db==NULL) {
		klog(KLOG_ERR, "disk cache index integrity check has no database\n");
		return false;
	}
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare(db,"PRAGMA integrity_check(1)",-1,&stmt,NULL);
	if (!sqliteIndexResult("integrity prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	bool result = false;
	ret = sqlite3_step(stmt);
	if (sqliteIndexResult("integrity step", ret, SQLITE_ROW)) {
		const char *msg = (const char *)sqlite3_column_text(stmt,0);
		result = msg && strcasecmp(msg,"ok")==0;
		if (!result) {
			klog(KLOG_ERR,"disk cache index integrity check failed\n");
		}
	}
	int finalResult = sqlite3_finalize(stmt);
	return sqliteIndexResult("integrity finalize", finalResult, SQLITE_OK) && result;
}
bool KSqliteDiskCacheIndex::open(const char *fileName)
{
	cache.shutdown_disk(true);
	if (this->fileName==NULL) {
		this->fileName = strdup(fileName);
		if (this->fileName == NULL) {
			klog(KLOG_ERR, "disk cache index open allocation failed\n");
			return false;
		}
	}
	if (db==NULL) {
		int ret = sqlite3_open_v2(fileName,&db,SQLITE_OPEN_READWRITE,NULL);
		if (!sqliteIndexResult("open", ret, SQLITE_OK) || db==NULL) {
			close();
			return false;
		}
	}
	// Never create a replacement on an open failure (including a missing file).
	// The dirty claim is committed before ci_load or any disk cache writes.
	if (!setting() || !acquireDirtyMarker()) {
		close();
		return false;
	}
	return true;
}
bool KSqliteDiskCacheIndex::add(unsigned filename1,unsigned filename2,const char *url,const char *data,int dataLen)
{
	if (db==NULL) {
		return false;
	}
	/* a rescan can add a file whose row already exists; keep the newest data. */
	const char *sql = "insert or replace into cache (f1,f2,url,data) values (?,?,?,?)";
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare(db,sql,-1,&stmt,NULL);
	if (!sqliteIndexResult("add prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	ret = sqlite3_bind_int(stmt,1,filename1);
	if (ret == SQLITE_OK) ret = sqlite3_bind_int(stmt,2,filename2);
	if (ret == SQLITE_OK) ret = sqlite3_bind_text(stmt,3,url,-1,NULL);
	if (ret == SQLITE_OK) ret = sqlite3_bind_blob(stmt,4,data,dataLen,NULL);
	if (!sqliteIndexResult("add bind", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	return sqliteIndexFinish(stmt, sqlite3_step(stmt));
}
bool KSqliteDiskCacheIndex::del(unsigned filename1,unsigned filename2)
{
	if (db==NULL) {
		return false;
	}
	const char *sql = "delete from cache where f1=? and f2=?";
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare(db,sql,-1,&stmt,NULL);
	if (!sqliteIndexResult("delete prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	ret = sqlite3_bind_int(stmt,1,filename1);
	if (ret == SQLITE_OK) ret = sqlite3_bind_int(stmt,2,filename2);
	if (!sqliteIndexResult("delete bind", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	return sqliteIndexFinish(stmt, sqlite3_step(stmt));
}
bool KSqliteDiskCacheIndex::update(unsigned filename1,unsigned filename2,const char *data,int dataLen)
{
	if (db==NULL) {
		return false;
	}
	const char *sql = "update cache set data=? where f1=? and f2=?";
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare(db,sql,-1,&stmt,NULL);
	if (!sqliteIndexResult("update prepare", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	ret = sqlite3_bind_blob(stmt,1,data,dataLen,NULL);
	if (ret == SQLITE_OK) ret = sqlite3_bind_int(stmt,2,filename1);
	if (ret == SQLITE_OK) ret = sqlite3_bind_int(stmt,3,filename2);
	if (!sqliteIndexResult("update bind", ret, SQLITE_OK)) {
		sqlite3_finalize(stmt);
		return false;
	}
	return sqliteIndexFinish(stmt, sqlite3_step(stmt));
}
bool KSqliteDiskCacheIndex::begin()
{
	return db && sqliteIndexResult("begin", sqlite3_exec(db,"BEGIN",NULL,NULL,NULL), SQLITE_OK);
}
bool KSqliteDiskCacheIndex::commit()
{
	return db && sqliteIndexResult("commit", sqlite3_exec(db,"COMMIT",NULL,NULL,NULL), SQLITE_OK);
}
bool KSqliteDiskCacheIndex::rollback()
{
	return db && sqliteIndexResult("rollback", sqlite3_exec(db,"ROLLBACK",NULL,NULL,NULL), SQLITE_OK);
}
bool KSqliteDiskCacheIndex::acquireDirtyMarker()
{
	// A legacy index without this table is not a proven current snapshot.
	// The conditional UPDATE is an atomic claim; never reset an existing dirty
	// marker on startup, even when integrity_check reports a valid SQLite DB.
	if (!sqliteIndexResult("claim dirty marker", sqlite3_exec(db,
		"UPDATE cache_index_state SET clean=0 WHERE id=1 AND clean=1",
		NULL,NULL,NULL), SQLITE_OK) || sqlite3_changes(db) != 1) {
		klog(KLOG_ERR, "disk cache index dirty, legacy or marker unavailable; disabled and preserved; offline verified rebuild required; do not clear marker manually (recovery TODO)\n");
		return false;
	}
	return true;
}
bool KSqliteDiskCacheIndex::finishCleanShutdown()
{
	// Called only by the ordered worker close, after the final batch COMMIT.
	// Keep this separate from close(): rollback/destruction must stay dirty.
	return db && sqlite3_get_autocommit(db) && sqliteIndexResult("clean marker",
		sqlite3_exec(db,"UPDATE cache_index_state SET clean=1 WHERE id=1 AND clean=0",
		NULL,NULL,NULL), SQLITE_OK) && sqlite3_changes(db) == 1;
}
bool KSqliteDiskCacheIndex::setting()
{
	if (!db || !sqliteIndexResult("busy handler", sqlite3_busy_handler(db,sqliteBusyHandle,NULL), SQLITE_OK)) {
		return false;
	}
	// Do not alter the application's SQLite defaults or add per-CRUD flushes.
	// Refuse unsafe durability settings rather than trusting a non-durable
	// marker. These read-only PRAGMAs run once before the session claim.
	sqlite3_stmt *stmt = NULL;
	int ret = sqlite3_prepare_v2(db,"PRAGMA synchronous",-1,&stmt,NULL);
	bool durable = ret == SQLITE_OK && sqlite3_step(stmt) == SQLITE_ROW &&
		sqlite3_column_int(stmt,0) >= 2;
	durable = sqlite3_finalize(stmt) == SQLITE_OK && durable;
	stmt = NULL;
	ret = sqlite3_prepare_v2(db,"PRAGMA journal_mode",-1,&stmt,NULL);
	bool journal = ret == SQLITE_OK && sqlite3_step(stmt) == SQLITE_ROW;
	if (journal) {
		const char *mode = (const char *)sqlite3_column_text(stmt,0);
		journal = mode && strcasecmp(mode,"off") != 0 && strcasecmp(mode,"memory") != 0;
	}
	journal = sqlite3_finalize(stmt) == SQLITE_OK && journal;
	if (!durable || !journal) {
		klog(KLOG_ERR, "disk cache index durability settings unsafe; disabled and preserved\n");
	}
	return durable && journal;
}
#endif
