#include "global.h"
#include <cstring>
#include "vhs_sqlite.h"
#include <cstdio>
#include <cstdlib>
#include <map>
#include <string>

static int checks = 0;

static void expect(bool condition, const char* message) {
    if (!condition) {
        std::fprintf(stderr, "FAIL: %s\n", message);
        std::exit(1);
    }
    ++checks;
}

static const char* config_value(void*, const char*) {
    return ".";
}

static void set_value(kgl_config_body* body, const char* name, const char* value) {
    auto values = reinterpret_cast<std::map<std::string, std::string>*>(body);
    values->emplace(name, value);
}

static void fail_query(sqlite3_context* context, int, sqlite3_value**) {
    auto code = static_cast<int*>(sqlite3_user_data(context));
    sqlite3_result_error_code(context, *code);
}

int main() {
    KVirtualHostSqliteConnection connection;
    expect(sqlite3_open(":memory:", &connection.db) == SQLITE_OK, "open SQLite");
    int error = SQLITE_BUSY;
    expect(sqlite3_create_function(connection.db, "fail_query", 0, SQLITE_UTF8,
        &error, fail_query, nullptr, nullptr) == SQLITE_OK, "register failing SQL function");
    kgl_config_body_f functions = {};
    functions.set_value = set_value;
    std::map<std::string, std::string> values;
    vh_data data = {};
    data.ctx = reinterpret_cast<kgl_config_body*>(&values);
    data.body = &functions;
    for (int version : {0, 1, 2, 3, 4}) {
        vh_module module = {};
        module.cbsize = sizeof(module);
        module.vhi_version = version;
        module.getConfigValue = config_value;
        expect(initVirtualHostModule(&module) == 1, "initialize module");
        auto result = connection.querySql("SELECT 'ok' AS name");
        expect(result != nullptr, "prepare valid row");
        values.clear();
        expect(module.query(result, &data) > 0 && values["name"] == "ok", "valid row survives negotiation");
        expect(module.query(result, &data) == 0, "SQLITE_DONE is end of rows");
        module.freeStmt(result);
        result = connection.querySql("SELECT 1 WHERE 0");
        expect(result != nullptr && module.query(result, &data) == 0, "empty result is not failure");
        module.freeStmt(result);
        for (int code : {SQLITE_BUSY, SQLITE_LOCKED, SQLITE_IOERR, SQLITE_CORRUPT}) {
            error = code;
            for (const char* sql : {"SELECT fail_query()", "SELECT 'first' UNION ALL SELECT fail_query()"}) {
                result = connection.querySql(sql);
                expect(result != nullptr, "failure occurs after successful prepare");
                values.clear();
                if (std::string(sql).find("UNION ALL") != std::string::npos) {
                    expect(module.query(result, &data) > 0, "row before error remains a row");
                }
                const auto before = values;
                expect(module.query(result, &data) == (version >= 3 ? -1 : 0),
                    "read error is negative only for hosts supporting version 3");
                expect(values == before, "failed query does not emit fields");
                module.freeStmt(result);
            }
        }
        result = connection.querySql("SELECT fail_query()");
        expect(result != nullptr && !result->next(), "legacy C++ bool next remains false on error");
        delete result;
    }
    std::printf("SQLite query result regression: PASS (%d checks)\n", checks);
    return 0;
}
