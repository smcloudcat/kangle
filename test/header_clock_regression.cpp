#ifdef NDEBUG
#undef NDEBUG
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <vector>
#include "KTcpServerSink.h"
#include "kconnection.h"
#include "KHttpParser.h"
#include "KResponseContext.h"
#include "KHttpHeader.h"
#include "KHttpLib.h"
#include "KDechunkContext.h"
#include "KHttpServer.h"
#include "klog.h"
#include "KHttpUpstream.h"

// Expose only the sink's parser/reset entry points, without a product test API.
#define private public
#include "KHttpSink.h"
#undef private
#include "../khttpd/src/KHttpSink.cpp"

struct ReadStep {
    const char* bytes;
    int64_t age;
    int64_t wall_offset;
};
static const int64_t wall_base = INT64_C(1800000000000);
static int64_t monotonic_now;
static int64_t read_begin;
static std::vector<ReadStep> reads;
static size_t read_index;
static unsigned checks;

#define CHECK(condition) do { \
    ++checks; \
    if (!(condition)) { \
        fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #condition); \
        exit(1); \
    } \
} while (0)

extern "C" int64_t kangle_test_header_msec(void) {
    return monotonic_now;
}

static int header_test_read(kconnection*, char* buf, int len) {
    CHECK(read_index < reads.size());
    const ReadStep& step = reads[read_index++];
    monotonic_now = read_begin + step.age;
    kgl_current_msec = wall_base + step.wall_offset;
    int length = (int)strlen(step.bytes);
    CHECK(length <= len);
    memcpy(buf, step.bytes, length);
    return length;
}

// Substitute only blocking input in this TU; read_header and the parser are real.
#define kfiber_net_read header_test_read
#include "../khttpd/src/KHttpUpstream.cpp"
#undef kfiber_net_read

static kgl_parse_result parse_partial(KHttpSink& sink) {
    memcpy(sink.buffer.buf, "G", 1);
    sink.buffer.used = 1;
    sink.parserd_hot = sink.buffer.buf;
    khttp_parser parser = {};
    return sink.parse(&parser);
}

static void check_sink() {
    for (int64_t offset : {-INT64_C(86400000), INT64_C(0), INT64_C(86400000)}) {
        for (int64_t age : {INT64_C(0), INT64_C(59999), INT64_C(60000), INT64_C(60001)}) {
            monotonic_now = 1000000;
            kgl_current_msec = wall_base;
            KHttpSink sink(nullptr, nullptr);
            CHECK(sink.header_begin_msec == monotonic_now);
            CHECK(sink.data.begin_time_msec == wall_base);
            monotonic_now += age;
            kgl_current_msec += offset;
            CHECK(parse_partial(sink) == (age > 60000 ? kgl_parse_error : kgl_parse_continue));
            CHECK(sink.data.begin_time_msec == wall_base);
        }
    }
    monotonic_now = 2000000;
    kgl_current_msec = wall_base;
    KHttpSink sink(nullptr, nullptr);
    monotonic_now += 60001;
    CHECK(parse_partial(sink) == kgl_parse_error);
    kgl_current_msec += 900000;
    sink.reset_pipeline();
    CHECK(sink.header_begin_msec == monotonic_now);
    CHECK(sink.data.begin_time_msec == kgl_current_msec);
    CHECK(parse_partial(sink) == kgl_parse_continue);
    monotonic_now += 60000;
    CHECK(parse_partial(sink) == kgl_parse_continue);
    ++monotonic_now;
    // As before, keep-alive idle time after reset counts toward header age.
    sink.begin_request();
    CHECK(parse_partial(sink) == kgl_parse_error);
}

class HeaderUpstream : public KHttpUpstream {
public:
    explicit HeaderUpstream(kconnection* connection) : KHttpUpstream(connection) {}
    ~HeaderUpstream() {
        clean();
        cn = nullptr; // The fixture, not the network stack, owns this connection.
    }
    void set_no_delay(bool) override {}
};

static bool accept_header(KUpstream*, void*, const char*, int, const char*, int, bool) {
    return true;
}

static void check_upstream() {
    for (int64_t offset : {-INT64_C(86400000), INT64_C(0), INT64_C(86400000)}) {
        for (int64_t age : {INT64_C(0), INT64_C(59999), INT64_C(60000), INT64_C(60001)}) {
            read_begin = monotonic_now = 3000000;
            kgl_current_msec = wall_base;
            kgl_current_sec = (time_t)(wall_base / 1000);
            reads = {{"HTTP/1.1 200 OK\r\nX-Pad: ", age, offset}, {"a\r\n\r\n", age, offset}};
            read_index = 0;
            kconnection connection = {};
            HeaderUpstream upstream(&connection);
            upstream.set_header_callback(nullptr, accept_header);
            CHECK(upstream.read_header() == (age > 60000 ? KGL_EIO : KGL_OK));
            CHECK(read_index == (age > 60000 ? 1u : 2u));
            CHECK(upstream.read_header_time == (time_t)(wall_base / 1000));
        }
    }
    read_begin = monotonic_now = 4000000;
    kgl_current_msec = wall_base;
    kgl_current_sec = (time_t)(wall_base / 1000);
    reads = {{"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nX-Pad: ", 0, 0}};
    read_index = 0;
    kconnection connection = {};
    HeaderUpstream upstream(&connection);
    upstream.set_header_callback(nullptr, accept_header);
    CHECK(upstream.read_header() == KGL_OK);
    read_begin = monotonic_now += 70000;
    kgl_current_sec += 70;
    reads = {{"a", 60001, -86400000}};
    read_index = 0;
    CHECK(upstream.read_header() == KGL_EIO);
    CHECK(read_index == 1);
    CHECK(upstream.read_header_time == (time_t)(wall_base / 1000 + 70));
}

int main() {
    CHECK(pthread_key_create(&kgl_request_key, nullptr) == 0);
    CHECK(pthread_key_create(&kgl_selector_key, nullptr) == 0);
    kgl_request_ts requests;
    klist_init(&requests.sinks);
    CHECK(pthread_setspecific(kgl_request_key, &requests) == 0);
    CHECK(pthread_setspecific(kgl_selector_key, nullptr) == 0);
    kgl_selector_module.bind = kselector_default_bind;
    check_sink();
    check_upstream();
    CHECK(klist_empty(&requests.sinks));
    pthread_key_delete(kgl_request_key);
    pthread_key_delete(kgl_selector_key);
    printf("PASS: %u header clock checks (client, reset, upstream, interim)\n", checks);
    return 0;
}
