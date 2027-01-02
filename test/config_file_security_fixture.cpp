#include "KConfigFileSecurity.h"
#include <cstdio>

int main(int argc, char** argv) {
    if (argc != 4) {
        fprintf(stderr, "usage: config_file_security_regression_test source temporary content\n");
        return 2;
    }
    return kconfig_security::stage(argv[1], argv[2], argv[3]) ? 0 : 1;
}
