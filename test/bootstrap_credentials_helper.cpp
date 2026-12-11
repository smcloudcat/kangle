// Standalone regression exercises the production helper, not a copied algorithm.
#include "../include/KBootstrapCredentials.h"
#include <iostream>
#include <string>
static bool fail_random(unsigned char*, size_t) { return false; }
// Stand-in for the server's encoder. It returns a form that shares nothing with
// the plaintext, so a test can tell which of the two reached the config file.
static bool stub_encode(const std::string& tag, const std::string& plain,
                        std::string& stored) {
    if (plain.empty()) return false;
    if (tag.find("auth_type='Digest'") != std::string::npos) {
        stored = plain;
        return true;
    }
    stored = "sha256$" + std::string(32, 'a') + "$" + std::string(64, 'b');
    return true;
}
int main(int argc, char** argv) {
    if (argc != 4 && argc != 5) return 2;
    bool fail = std::string(argv[3]) == "fail";
    bool hashed = argc == 5 && std::string(argv[4]) == "hashed";
    bool ok = kbootstrap::prepare(argv[1], argv[2],
        fail ? fail_random : kbootstrap::random_bytes,
        hashed ? stub_encode : NULL);
    return ok ? 0 : 1;
}
