#include <string.h>
#include <stdlib.h>
#include <string>

#include "KDiskCache.h"
#include "do_config.h"
#include "directory.h"
#include "cache.h"
#include "KHttpLib.h"
#include "KHttpObject.h"
#include "KHttpObjectHash.h"
#include "kmalloc.h"
#include "KObjectList.h"
#include "http.h"
#include "kfile.h"
#ifdef ENABLE_DB_DISK_INDEX
#include "KDiskCacheIndex.h"
#include "KSqliteDiskCacheIndex.h"
#endif
#ifdef ENABLE_DISK_CACHE
#ifdef LINUX
#include <sys/vfs.h>
#endif

#ifdef ENABLE_BIG_OBJECT_206
static std::list<std::string> partfiles;
static std::map<std::string, bool> partobjs;
#endif
// Owns the synchronous rebuild or queued/running background scan. Atomic
// admission prevents their shared directory bookkeeping from overlapping.
std::atomic<bool> index_progress(false);
index_scan_state_t index_scan_state;
static int load_count = 0;
static INT64 recreate_start_time = 0;
using namespace std;
bool obj_can_disk_cache(KHttpRequest* rq, KHttpObject* obj)
{
	if (KBIT_TEST(rq->ctx.filter_flags, RF_NO_DISK_CACHE)) {
		return false;
	}
	if (KBIT_TEST(obj->index.flags, ANSW_LOCAL_SERVER | FLAG_NO_DISK_CACHE)) {
		return false;
	}
	return cache.IsDiskCacheReady();
}
bool kgl_dc_skip_string(char** hot, int& hotlen)
{
	if (hotlen < (int)sizeof(int)) {
		return false;
	}
	int len;
	kgl_memcpy(&len, *hot, sizeof(int));
	(*hot) += sizeof(int);
	hotlen -= sizeof(int);
	if (len < 0 || len > 131072 || hotlen < len) {
		return false;
	}
	(*hot) += len;
	hotlen -= len;
	return true;
}
bool kgl_dc_skip_string(KFile* file)
{
	int len;
	if (file->read((char*)&len, sizeof(len)) != sizeof(len)) {
		return false;
	}
	return file->seek(len, seekCur);
}
kgl_auto_cstr kgl_dc_read_string(char** hot, int& hotlen, int& len)
{
	if (hotlen < (int)sizeof(int)) {
		len = -1;
		return nullptr;
	}
	kgl_memcpy(&len, *hot, sizeof(int));
	hotlen -= sizeof(int);
	(*hot) += sizeof(int);
	if (len < 0 || len>131072) {
		klog(KLOG_ERR, "string len[%d] is too big\n", len);
		len = -1;
		return nullptr;
	}
	if (hotlen < len) {
		len = -1;
		return nullptr;
	}
	if (len == 0) {
		return nullptr;
	}
	char* buf = (char*)xmalloc(len + 1);
	buf[len] = '\0';
	if (len > 0) {
		kgl_memcpy(buf, *hot, len);
		hotlen -= len;
		(*hot) += len;
	}
	return kgl_auto_cstr(buf);
}
kgl_auto_cstr kgl_dc_read_string(KFile* file, int& len)
{
	if (file->read((char*)&len, sizeof(len)) != sizeof(len)) {
		len = -1;
		return nullptr;
	}
	if (len < 0 || len>131072) {
		len = -1;
		klog(KLOG_ERR, "string len[%d] is too big\n", len);
		return nullptr;
	}
	char* buf = (char*)xmalloc(len + 1);
	buf[len] = '\0';
	if (len > 0 && (int)file->read(buf, len) != len) {
		xfree(buf);
		len = -1;
		return nullptr;
	}
	return kgl_auto_cstr(buf);
}
int kgl_dc_write_string(char* hot, const char* str, int len)
{
	kgl_memcpy(hot, (char*)&len, sizeof(int));
	if (len > 0) {
		kgl_memcpy(hot + sizeof(int), str, len);
	}
	return len + sizeof(int);
}
int kgl_dc_write_string(KBufferFile* file, const char* str, int len)
{
	if (str) {
		if (len == 0) {
			len = (int)strlen(str);
		}
	}
	int ret = file->write((char*)&len, sizeof(len));
	if (len > 0) {
		ret += file->write(str, len);
	}
	return ret;
}
bool read_obj_head(KHttpObjectBody* data, char** hot, int& hotlen)
{

	assert(data->headers == NULL);
	KHttpHeader* last = NULL;
	for (;;) {
		//printf("hotlen=[%d]\n", hotlen);
		int buf_len;
		//printf("before attr hotlen=[%d]\n",hotlen);
		auto buf = kgl_dc_read_string(hot, hotlen, buf_len);
		//printf("after attr before val hotlen=[%d]\n",hotlen);
		if (buf_len == -1) {
			return false;
		}
		if (buf == NULL) {
			if (data->i.has_condition) {
				if (data->i.condition_is_time) {
					if (hotlen < sizeof(time_t)) {
						return false;
					}
					kgl_memcpy(&data->last_modified, *hot, sizeof(time_t));
					(*hot) += sizeof(time_t);
					hotlen -= sizeof(time_t);
				} else {
					int etag_len = -1;
					auto etag = kgl_dc_read_string(hot, hotlen, etag_len);
					if (etag == nullptr || etag_len <= 0) {
						return false;
					}
					data->set_etag(etag.get(), etag_len);
				}
			}
			// Linux direct I/O aligns the serialized header. Only zero padding
			// may remain after the self-describing payload has been decoded.
#ifdef KGL_DISK_CACHE_ALIGN_HEAD
			if (hotlen >= kgl_aio_align_size) {
				return false;
			}
			for (int i = 0; i < hotlen; ++i) {
				if ((*hot)[i] != '\0') {
					return false;
				}
			}
#else
			if (hotlen != 0) {
				return false;
			}
#endif
			return true;
		}
		if (hotlen < sizeof(uint32_t)) {
			return false;
		}

		//printf("val=[%s]\n",val);
		KHttpHeader* header = (KHttpHeader*)xmalloc(sizeof(KHttpHeader));
		if (header == NULL) {
			return false;
		}
		header->next = NULL;
		header->buf = buf.release();
		kgl_memcpy(&header->name_attribute, *hot, sizeof(uint32_t));
		header->buf_cannot_lock = 0;
		header->buf_in_pool = 0;
		header->header_in_pool = 0;
		header->buf_reoffset = 0;
		(*hot) += sizeof(uint32_t);
		hotlen -= sizeof(uint32_t);

		if (!header->name_is_know) {
			if (header->name_len == 0 || header->name_len > MAX_HEADER_ATTR_VAL_SIZE ||
				buf_len <= header->name_len ||
				buf_len - header->name_len - 1 > MAX_HEADER_ATTR_VAL_SIZE) {
				xfree_header(header);
				return false;
			}
			header->val_len = buf_len - header->name_len - 1;
			header->val_offset = header->name_len + 1;
		} else {
			if (header->know_header >= kgl_header_unknow || buf_len > MAX_HEADER_ATTR_VAL_SIZE) {
				klog(KLOG_ERR,"invalid know_header value=[%d]\n",header->know_header);
				xfree_header(header);
				return false;
			}
			header->val_len = buf_len;
			header->val_offset = 0;
		}
		if (last == NULL) {
			data->headers = header;
		} else {
			last->next = header;
		}
		last = header;
	}
}
kgl_auto_cstr getCacheIndexFile()
{
	KStringStream s;
	if (*conf.disk_cache_dir) {
		s << conf.disk_cache_dir;
	} else {
		s << conf.path << "cache" << PATH_SPLIT_CHAR;
	}
	s << "index";
	return s.steal();
}
void get_index_scan_state_filename(KStringBuf& s)
{
	if (*conf.disk_cache_dir) {
		s << conf.disk_cache_dir;
	} else {
		s << conf.path << "cache" << PATH_SPLIT_CHAR;
	}
	s << "index.scan";
}
bool save_index_scan_state()
{
	KStringBuf s;
	get_index_scan_state_filename(s);
	KFile fp;
	if (!fp.open(s.c_str(), fileWrite)) {
		return false;
	}
	index_scan_state_file_t snapshot;
	index_scan_state.store_to(snapshot);
	bool result = true;
	if (sizeof(snapshot) != fp.write((char*)&snapshot, sizeof(snapshot))) {
		result = false;
	}
	fp.close();
	return result;
}
bool load_index_scan_state()
{
	KStringBuf s;
	get_index_scan_state_filename(s);
	KFile fp;
	if (!fp.open(s.c_str(), fileRead)) {
		return false;
	}
	index_scan_state_file_t file;
	bool result = sizeof(file) == fp.read((char*)&file, sizeof(file));
	fp.close();
	if (!result) {
		return false;
	}
	// A corrupt or truncated checkpoint must not seed an out-of-range scan.
	if (file.first_index < 0 || file.first_index > CACHE_DIR_MASK1 ||
		file.second_index < 0 || file.second_index > CACHE_DIR_MASK2) {
		return false;
	}
	index_scan_state.load_from(file);
	return true;
}
int get_index_scan_progress()
{
	return (index_scan_state.first_index.load() * 100) / CACHE_DIR_MASK1;
}
bool saveCacheIndex(bool close_index)
{
	klog(KLOG_ERR, "save cache index now...\n");
#ifdef ENABLE_DB_DISK_INDEX
	if (!dci || dci->isShutdown() || dci->hasFailed()) {
		return false;
	}
#else
	(void)close_index;
#endif
#ifndef NDEBUG
	cache.flush_mem_to_disk();
#endif
	cache.syncDisk();
#ifdef ENABLE_DB_DISK_INDEX
	// Online saves commit metadata without terminating the index. This queue
	// wait is NOT a disk-writer/scanner barrier, including during shutdown.
	// Terminal closes must retain dirty until that lifecycle barrier exists.
	dci->start(close_index ? ci_close : ci_flush, NULL);
	while (!dci->allWorkedDone()) {
		my_msleep(100);
	}
	if (dci->hasFailed() ||
		(close_index ? !dci->isShutdown() :
		 (dci->isShutdown() || cache.is_disk_shutdown()))) {
		return false;
	}
#endif
	klog(KLOG_ERR,"save cache index done.\n");
	return true;
}
cor_result create_http_object2(KHttpObject* obj, char* url, uint32_t flag_encoding, const char* verified_filename)
{
	if (cache.is_disk_terminal()) {
		// The caller still owns the on-disk file; cancellation is not corruption.
		KBIT_CLR(obj->index.flags, FLAG_IN_DISK);
		return cor_cancelled;
	}
	char* vary = strchr(url, '\n');
	if (vary != NULL) {
		*vary = '\0';
		vary++;
	}
	KSafeUrl m_url(new KUrl(true));
	if (!parse_url(url, m_url.get()) || m_url->host == NULL) {
		fprintf(stderr, "cann't parse url[%s]\n", url);
		return cor_failed;
	}
	KBIT_CLR(obj->index.flags, FLAG_IN_MEM);
	KBIT_SET(obj->index.flags, FLAG_IN_DISK);
	assert(obj->uk.url == NULL);
	obj->uk.url = m_url->add_ref();
	obj->uk.url->flag_encoding = flag_encoding;
	if (vary) {
		char* vary_val = strchr(vary, '\n');
		if (vary_val) {
			*vary_val = '\0';
			vary_val++;
			obj->uk.vary = new KVary;
			obj->uk.vary->key = strdup(vary);
			obj->uk.vary->val = strdup(vary_val);
		}
	}
	if (verified_filename) {
		obj->h = cache.hash_url(obj->uk.url);
		if (cache.getHash(obj->h)->FindByFilename(&obj->uk, verified_filename)) {
			KBIT_CLR(obj->index.flags, FLAG_IN_DISK);
			klog(KLOG_NOTICE, "filename [%s] already in cache\n", verified_filename);
			return cor_incache;
		}
	}
	if (KBIT_TEST(obj->index.flags, FLAG_IN_DISK)) {
#ifdef KGL_DISK_CACHE_ALIGN_HEAD
		if (obj->index.head_size != kgl_align(obj->index.head_size, kgl_aio_align_size)) {
			auto url = obj->uk.url->getUrl();
			auto filename = obj->get_filename();
			klog(KLOG_ERR, "disk cache file head_size=[%d] is not align by size=[%d], url=[%s] file=[%s] now dead it.\n", obj->index.head_size, kgl_aio_align_size, url.get(), filename.get());
			KBIT_SET(obj->index.flags, FLAG_DEAD);
		}
#endif
#ifndef ENABLE_BIG_OBJECT_206
		if (KBIT_TEST(obj->index.flags, FLAG_BIG_OBJECT_PROGRESS)) {
			auto url = obj->uk.url->getUrl();
			auto filename = obj->getFileName();
			klog(KLOG_ERR, "disk cache file head_size=[%d] is part file that is not support by now size=[%d], url=[%s] file=[%s]. now dead it.\n", obj->index.head_size, kgl_aio_align_size, url.get(), filename.get());
			KBIT_SET(obj->index.flags, FLAG_DEAD);
		}
#endif
	}
	if (stored_obj(obj, LIST_IN_DISK)) {
		return cor_success;
	}
	KBIT_CLR(obj->index.flags, FLAG_IN_DISK);
	return cache.is_disk_terminal() ? cor_cancelled : cor_failed;
}
cor_result create_http_object(KHttpObject* obj, const char* url, uint32_t flag_encoding, const char* verified_filename)
{
	//printf("url=[%s]\n", url);
	char* buf = strdup(url);
	cor_result ret = create_http_object2(obj, buf, flag_encoding, verified_filename);
	xfree(buf);
	return ret;
}
cor_result create_http_object(KFile* fp, KHttpObject* obj, uint32_t url_flag_encoding, const char* verified_filename = NULL)
{
	int len;
	auto url = kgl_dc_read_string(fp, len);
	if (url == NULL) {
		fprintf(stderr, "read url is NULL\n");
		return cor_failed;
	}
	cor_result ret = create_http_object2(obj, url.get(), url_flag_encoding, verified_filename);
	return ret;
}
int create_file_index(const char* file, void* param)
{
	if (cache.is_disk_terminal()) {
		return 0;
	}
	KStringBuf s;
	cor_result result = cor_failed;
	KHttpObject* obj;
	s << (char*)param << PATH_SPLIT_CHAR << file;
	unsigned f1 = 0;
	unsigned f2 = 0;
	const char* file_name = s.c_str();
	KFile fp;
	if (!fp.open(file_name, fileRead)) {
		fprintf(stderr, "cann't open file[%s]\n", file_name);
		return 0;
	}
	if (recreate_start_time > 0) {
		INT64 t = fp.getCreateTime();
		if (t > recreate_start_time) {
			klog(KLOG_DEBUG, "file [%s] is new file t=%d\n", file_name, (int)(t - recreate_start_time));
			return 0;
		}
	}
	if (strstr(file, ".part")) {
#ifdef ENABLE_BIG_OBJECT_206
		std::string obj_file = file;
		obj_file = obj_file.substr(0, obj_file.size() - 5);
		partfiles.push_back(obj_file);
		return 0;
#endif
		goto failed;
	}
	if (sscanf(file, "%x_%x", &f1, &f2) != 2) {
		goto failed;
	}
	KHttpObjectFileHeader header;
	if (fp.read((char*)&header, sizeof(KHttpObjectFileHeader)) != sizeof(KHttpObjectFileHeader)) {
		fprintf(stderr, "cann't read head size [%s]\n", file_name);
		goto failed;
	}
	if (!is_valide_dc_head_size(header.dbi.index.head_size)) {
		klog(KLOG_ERR, "disk cache [%s] head_size=[%d] is not valide\n", file_name, header.dbi.index.head_size);
		goto failed;
	}
	if (!is_valide_dc_sign(&header)) {
		klog(KLOG_ERR, "disk cache [%s] is not valide file\n", file_name);
		goto failed;
	}
	/*
	if (header.body_complete) {
		klog(KLOG_ERR, "disk cache [%s] is not complete.\n", file_name);
		goto failed;
	}
	*/
	obj = new KHttpObject;
	kgl_memcpy(&obj->index, &header.dbi.index, sizeof(obj->index));
	obj->dk.filename1 = f1;
	obj->dk.filename2 = f2;
#ifdef ENABLE_BIG_OBJECT_206
	if (KBIT_TEST(obj->index.flags, FLAG_BIG_OBJECT_PROGRESS)) {
		partobjs[file] = true;
	}
#endif
	result = create_http_object(&fp, obj, header.dbi.url_flag_encoding, file_name);
	if (result == cor_success) {
#ifdef ENABLE_DB_DISK_INDEX
		if (dci) {
			dci->start(ci_add, obj);
		}
#endif
		load_count++;
	}
	obj->release();
failed:
	fp.close();
	if (result == cor_failed && !cache.is_disk_terminal()) {
		klog(KLOG_NOTICE, "create http object failed,remove file[%s]\n", file_name);
		unlink(file_name);
	}
	return 0;
}
void clean_disk_orphan_files(const char* cache_dir)
{
	//{{ent
#ifdef ENABLE_BIG_OBJECT_206
	std::list<std::string>::iterator it;
	for (it = partfiles.begin(); it != partfiles.end(); it++) {
		if (cache.is_disk_terminal()) {
			break;
		}
		KFile partFile;
		std::map<std::string, bool>::iterator it2 = partobjs.find((*it));
		if (it2 == partobjs.end()) {
			KStringBuf p;
			p << cache_dir << PATH_SPLIT_CHAR << (*it).c_str() << ".part";
			klog(KLOG_DEBUG, "part file [%s] is orphan,now delete it.\n", p.c_str());
			unlink(p.c_str());
		}
	}
	partfiles.clear();
	partobjs.clear();
#endif//}}
}
void recreate_index_dir(const char* cache_dir)
{
	klog(KLOG_NOTICE, "scan cache dir [%s]\n", cache_dir);
	//{{ent
#ifdef ENABLE_BIG_OBJECT_206
	partfiles.clear();
	partobjs.clear();
#endif//}}
	list_dir(cache_dir, create_file_index, (void*)cache_dir);
	clean_disk_orphan_files(cache_dir);
}
/* The scan cursor lives in one shared atomic state, so every checkpoint save
 * publishes exactly the cursor this loop has reached. Passing the cursor by
 * reference would let the checkpoint write a stale value owned by the caller. */
