#ifndef KFILESTREAM_H
#define KFILESTREAM_H
#include "KHttpStream.h"
#include "KFileName.h"
#include "kfiber.h"
#ifndef _WIN32
#include <fcntl.h>
#endif
class KFileStream : public KWStream {
public:
	bool open(const char *str,fileModel model=fileWrite)
	{
		return fp.open(str, model);
	}
	// Adopt the exclusively created handle without reopening the pathname.
	bool open_exclusive(const char* str)
	{
		if (fp.opened()) {
			return false;
		}
#ifdef _WIN32
		FILE_HANDLE handle = CreateFileA(str, GENERIC_WRITE, 0, NULL, CREATE_NEW,
			FILE_ATTRIBUTE_NORMAL, NULL);
#else
		FILE_HANDLE handle = ::open(str, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
#endif
		if (!kflike(handle)) {
			return false;
		}
		fp.setHandle(handle);
		return true;
	}
	int write(const char *buf, int len) override
	{
		return fp.write(buf, len);
	}
	KGL_RESULT write_end(KGL_RESULT result) override {
		if (last_modified > 0) {
			if (!kfutime(fp.getHandle(), last_modified)) {
				//printf("update modifi time=[%x] error\n", (unsigned)last_modified);
			}
		}
		if (fp.opened()) {
			// Invalidate ownership before close: on POSIX a failed close must
			// not be retried, since the descriptor may already be reused.
			FILE_HANDLE handle = fp.stealHandle();
#ifdef _WIN32
			bool closed = ::kfclose(handle) != FALSE;
#else
			bool closed = ::kfclose(handle) == 0;
#endif
			if (!closed) {
				return STREAM_WRITE_FAILED;
			}
		}
		return result;
	}
	time_t last_modified = 0;
private:
	KFile fp;
};
class KAsyncFileStream : public KWStream
{
public:
	~KAsyncFileStream() {
		if (fp) {
			kfiber_file_close(fp);
		}
	}
	KAsyncFileStream(kasync_file* fp) {
		this->fp = fp;
	}
	int write(const char* buf, int len) override {
		return kfiber_file_write(fp, buf, len);
	}
	KGL_RESULT write_end(KGL_RESULT result) override {
		kfiber_file_close(fp);
		fp = nullptr;
		return result;
	}
private:
	kasync_file* fp;
};

#endif
