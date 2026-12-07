// Real KGzipDecompress and KWStream regression; no substitute decoder or stream headers.
#include "KGzip.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <string>

static int checks;
static void check(bool ok, const char* name) {
    ++checks;
    if (!ok) { fprintf(stderr, "FAIL: %s\n", name); exit(1); }
}
class Sink : public KWStream {
public:
    std::string data;
    KGL_RESULT ended = KGL_OK;
    bool fail = false;
    bool fail_close = false;
    KGL_RESULT write_all(const char* p, int n) override {
        if (fail) return STREAM_WRITE_FAILED;
        data.append(p, n);
        return KGL_OK;
    }
    KGL_RESULT write_end(KGL_RESULT r) override {
        ended = r;
        // Deliberately like KFileStream: successful close masks incoming errors.
        return fail_close ? STREAM_WRITE_FAILED : KGL_OK;
    }
    void release() override {} // stack-owned recorder
};
static std::string encode(const std::string& input, bool raw = false, bool optional = false) {
    z_stream z = {};
    check(deflateInit2(&z, 6, Z_DEFLATED, raw ? -MAX_WBITS : MAX_WBITS + 16,
                       8, Z_DEFAULT_STRATEGY) == Z_OK, "encoder init");
    gz_header header = {};
    unsigned char name[] = "download.dat";
    unsigned char comment[] = "optional gzip header";
    unsigned char extra[] = { 1, 2, 3, 4 };
    if (optional) {
        header.name = name; header.comment = comment;
        header.extra = extra; header.extra_len = sizeof(extra); header.hcrc = 1;
        check(deflateSetHeader(&z, &header) == Z_OK, "optional header encoder");
    }
    std::string output;
    z.next_in = (Bytef*)input.data(); z.avail_in = (uInt)input.size();
    int r;
    do {
        char buffer[4096]; z.next_out = (Bytef*)buffer; z.avail_out = sizeof(buffer);
        r = deflate(&z, Z_FINISH);
        check(r == Z_OK || r == Z_STREAM_END, "encoder finish");
        output.append(buffer, sizeof(buffer) - z.avail_out);
    } while (r != Z_STREAM_END);
    deflateEnd(&z);
    return output;
}
static void decode(const std::string& wire, const std::string& expected, size_t chunk,
                   bool valid, bool raw = false) {
    Sink sink;
    KGzipDecompress decoder(raw, &sink, false);
    KGL_RESULT r = KGL_OK;
    for (size_t pos = 0; pos < wire.size() && r == KGL_OK; pos += chunk) {
        r = decoder.write_all(wire.data() + pos, (int)(std::min)(chunk, wire.size() - pos));
    }
    KGL_RESULT end = decoder.write_end(KGL_OK);
    check((r == KGL_OK && end == KGL_OK) == valid, "decode result");
    check((sink.ended == KGL_OK) == valid, "sink receives decode result");
    if (valid) check(sink.data == expected, "decoded bytes");
}
int main() {
    std::string payload;
    unsigned state = 12345;
    for (int i = 0; i < 100000; ++i) {
        state = state * 1664525u + 1013904223u;
        payload += (char)(state >> 24);
    }
    std::string wire = encode(payload);
    for (size_t chunk : { size_t(1), size_t(7), size_t(8192), wire.size() }) {
        decode(wire, payload, chunk, true);
        std::string crc = wire; crc[crc.size() - 8] ^= 1;
        decode(crc, "", chunk, false);
        std::string size = wire; size[size.size() - 4] ^= 1;
        decode(size, "", chunk, false);
        for (size_t n : { size_t(0), size_t(1), size_t(9), size_t(10), wire.size()/2,
                          wire.size()-8, wire.size()-1 })
            decode(wire.substr(0, n), "", chunk, false);
    }
    decode(encode(payload, false, true), payload, 1, true);
    decode(encode(""), "", 1, true);
    decode(wire + encode("second"), payload + "second", 1, true);
    decode(wire + encode("second"), payload + "second", wire.size() + 100, true);
    decode(wire + "junk", "", 1, false);
    decode(wire + encode("second").substr(0, 15), "", wire.size() + 100, false);
    decode(encode(payload, true), payload, 7, true, true);
    decode(encode(payload, true).substr(0, 20), "", 7, false, true);
    {
        Sink sink; sink.fail = true;
        KGzipDecompress decoder(false, &sink, false);
        check(decoder.write_all(wire.data(), (int)wire.size()) != KGL_OK, "sink write failure");
        check(decoder.write_end(KGL_OK) != KGL_OK, "sink write failure stays sticky");
    }
    {
        Sink sink; sink.fail_close = true;
        KGzipDecompress decoder(false, &sink, false);
        check(decoder.write_all(wire.data(), (int)wire.size()) == KGL_OK, "before close failure");
        check(decoder.write_end(KGL_OK) != KGL_OK, "sink close failure");
    }
    {
        Sink sink;
        KGzipDecompress decoder(false, &sink, false);
        check(decoder.write_all(NULL, 0) == KGL_OK, "zero-length write");
        check(decoder.write_all(NULL, 1) != KGL_OK, "null input");
        check(decoder.write_end(KGL_OK) != KGL_OK, "invalid input stays sticky");
    }
    {
        Sink sink;
        KGzipDecompress decoder(false, &sink, false);
        check(decoder.write_all(wire.data(), (int)wire.size()) == KGL_OK, "complete before transport error");
        check(decoder.write_end(STREAM_WRITE_FAILED) != KGL_OK, "transport error is preserved");
        check(sink.ended != KGL_OK, "transport error reaches sink");
    }
    printf("PASS: %d real KGzipDecompress checks\n", checks);
}