bool recreate_index(const char* path, KTimeMatch* tm = NULL)
{
	KStringBuf s;
	int first = index_scan_state.first_index.load();
	int second = index_scan_state.second_index.load();
	for (;;) {
		// Consume a restart request before publishing any further checkpoint, so
		// a rescan issued during this scan cannot be lost to the next save.
		if (cache.take_scan_restart()) {
			first = 0;
			second = 0;
			index_scan_state.first_index.store(first);
			index_scan_state.second_index.store(second);
			save_index_scan_state();
			continue;
		}
		if (first > CACHE_DIR_MASK1) {
			index_scan_state.first_index.store(first);
			index_scan_state.second_index.store(second);
			return true;
		}
		if (second > CACHE_DIR_MASK2) {
			second = 0;
			first++;
			continue;
		}
		if (cache.is_disk_terminal() || (tm && !tm->checkTime(time(NULL)))) {
			index_scan_state.first_index.store(first);
			index_scan_state.second_index.store(second);
			return false;
		}
		s << path;
		s.add_as_hex(first);
		s << PATH_SPLIT_CHAR;
		s.add_as_hex(second);
		recreate_index_dir(s.c_str());
		s.clear();
		if (cache.is_disk_terminal()) {
			index_scan_state.first_index.store(first);
			index_scan_state.second_index.store(second);
			return false;
		}
		index_scan_state.first_index.store(first);
		index_scan_state.second_index.store(second);
		save_index_scan_state();
		second++;
	}
}
void recreate_index(time_t start_time)
{
	if (cache.is_disk_terminal()) {
		return;
	}
	bool expected = false;
	if (!index_progress.compare_exchange_strong(expected, true)) {
		return;
	}
	recreate_start_time = start_time;
	klog(KLOG_ERR, "now recreate the index file,It may be use more time.Please wait...\n");
	KString path;
	if (*conf.disk_cache_dir) {
		path = conf.disk_cache_dir;
	} else {
		path = conf.path;
		path += "cache";
		path += PATH_SPLIT_CHAR;
	}
	KStringBuf s;
	load_count = 0;
	// A full rebuild starts at the first directory; the shared cursor is the
	// only checkpoint source, so reset it before the loop takes ownership.
	index_scan_state.first_index.store(0);
	index_scan_state.second_index.store(0);
	if (recreate_index(path.c_str(), NULL)) {
		klog(KLOG_ERR, "create index done. total find %d object.\n", load_count);
	} else {
		klog(KLOG_ERR, "create index cancelled. total find %d object.\n", load_count);
	}
	index_progress = false;
}
void init_disk_cache(bool firstTime)
{
	//printf("sizeof(KHttpObjectFileHeader)=%d\n", sizeof(KHttpObjectFileHeader));
#ifdef ENABLE_SQLITE_DISK_INDEX
	if (dci) {
		return;
	}
	index_scan_state.reset();
	load_index_scan_state();
	dci = new KSqliteDiskCacheIndex;
	auto file_name = getCacheIndexFile();
	KStringBuf sqliteIndex;
	//remove old version sqt
	bool remove_old_index = false;
	for (int i = 1; i < CACHE_DISK_VERSION; i++) {
		sqliteIndex << file_name.get() << ".sqt";
		if (i > 1) {
			sqliteIndex << i;
		}
		if (0 == unlink(sqliteIndex.c_str())) {
			remove_old_index = true;
		}
		sqliteIndex.clear();
	}
	if (remove_old_index) {
		rescan_disk_cache();
	}
	sqliteIndex << file_name.get() << ".sqt" << CACHE_DISK_VERSION;
	KFile fp;
	if (fp.open(sqliteIndex.c_str(), fileRead)) {
		fp.close();
		if (dci->open(sqliteIndex.c_str())) {
			dci->start(ci_load, NULL);
		} else {
			// An open failure may be transient. Preserve the only index rather
			// than unlinking it and reporting an empty replacement as usable.
			klog(KLOG_ERR, "disk cache index open failed; disk cache remains disabled\n");
			cache.shutdown_disk(true);
			dci->close();
		}
	} else {
		if (!dci->create(sqliteIndex.c_str())) {
			delete dci;
			dci = NULL;
		}
	}
#else
	index_scan_state.reset();
	load_index_scan_state();
	m_thread.start(NULL, load_cache_index);
#endif
}
void get_disk_base_dir(KWStream& s)
{
	if (*conf.disk_cache_dir) {
		s << conf.disk_cache_dir;
	} else {
		s << conf.path << "cache" << PATH_SPLIT_CHAR;
	}
}
KTHREAD_FUNCTION scan_disk_cache_thread(void* param)
{
	if (cache.is_disk_terminal()) {
		index_progress = false;
		KTHREAD_RETURN;
	}
	KString path;
	if (*conf.disk_cache_dir) {
		path = conf.disk_cache_dir;
	} else {
		path = conf.path;
		path += "cache";
		path += PATH_SPLIT_CHAR;
	}
	if (recreate_index(path.c_str(), &conf.diskWorkTime) &&
		!cache.is_disk_terminal()) {
		index_scan_state.need_index_progress.store(0);
		index_scan_state.last_scan_time.store((long long)time(NULL));
		save_index_scan_state();
	}
	index_progress = false;
	KTHREAD_RETURN;
}
void scan_disk_cache()
{
	if (cache.is_disk_shutdown()) {
		return;
	}
	bool expected = false;
	if (!index_progress.compare_exchange_strong(expected, true)) {
		return;
	}
	// Read scanner-owned state only after admission, not in a check/set gap.
	if (!index_scan_state.need_index_progress.load() ||
		!conf.diskWorkTime.checkTime(time(NULL))) {
		index_progress = false;
		return;
	}
	// Ownership transfers to the queued callback only on successful submit.
	// A callback queued just before terminal stop cancels at its entry gate.
	if (!kthread_pool_start(scan_disk_cache_thread, NULL)) {
		index_progress = false;
	}
}

