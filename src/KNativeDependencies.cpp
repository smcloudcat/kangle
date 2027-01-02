#include "global.h"
#include "KNativeBuild.h"
#include "KNativeDependencies.h"
#include "KReg.h"
#include "serializable.h"
#include <cstdio>
#include <sqlite3.h>
#include <zlib.h>
#ifdef KSOCKET_SSL
#include <openssl/crypto.h>
#endif
#ifdef ENABLE_BROTLI
#include <brotli/encode.h>
#endif
#ifdef ENABLE_ZSTD
#include <zstd.h>
#endif
#ifdef ENABLE_JEMALLOC
#include <jemalloc/jemalloc.h>
#endif

static kgl::serializable* component(kgl::serializable& inventory, const char* name) {
    auto result = inventory.add_obj_array("components");
    result->add("name", name);
    return result;
}

static const char* configured_selector() {
#if defined(_WIN32)
    return "iocp";
#elif defined(LINUX_IOURING)
    return "iouring";
#elif defined(LINUX_EPOLL)
    return "epoll";
#elif defined(BSD_OS)
    return "kqueue";
#else
    return "unknown";
#endif
}

int print_native_dependencies() {
    kgl::serializable inventory;
    inventory.add("schema_version", int64_t{1});
    auto program = inventory.add("program");
    program->add("name", PROGRAM_NAME);
    program->add("version", VERSION);
    auto build = inventory.add("build");
    build->add("compiler", KANGLE_NATIVE_COMPILER);
    build->add("system", KANGLE_NATIVE_SYSTEM);
    build->add("architecture", KANGLE_NATIVE_ARCH);
    // Querying the live selector here would require service initialization.
    build->add("configured_selector", configured_selector());
    auto sqlite = component(inventory, "sqlite");
    sqlite->add("provider", KANGLE_SQLITE_ORIGIN);
    sqlite->add("header_version", SQLITE_VERSION);
    sqlite->add("runtime_version", sqlite3_libversion());
    sqlite->add("header_source_id", SQLITE_SOURCE_ID);
    sqlite->add("runtime_source_id", sqlite3_sourceid());
    sqlite->add("threadsafe", int64_t{sqlite3_threadsafe()});
    auto options = sqlite->add_string_array("compile_options");
    for (int i = 0; const char* option = sqlite3_compileoption_get(i); ++i) {
        options->emplace_back(option);
    }
    auto zlib = component(inventory, "zlib");
    zlib->add("header_version", ZLIB_VERSION);
    zlib->add("runtime_version", zlibVersion());
#ifdef ENABLE_PCRE2
    auto pcre = component(inventory, "pcre2");
    pcre->add("header_version", kgl_pcre_version());
    char version[128] = {};
    if (pcre2_config(PCRE2_CONFIG_VERSION, version) < 0) {
        return 1;
    }
    pcre->add("runtime_version", version);
#else
    component(inventory, "pcre")->add("runtime_version", pcre_version());
#endif
#ifdef KSOCKET_SSL
    auto openssl = component(inventory, "openssl");
    openssl->add("header_version", OPENSSL_VERSION_TEXT);
    openssl->add("runtime_version", SSLeay_version(SSLEAY_VERSION));
#endif
#ifdef ENABLE_BROTLI
    component(inventory, "brotli")->add("runtime_version_number", int64_t{BrotliEncoderVersion()});
#endif
#ifdef ENABLE_ZSTD
    auto zstd = component(inventory, "zstd");
    zstd->add("header_version", ZSTD_VERSION_STRING);
    zstd->add("runtime_version", ZSTD_versionString());
#endif
#ifdef ENABLE_JEMALLOC
    const char* jemalloc_version = nullptr;
    size_t size = sizeof(jemalloc_version);
    if (mallctl("version", &jemalloc_version, &size, nullptr, 0) != 0) {
        return 1;
    }
    auto jemalloc = component(inventory, "jemalloc");
    jemalloc->add("header_version", JEMALLOC_VERSION);
    jemalloc->add("runtime_version", jemalloc_version);
#endif
    KStringBuf json;
    json << "{";
    inventory.build(json, kgl::format::json);
    json << "}\n";
    return std::fwrite(json.c_str(), 1, json.size(), stdout) == json.size() ? 0 : 1;
}
