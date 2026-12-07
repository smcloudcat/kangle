// Internal async-download decompression. The normal proxy path does not use this class.
#include <string.h>
#include "KGzip.h"
#define GZIP_CHUNK 8192

KGzipDecompress::KGzipDecompress(bool use_deflate, KWStream* st, bool autoDelete) : KHttpStream(st) {
	isSuccess = false;
	finished = false;
	error = KGL_OK;
	memset(&strm, 0, sizeof(strm));
	this->use_deflate = use_deflate;
	// Let zlib parse optional gzip headers and validate CRC32 and ISIZE.
	if (inflateInit2(&strm, use_deflate ? -MAX_WBITS : MAX_WBITS + 16) != Z_OK) {
		error = STREAM_WRITE_FAILED;
		return;
	}
	isSuccess = true;
}
StreamState KGzipDecompress::decompress(int flush_flag) {
	if (error != KGL_OK) {
		return error;
	}
	char out[GZIP_CHUNK];
	for (;;) {
		if (finished) {
			if (strm.avail_in == 0) {
				return KGL_OK;
			}
			// RFC 1952 permits consecutive members, including across writes.
			if (use_deflate || inflateReset(&strm) != Z_OK) {
				return error = STREAM_WRITE_FAILED;
			}
			finished = false;
		}
		strm.avail_out = GZIP_CHUNK;
		strm.next_out = (unsigned char*)out;
		int ret = inflate(&strm, flush_flag);
		if (ret != Z_OK && ret != Z_STREAM_END && ret != Z_BUF_ERROR) {
			return error = STREAM_WRITE_FAILED;
		}
		int have = GZIP_CHUNK - strm.avail_out;
		if (have > 0) {
			KGL_RESULT result = st->write_all(out, have);
			if (result != KGL_OK) {
				return error = result;
			}
		}
		if (ret == Z_STREAM_END) {
			finished = true;
			continue;
		}
		if (ret == Z_BUF_ERROR || (strm.avail_in == 0 && strm.avail_out != 0)) {
			return KGL_OK;
		}
	}
}
StreamState KGzipDecompress::write_end(KGL_RESULT result) {
	if (result == KGL_OK) {
		result = decompress(Z_FINISH);
		if (result == KGL_OK && !finished) {
			result = STREAM_WRITE_FAILED;
		}
	}
	if (error != KGL_OK) {
		result = error;
	}
	KGL_RESULT downstream = KHttpStream::write_end(result);
	// File sinks may report only close success. Never lose decode/transport errors.
	return result != KGL_OK ? result : downstream;
}
StreamState KGzipDecompress::write_all(const char* str, int len) {
	if (len < 0 || (len > 0 && str == NULL)) {
		return error = KGL_EINVALID_PARAMETER;
	}
	if (error != KGL_OK) {
		return error;
	}
	if (len == 0) {
		return KGL_OK;
	}
	strm.avail_in = len;
	strm.next_in = (unsigned char*)str;
	return decompress(Z_NO_FLUSH);
}
KGzipDecompress::~KGzipDecompress() {
	if (isSuccess) {
		inflateEnd(&strm);
	}
}