void rescan_disk_cache()
{
	// A scan already admitted in this process owns the cursor updates. Ask it to
	// restart instead of writing a reset that its next checkpoint would overwrite.
	if (index_progress.load()) {
		cache.request_scan_restart();
		return;
	}
	index_scan_state.first_index.store(0);
	index_scan_state.second_index.store(0);
	index_scan_state.need_index_progress.store(1);
	save_index_scan_state();
}
bool get_disk_size(INT64& total_size, INT64& free_size) {
	KStringBuf path;
	get_disk_base_dir(path);
#if defined(_WIN32)
	ULARGE_INTEGER FreeBytesAvailable, TotalNumberOfBytes, TotalNumberOfFreeBytes;
	if (!GetDiskFreeSpaceEx(path.c_str(), &FreeBytesAvailable, &TotalNumberOfBytes, &TotalNumberOfFreeBytes)) {
		return false;
	}
	total_size = TotalNumberOfBytes.QuadPart;
	free_size = FreeBytesAvailable.QuadPart;
	return true;
#elif defined(LINUX)
	struct statfs buf;
	if (statfs(path.c_str(), &buf) != 0) {
		return false;
	}
	total_size = (INT64)buf.f_blocks * (INT64)buf.f_bsize;
	free_size = (INT64)buf.f_bsize * (INT64)buf.f_bavail;
	return true;
#endif
	return false;
}
INT64 get_need_free_disk_size(int used_radio)
{
	if (used_radio >= 98) {
		used_radio = 98;
	}
	if (used_radio <= 0) {
		used_radio = 1;
	}
	INT64 total_size = 0;
	INT64 free_size = 0;
	if (!get_disk_size(total_size, free_size)) {
		return 0;
	}
	INT64 min_free_size = total_size * (100 - used_radio) / 100;
	return min_free_size - free_size;
}
#endif
