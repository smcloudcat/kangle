cmake_minimum_required(VERSION 3.16)
project(kangle_settings_faults C CXX)
if (NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
    message(FATAL_ERROR "The settings fault fixture requires a Linux linker with --wrap")
endif()

# Only this independent test project links the fault adapter. The normal
# server and its installation must never include these entry points.
set(BUILD_TESTING OFF CACHE BOOL "Build only the isolated fixture" FORCE)
set(LINUX_IOURING OFF CACHE BOOL "Use the epoll selector for this fixture" FORCE)
add_subdirectory(../.. server EXCLUDE_FROM_ALL)
target_sources(kangle PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/fail_publish.c")
target_link_options(kangle PRIVATE -Wl,--wrap=rename -Wl,--wrap=unlink)
set_target_properties(kangle PROPERTIES OUTPUT_NAME kangle-settings-fixture
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/bin")

find_package(Python3 REQUIRED COMPONENTS Interpreter)
enable_testing()
add_test(NAME settings_publish_faults COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/../config_publish_regression.py" "$<TARGET_FILE:kangle>")
if (DEFINED KANGLE_RECOVERY_BINARY)
    if (NOT IS_ABSOLUTE "${KANGLE_RECOVERY_BINARY}" OR NOT EXISTS "${KANGLE_RECOVERY_BINARY}")
        message(FATAL_ERROR "KANGLE_RECOVERY_BINARY must point to the absolute path of a built server")
    endif()
    add_test(NAME settings_release_recovery COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/../config_publish_regression.py" "$<TARGET_FILE:kangle>"
        --recover-with "${KANGLE_RECOVERY_BINARY}")
    set_tests_properties(settings_release_recovery PROPERTIES TIMEOUT 90)
endif()
add_test(NAME epoll_queue_lifecycle COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/../queue_wait_regression.py" "$<TARGET_FILE:kangle>" --lifecycle 128 --epoll-reset)
add_test(NAME epoll_queue_wait COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/../queue_wait_regression.py" "$<TARGET_FILE:kangle>")
add_test(NAME epoll_idle_reclaim COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/../idle_reclaim_regression.py" "$<TARGET_FILE:kangle>")
set_tests_properties(settings_publish_faults epoll_queue_lifecycle epoll_queue_wait epoll_idle_reclaim
    PROPERTIES TIMEOUT 90)
