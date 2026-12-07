// Standalone regression exercises the production helper, not a copied algorithm.
#include "../include/KBootstrapCredentials.h"
#include <iostream>
static bool fail_random(unsigned char*, size_t) { return false; }
int main(int argc, char** argv) {
    if (argc != 4) return 2;
    bool ok = kbootstrap::prepare(argv[1], argv[2],
        std::string(argv[3]) == "fail" ? fail_random : kbootstrap::random_bytes);
    return ok ? 0 : 1;
}
