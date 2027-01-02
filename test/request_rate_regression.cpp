#include "KRequestRate.h"
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <limits>
#include <string>
#include <thread>
#include <vector>

static std::atomic<int64_t> now(100000);
static unsigned checks;

extern "C" int64_t kangle_test_rate_msec() { return now.load(); }

static void expect(bool condition, const char* message) {
    ++checks;
    if (!condition) {
        fprintf(stderr, "FAIL: %s (check %u)\n", message, checks);
        exit(1);
    }
}

static bool allow(const char* ip, bool management = false) {
    return krate_allow_request(ip, management ? KRequestRateClass::Management : KRequestRateClass::Business);
}

int main() {
    for (int i = 0; i < 20; ++i) expect(allow("disabled", i % 2), "default off");
    krate_configure(2, 3);
    expect(allow(nullptr) && allow(""), "missing address compatibility");
    for (int i = 0; i < 3; ++i) expect(allow("same"), "business burst");
    expect(!allow("same"), "business exhausted");
    for (int i = 0; i < 3; ++i) expect(allow("same", true), "independent management burst");
    expect(!allow("same", true), "management exhausted");
    expect(allow("other") && allow("other", true), "independent addresses");
    now += 499;
    expect(!allow("same") && !allow("same", true), "fractional token below one");
    now += 1;
    expect(allow("same") && allow("same", true), "one token refill");
    expect(!allow("same") && !allow("same", true), "refill spent once");
    krate_configure(2, 3);
    expect(!allow("same") && !allow("same", true), "unchanged policy retains tokens");
    krate_configure(2, 0);
    for (int i = 0; i < 2; ++i) expect(allow("same") && allow("same", true), "default burst equals rate");
    expect(!allow("same") && !allow("same", true), "default burst exhausted");
    krate_configure(2, 2);
    expect(!allow("same") && !allow("same", true), "equivalent effective policy retains tokens");
    now += 100000;
    for (int i = 0; i < 2; ++i) expect(allow("same") && allow("same", true), "refill capped at burst");
    expect(!allow("same") && !allow("same", true), "long idle cannot grow burst");
    now -= 1000;
    expect(!allow("same") && !allow("same", true), "backward test clock does not mint tokens");
    krate_reset();
    expect(allow("same") && allow("same", true), "explicit reset clears both classes");

    krate_configure(1, 1);
    for (unsigned i = 0; i < 8192; ++i) {
        auto ip = "tracked-" + std::to_string(i);
        expect(allow(ip.c_str()), "fill business table");
    }
    expect(!allow("tracked-0"), "business tracked entry retained at capacity");
    for (int i = 0; i < 3; ++i) expect(allow("untracked"), "legacy business full-table fail-open");
    expect(allow("tracked-0", true), "full business table does not fill management");
    for (unsigned i = 1; i < 8192; ++i) {
        auto ip = "tracked-" + std::to_string(i);
        expect(allow(ip.c_str(), true), "fill management table independently");
    }
    expect(!allow("tracked-0", true), "management tracked entry retained at capacity");
    expect(allow("overflow-first", true), "bounded management overflow starts with burst");
    expect(!allow("overflow-first", true), "unknown management IP cannot bypass full table");
    expect(!allow("overflow-other", true), "unknown management IPs share overflow budget");
    now += 1000;
    expect(allow("overflow-other", true), "management overflow refills");
    expect(!allow("overflow-third", true), "overflow refill spent once across unknown addresses");
    now += 3000;
    expect(allow("reclaimed", true), "idle management entries reclaimed");
    expect(!allow("reclaimed", true), "reclaimed slot is tracked");
    expect(allow("another-reclaimed", true), "idle sweep restores independent address slots");
    expect(allow("reclaimed"), "idle business entries reclaimed independently");
    expect(!allow("reclaimed"), "new business entry tracked after sweep");

    krate_configure(std::numeric_limits<unsigned>::max(), std::numeric_limits<unsigned>::max());
    expect(allow("large") && allow("large", true), "large unsigned policy is finite and usable");
    krate_configure(1, 1000);
    std::atomic<unsigned> business(0), management(0);
    std::vector<std::thread> threads;
    for (int i = 0; i < 16; ++i) {
        threads.emplace_back([&, i] {
            for (int j = 0; j < 500; ++j) {
                if (allow("parallel", i % 2)) ++(i % 2 ? management : business);
            }
        });
    }
    for (auto& thread : threads) thread.join();
    expect(business == 1000 && management == 1000, "parallel requests cannot overspend either class");
    threads.clear();
    for (int i = 0; i < 4; ++i) threads.emplace_back([i] {
        for (int j = 0; j < 1000; ++j) allow("reload-race", i % 2);
    });
    for (int i = 0; i < 500; ++i) krate_configure(i % 2, (i % 7) + 1);
    for (auto& thread : threads) thread.join();
    krate_configure(0, 9);
    for (int i = 0; i < 20; ++i) expect(allow("parallel", i % 2), "disable clears both policies");
    printf("request rate regression: PASS (%u checks)\n", checks);
    return 0;
}
