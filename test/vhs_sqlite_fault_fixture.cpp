#undef sqlite3_step
#include "sqlite3.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>

extern "C" int kangle_test_sqlite_step(sqlite3_stmt* statement) {
    const char* control = std::getenv("KANGLE_TEST_SQLITE_FAULT");
    if (!control) return sqlite3_step(statement);
    FILE* file = std::fopen(control, "r");
    if (!file) return sqlite3_step(statement);
    char mode = 0;
    int code = 0, after = 0;
    const int fields = std::fscanf(file, "%c %d %d", &mode, &code, &after);
    std::fclose(file);
    const char* sql = sqlite3_sql(statement);
    if (fields != 3 || !sql || code <= 0 || after < 0) return sqlite3_step(statement);
    const char* prefix = mode == 's' ? "SELECT name FROM vhost" :
        mode == 'l' ? "SELECT uid AS user,gid AS `group`,* FROM vhost WHERE name=?" :
        mode == 'i' ? "SELECT * FROM vhost_info WHERE" : nullptr;
    if (!prefix || std::strncmp(sql, prefix, std::strlen(prefix)) != 0) return sqlite3_step(statement);
    thread_local std::map<sqlite3_stmt*, int> rows;
    int& count = rows[statement];
    if (!sqlite3_stmt_busy(statement)) count = 0;
    if (count >= after) {
        std::fprintf(stderr, "[sqlite-fixture] mode=%c code=%d after=%d\n", mode, code, after);
        return code;
    }
    int result = sqlite3_step(statement);
    if (result == SQLITE_ROW) ++count;
    else rows.erase(statement);
    return result;
}
