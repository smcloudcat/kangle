cmake_minimum_required(VERSION 2.8.12) 
project(kangle)
set(KANGLE_VERSION "3.6.0")

set(CPACK_PACKAGE_VERSION ${KANGLE_VERSION})
set(KANGLE_DIR ${CMAKE_CURRENT_SOURCE_DIR})
set(CMAKE_CXX_STANDARD 17)
# Sources are UTF-8 and several comments contain multi-byte characters. Without
# /utf-8 MSVC decodes them as the local ANSI code page, where a trailing 0x5C
# byte is read as a line continuation and swallows the following preprocessor
# directive (observed as C1070 "#if/#endif mismatch" in KAcserverManager.h on a
# clean configure under code page 936). Keep this before any target is declared,
# and keep it off the assembler: ml64 rejects /utf-8 with A4018.
if(MSVC)
    add_compile_options("$<$<OR:$<COMPILE_LANGUAGE:C>,$<COMPILE_LANGUAGE:CXX>>:/utf-8>")
endif()

# Prebuilt dependency SDK root holding "include/" and "lib/".  The Windows SDK
# is a vcpkg x64-windows-static-md tree, whose layout find_path/find_library
# already understand once it is on CMAKE_PREFIX_PATH, so a single root replaces
# the per-module command line flags (CMAKE_PREFIX_PATH, OPENSSL_ROOT_DIR,
# ZLIB_LIBRARY_RELEASE, /DPCRE2_STATIC).  Defaults to deps/windows-x64 when that
# SDK is present; an explicit -DKANGLE_DEPS_ROOT still takes precedence.
set(KANGLE_DEPS_ROOT "" CACHE PATH "Prebuilt dependency SDK root holding include/ and lib/")
if (WIN32 AND NOT KANGLE_DEPS_ROOT AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/deps/windows-x64/include")
    set(KANGLE_DEPS_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/deps/windows-x64" CACHE PATH
        "Prebuilt dependency SDK root holding include/ and lib/" FORCE)
endif()
if (KANGLE_DEPS_ROOT)
    get_filename_component(KANGLE_DEPS_ROOT "${KANGLE_DEPS_ROOT}" ABSOLUTE)
    list(APPEND CMAKE_PREFIX_PATH "${KANGLE_DEPS_ROOT}")
    # check_symbol_exists/check_include_file do not consult CMAKE_PREFIX_PATH.
    list(APPEND CMAKE_REQUIRED_INCLUDES "${KANGLE_DEPS_ROOT}/include")
    if (WIN32 OR MSVC)
        # The SDK ships static /MD libraries only.  FindOpenSSL would otherwise
        # look for the DLL import libraries first.  An explicit value wins.
        if (NOT DEFINED OPENSSL_USE_STATIC_LIBS)
            set(OPENSSL_USE_STATIC_LIBS ON)
        endif()
        if (NOT OPENSSL_ROOT_DIR)
            set(OPENSSL_ROOT_DIR "${KANGLE_DEPS_ROOT}")
        endif()
        # vcpkg's zlib build names its static library libzs.lib, which is not in
        # FindZLIB's search list; seed both the header and the release/import
        # library before khttpd's find_package(ZLIB) runs.  The SDK has no debug
        # copy, so the debug slot points at the same static build.
        if (EXISTS "${KANGLE_DEPS_ROOT}/include/zlib.h")
            set(ZLIB_INCLUDE_DIR "${KANGLE_DEPS_ROOT}/include")
        endif()
        find_library(KANGLE_ZLIB_LIBRARY
            NAMES zlibstatic zlibstaticd zlib libzs zs z
            HINTS "${KANGLE_DEPS_ROOT}/lib" NO_DEFAULT_PATH)
        if (KANGLE_ZLIB_LIBRARY)
            set(ZLIB_LIBRARY_RELEASE "${KANGLE_ZLIB_LIBRARY}")
            set(ZLIB_LIBRARY_DEBUG "${KANGLE_ZLIB_LIBRARY}")
        endif()
        # pcre2.h selects dllimport unless the static build is declared.
        add_compile_definitions(PCRE2_STATIC)
    endif()
endif()

file(GLOB KANGLE_SOURCE_FILES
    ${CMAKE_CURRENT_SOURCE_DIR}/src/*.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/include/*.h  
    ${CMAKE_CURRENT_SOURCE_DIR}/module/access/*.h
    ${CMAKE_CURRENT_SOURCE_DIR}/module/whm/*.cpp
    )
list(APPEND KANGLE_SOURCE_FILES 
    ${CMAKE_CURRENT_SOURCE_DIR}/khttpd/davlib/KXml.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/khttpd/davlib/KXmlDocument.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/khttpd/davlib/KXmlContext.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/khttpd/davlib/KXmlException.cpp
    )
file(GLOB EXTWORKER_SOURCE_FILES
    ${CMAKE_CURRENT_SOURCE_DIR}/extworker/*.cpp
    )
file(GLOB VHS_SQLITE_SOURCE_FILES
    ${CMAKE_CURRENT_SOURCE_DIR}/module/vhs_sqlite/*.cpp
)
file(GLOB TESTDSO_SOURCE_FILES ${CMAKE_CURRENT_SOURCE_DIR}/module/testdso/*.cpp)
file(GLOB FILTER_SOURCE_FILES 
      ${CMAKE_CURRENT_SOURCE_DIR}/module/filter/*.cpp
      ${CMAKE_CURRENT_SOURCE_DIR}/module/filter/*.h)

list(APPEND EXTWORKER_SOURCE_FILES 
    src/KHttpExt.cpp 
    src/KApiDso.cpp 
    src/KApiEnv.cpp 
    src/KEnvInterface.cpp 
    src/KFastcgiUtils.cpp 
    src/KPipeStream.cpp
    src/KProcess.cpp 
    khttpd/src/KStream.cpp 
    khttpd/src/KStringBuf.cpp 
    src/KCgiEnv.cpp 
    src/process.cpp 
    src/KDynamicString.cpp
    khttpd/src/KAutoBuffer.cpp
    src/win_iconv.cpp
)
# global.h is generated (see configure_file below) and lives in the build tree, so
# its directory must come first: this file is included as "global.h" and a stale
# copy next to a source header would win over it.  module/webdav does not consume
# KANGLE_INCLUDE_DIR and needs this variable directly.
set(KANGLE_GENERATED_INCLUDE_DIR "${CMAKE_CURRENT_BINARY_DIR}/include")
list(APPEND KANGLE_INCLUDE_DIR ${KANGLE_GENERATED_INCLUDE_DIR})
list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/include)
list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/module/whm)
list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/module/access)
list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/khttpd/davlib)

include(CheckSymbolExists)
include(CheckIncludeFile)

check_symbol_exists(timegm time.h HAVE_TIMEGM)
if (HAVE_TIMEGM)
    add_definitions(-DHAVE_TIMEGM)
endif()
#message(STATUS ${PCRE_INCLUDE_DIRS})
# KASYNC_INCLUDE_DIR is only set once khttpd pulls in the kasync subdirectory
# further down, so a check_symbol_exists here could never see kasync_config.h.
# It was also unused; KSOCKET_SSL comes from kasync_config.h directly.
option(ENABLE_BROTLI "enable brotli compress support" OFF)
option(HTTP_PROXY "build kangle as proxy server" OFF)
option(ENABLE_DISK_CACHE "enable disk cache" ON)
option(ENABLE_MALLOCDEBUG "enable malloc debug" OFF)

if (NOT HTTP_PROXY)
    # The standard access filters are part of the server.  Only third-party
    # extensions use the runtime DSO registration path.
    list(APPEND KANGLE_SOURCE_FILES ${FILTER_SOURCE_FILES})
    list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/module/filter)
endif()

if (ENABLE_MALLOCDEBUG)
    add_compile_definitions(MALLOCDEBUG)
endif()
############# brotli ##########
if (BROTLI_DIR)
    get_filename_component(BROTLI_DIR ${BROTLI_DIR} REALPATH)
    add_subdirectory(${BROTLI_DIR} ${CMAKE_CURRENT_BINARY_DIR}/brotli EXCLUDE_FROM_ALL)
    list(APPEND KANGLE_LIBS "brotlienc-static" "brotlicommon-static")
    set(ENABLE_BROTLI ON)
elseif (ENABLE_BROTLI)
    find_path(BROTLI_INCLUDE_DIR brotli/encode.h)
    find_library(BROTLI_ENCODER_LIBRARY NAMES brotlienc)
    find_library(BROTLI_COMMON_LIBRARY NAMES brotlicommon)
    if (NOT BROTLI_INCLUDE_DIR OR NOT BROTLI_ENCODER_LIBRARY OR NOT BROTLI_COMMON_LIBRARY)
        message(FATAL_ERROR "cann't found brotli libary")
    else()
        list(APPEND KANGLE_INCLUDE_DIR ${BROTLI_INCLUDE_DIR})
        list(APPEND KANGLE_LIBS ${BROTLI_ENCODER_LIBRARY} ${BROTLI_COMMON_LIBRARY})
    endif()
endif()
########### zstd ##############
if (ZSTD_DIR)
    get_filename_component(ZSTD_DIR ${ZSTD_DIR} REALPATH)
    add_subdirectory(${ZSTD_DIR}/build/cmake ${CMAKE_CURRENT_BINARY_DIR}/zstd EXCLUDE_FROM_ALL)
    list(APPEND KANGLE_LIBS "libzstd_static")
    set(ENABLE_ZSTD ON)
elseif(ENABLE_ZSTD)
    find_path(ZSTD_INCLUDE_DIR zstd.h)
    find_library(ZSTD_LIBRARY NAMES zstd)
    if (NOT ZSTD_INCLUDE_DIR OR NOT ZSTD_LIBRARY)
        message(FATAL_ERROR "cann't found zstd libary")
    else()
        list(APPEND KANGLE_INCLUDE_DIR ${ZSTD_INCLUDE_DIR})
        list(APPEND KANGLE_LIBS ${ZSTD_LIBRARY})
    endif()
endif()
############## pcre2 ##############
if (PCRE2_DIR)
	get_filename_component(PCRE2_DIR ${PCRE2_DIR} REALPATH)
	add_subdirectory(${PCRE2_DIR} ${CMAKE_CURRENT_BINARY_DIR}/pcre2 EXCLUDE_FROM_ALL)
    set(PCRE2_LIBRARIES pcre2-posix-static)
    set(ENABLE_PCRE2 ON)
    list(APPEND KANGLE_INCLUDE_DIR ${CMAKE_CURRENT_BINARY_DIR}/pcre2)
    list(APPEND KANGLE_LIBS ${PCRE2_LIBRARIES})
else()
    include(./cmake/FindPCRE2.cmake)
    if (PCRE2_FOUND)
        message(STATUS "found pcre2 lib")
        list(APPEND KANGLE_INCLUDE_DIR ${PCRE2_INCLUDE_DIRS})
        set(ENABLE_PCRE2 ON)
        list(APPEND KANGLE_LIBS ${PCRE2_LIBRARIES})
    else()
        ## try find pcre        
        include(./cmake/FindPCRE.cmake)
        if (NOT PCRE_FOUND)
            message(FATAL_ERROR "cann't found pcre2 or pcre lib")
        endif()
        message(STATUS "found pcre lib")
        list(APPEND KANGLE_INCLUDE_DIR ${PCRE_INCLUDE_DIRS})
        set(ENABLE_PCRE2 OFF)
        list(APPEND KANGLE_LIBS ${PCRE_LIBRARIES})
    endif()
endif()

if (NOT (CMAKE_SYSTEM_NAME MATCHES "Windows"))
    set(CMAKE_CXX_FLAGS_DEBUG "-O0 -g2")
endif()
set(KASYNC_DIR ${CMAKE_CURRENT_SOURCE_DIR}/kasync)


#windows
if (CMAKE_SYSTEM_NAME MATCHES "Windows")
    list(APPEND KANGLE_LIBS ws2_32)
    
    INCLUDE_DIRECTORIES(${CMAKE_CURRENT_SOURCE_DIR}/thirdinclude)
	LINK_DIRECTORIES("${CMAKE_CURRENT_SOURCE_DIR}/win32lib/${CMAKE_VS_PLATFORM_NAME}")

    list(APPEND KANGLE_INCLUDE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/thirdinclude")
    list(APPEND EXTWORKER_SOURCE_FILES "${CMAKE_CURRENT_SOURCE_DIR}/src/KWinCgiEnv.cpp")
    list(APPEND VHS_SQLITE_SOURCE_FILES "${CMAKE_CURRENT_SOURCE_DIR}/module/vhs_sqlite/vhs_sqlite.def")
    
else()
    # Keep helpers beside the server, but never share them between build trees.
    if (NOT DEFINED CMAKE_LIBRARY_OUTPUT_DIRECTORY)
        set(CMAKE_LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}")
    endif()
    if (NOT DEFINED CMAKE_RUNTIME_OUTPUT_DIRECTORY)
        set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}")
    endif()
   
	if (CMAKE_SYSTEM_NAME MATCHES "Linux")
		list(APPEND KANGLE_LIBS dl)
    elseif (CMAKE_SYSTEM_NAME MATCHES "Darwin")
        list(APPEND KANGLE_LIBS iconv)
	endif()	
endif()


add_subdirectory(khttpd)


#list(APPEND KANGLE_SOURCE_FILES ${KHTTPD_SOURCE_FILES})
list(APPEND KANGLE_INCLUDE_DIR ${KHTTPD_INCLUDE_DIR})
list(APPEND KANGLE_LIBS ${KHTTPD_LIBS})

############## sqlite3 ################
include(cmake/KangleSQLite.cmake)
########### jemalloc #################
if (ENABLE_JEMALLOC)
	list(APPEND KANGLE_LIBS jemalloc)
endif()
message(STATUS "kangle version ${KANGLE_VERSION}")
# Generate into the build tree.  This used to write ${KANGLE_DIR}/include/global.h,
# that is into the source directory, so every configure rewrote a tracked file with
# platform-specific settings: configuring on Linux after a Windows build left
# ENABLE_ZSTD defined and the next Windows build failed on a missing zstd.h, and
# "git status" was never clean.  The header is now untracked and per build tree.
if(EXISTS "${KANGLE_DIR}/include/global.h")
    message(WARNING
        "${KANGLE_DIR}/include/global.h is a leftover generated header and shadows "
        "the one in the build tree. Delete it; the source of truth is "
        "include/global.h.in.")
endif()
configure_file(${KANGLE_DIR}/include/global.h.in ${CMAKE_CURRENT_BINARY_DIR}/include/global.h @ONLY)
configure_file(${KANGLE_DIR}/include/KNativeBuild.h.in
    ${CMAKE_CURRENT_BINARY_DIR}/include/KNativeBuild.h @ONLY)
add_executable(kangle ${KANGLE_SOURCE_FILES} ${KHTTPD_INCLUDE_FILES})
if (WIN32)
	# cron.dll finds these with GetProcAddress, as cron.so does with dlsym.
	set_property(TARGET kangle APPEND_STRING PROPERTY LINK_FLAGS " /EXPORT:kfiber_create_sync /EXPORT:kfiber_join")
endif()
list(APPEND KANGLE_LIBS khttpd)
target_include_directories(kangle PUBLIC ${KANGLE_INCLUDE_DIR})
if (NOT (CMAKE_SYSTEM_NAME MATCHES "Windows"))
	target_compile_options(kangle PUBLIC -Wno-invalid-offsetof)
endif()
#message(STATUS "kangle link libs ${KANGLE_LIBS} http_libs ${KHTTPD_LIBS} ${KASYNC_LIBS}")
target_link_libraries(kangle ${KANGLE_LIBS})
if(KANGLE_SQLITE_RUNTIME)
    add_custom_command(TARGET kangle POST_BUILD
        COMMAND ${CMAKE_COMMAND} -E copy_if_different
            "${KANGLE_SQLITE_RUNTIME}" "$<TARGET_FILE_DIR:kangle>"
        VERBATIM)
    install(FILES "${KANGLE_SQLITE_RUNTIME}" DESTINATION bin)
endif()
include(cmake/KangleNativeInventory.cmake)
if (NOT HTTP_PROXY) 
    add_executable(extworker ${EXTWORKER_SOURCE_FILES})
    add_library(vhs_sqlite MODULE  ${VHS_SQLITE_SOURCE_FILES})
    add_library(testdso MODULE ${TESTDSO_SOURCE_FILES})

    target_include_directories(extworker PUBLIC ${KANGLE_INCLUDE_DIR})
    target_link_libraries(extworker ${KANGLE_LIBS})

    set_property(TARGET vhs_sqlite PROPERTY  PREFIX "")
    target_include_directories(vhs_sqlite PUBLIC ${KANGLE_INCLUDE_DIR})
    target_link_libraries(vhs_sqlite ${SQLITE3_LIB})

    set_property(TARGET testdso PROPERTY  PREFIX "")
    target_include_directories(testdso PUBLIC ${KANGLE_INCLUDE_DIR})

    install(TARGETS extworker vhs_sqlite
        RUNTIME DESTINATION bin 
        LIBRARY DESTINATION bin
    )
endif()
add_subdirectory(module/webdav)
add_dependencies(kangle khttpd)
include(CTest)
if (BUILD_TESTING)
    add_subdirectory(test/test_child)
    add_executable(gzip_decompress_regression_test test/gzip_decompress_regression.cpp src/KGzipDecompress.cpp)
    target_include_directories(gzip_decompress_regression_test PRIVATE ${KANGLE_INCLUDE_DIR})
    target_link_libraries(gzip_decompress_regression_test ${KANGLE_LIBS})
    add_test(NAME gzip_decompress_regression COMMAND gzip_decompress_regression_test)
    add_executable(protocol_regression_test test/protocol_regression.cpp)
    target_include_directories(protocol_regression_test PRIVATE ${KDAVLIB_INCLUDE_DIR} ${KANGLE_INCLUDE_DIR})
    target_link_libraries(protocol_regression_test davlib khttpd)
    add_test(NAME protocol_regression COMMAND protocol_regression_test)
    add_executable(html_escape_regression_test test/html_escape_regression.cpp)
    target_include_directories(html_escape_regression_test PRIVATE ${KDAVLIB_INCLUDE_DIR} ${KANGLE_INCLUDE_DIR})
    target_link_libraries(html_escape_regression_test khttpd)
    add_test(NAME html_escape_regression COMMAND html_escape_regression_test)
    add_executable(dav_lock_regression_test test/dav_lock_regression.cpp module/webdav/KDavLock.cpp)
    target_include_directories(dav_lock_regression_test PRIVATE ${KANGLE_INCLUDE_DIR} ${CMAKE_CURRENT_SOURCE_DIR}/module/webdav)
    target_link_libraries(dav_lock_regression_test khttpd)
    add_test(NAME dav_lock_regression COMMAND dav_lock_regression_test)
    add_library(api_functional_fixture MODULE test/api_functional_fixture.cpp)
    set_property(TARGET api_functional_fixture PROPERTY PREFIX "")
    target_include_directories(api_functional_fixture PRIVATE ${KANGLE_INCLUDE_DIR})
    if (CMAKE_VERSION VERSION_LESS "3.12")
        find_package(PythonInterp 3.7 REQUIRED)
    else()
        find_package(Python3 3.7 REQUIRED COMPONENTS Interpreter)
        set(PYTHON_EXECUTABLE "${Python3_EXECUTABLE}")
    endif()
    add_test(NAME native_dependencies
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/native_dependencies_regression.py"
            "$<TARGET_FILE:kangle>" "${CMAKE_CURRENT_BINARY_DIR}/native-build-$<CONFIG>.json")
    set_tests_properties(native_dependencies PROPERTIES TIMEOUT 60 LABELS "unit;dependencies")
    add_test(NAME sqlite_provider
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/sqlite_provider_regression.py"
            --cmake "${CMAKE_COMMAND}")
    set_tests_properties(sqlite_provider PROPERTIES TIMEOUT 300 LABELS "integration;dependencies")
    add_executable(config_file_security_regression_test test/config_file_security_fixture.cpp)
    target_include_directories(config_file_security_regression_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/include)
    if (WIN32)
        target_link_libraries(config_file_security_regression_test advapi32)
        target_compile_definitions(config_file_security_regression_test PRIVATE _CRT_SECURE_NO_WARNINGS)
    endif()
    add_test(NAME config_file_security
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/config_file_security_regression.py"
            "$<TARGET_FILE:config_file_security_regression_test>")
    set_tests_properties(config_file_security PROPERTIES TIMEOUT 45 LABELS "unit;config;security")
    add_test(NAME config_permissions
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/config_permissions_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(config_permissions PROPERTIES TIMEOUT 90 LABELS "integration;config;security")
    add_executable(request_rate_regression_test test/request_rate_regression.cpp src/KRequestRate.cpp)
    target_include_directories(request_rate_regression_test PRIVATE ${KANGLE_INCLUDE_DIR})
    target_link_libraries(request_rate_regression_test ${KANGLE_LIBS})
    target_compile_definitions(request_rate_regression_test PRIVATE kgl_monotonic_msec=kangle_test_rate_msec)
    add_test(NAME request_rate_core COMMAND request_rate_regression_test)
    set_tests_properties(request_rate_core PROPERTIES TIMEOUT 30 LABELS "unit;rate;security")
    add_executable(header_clock_regression_test test/header_clock_regression.cpp)
    target_include_directories(header_clock_regression_test PRIVATE ${KANGLE_INCLUDE_DIR})
    target_link_libraries(header_clock_regression_test khttpd)
    target_compile_definitions(header_clock_regression_test PRIVATE kgl_monotonic_msec=kangle_test_header_msec)
    if (WIN32)
        target_compile_definitions(header_clock_regression_test PRIVATE _CRT_SECURE_NO_WARNINGS)
    endif()
    add_test(NAME header_clock_core COMMAND header_clock_regression_test)
    set_tests_properties(header_clock_core PROPERTIES TIMEOUT 30 LABELS "unit;http;timeout;clock")
    add_test(NAME manage_rate
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/manage_rate_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(manage_rate PROPERTIES TIMEOUT 60 LABELS "integration;rate;security")
    add_test(NAME manage_refusal_classifier
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/manage_form_csrf_regression.py" --selftest)
    set_tests_properties(manage_refusal_classifier PROPERTIES TIMEOUT 15 LABELS "unit")
    add_test(NAME manage_host_allowlist
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/manage_form_csrf_regression.py"
            "$<TARGET_FILE:kangle>" --manage-host)
    set_tests_properties(manage_host_allowlist PROPERTIES TIMEOUT 60 LABELS "integration")
    add_test(NAME config_roundtrip
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/config_roundtrip_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(config_roundtrip PROPERTIES TIMEOUT 90 LABELS "integration;config")
    add_test(NAME settings_transaction
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/settings_transaction_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(settings_transaction PROPERTIES TIMEOUT 90 LABELS "integration;config")
    add_test(NAME connection_list_limit
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/connection_list_limit_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(connection_list_limit PROPERTIES TIMEOUT 90 LABELS "integration")
    add_test(NAME connect_admission
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/connect_admission_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(connect_admission PROPERTIES TIMEOUT 90 LABELS "integration")
    if (CMAKE_SYSTEM_NAME STREQUAL "Linux")
        # Compile only the current selector sources in a controller-owned temp
        # directory; no full server build, copied headers, or privileged clock
        # set.  Include paths and platform libraries come from this configure:
        # the fixture links librt/librt-equivalents exactly as kasync does.
        get_filename_component(KANGLE_CLOCK_CONFIG_INCLUDE "${KASYNC_CONFIG_HEADER}" DIRECTORY)
        include(CheckLibraryExists)
        check_library_exists(rt clock_gettime "" KANGLE_HAVE_LIBRT)
        check_library_exists(pthread pthread_key_create "" KANGLE_HAVE_LIBPTHREAD)
        set(KANGLE_CLOCK_TEST_ARGS --source "${CMAKE_CURRENT_SOURCE_DIR}" --cc "${CMAKE_C_COMPILER}"
            --include "${KANGLE_CLOCK_CONFIG_INCLUDE}")
        foreach (KANGLE_CLOCK_LIB rt pthread)
            string(TOUPPER "${KANGLE_CLOCK_LIB}" KANGLE_CLOCK_LIB_UPPER)
            if (KANGLE_HAVE_LIB${KANGLE_CLOCK_LIB_UPPER})
                list(APPEND KANGLE_CLOCK_TEST_ARGS --link-library "${KANGLE_CLOCK_LIB}")
            endif()
        endforeach()
        add_test(NAME socket_clock_regression
            COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/socket_clock_regression.py"
                ${KANGLE_CLOCK_TEST_ARGS})
        set_tests_properties(socket_clock_regression PROPERTIES TIMEOUT 100 LABELS "unit;linux;clock")
        add_test(NAME header_clock
            COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/header_clock_regression.py"
                "$<TARGET_FILE:kangle>" --cc "${CMAKE_C_COMPILER}")
        set_tests_properties(header_clock PROPERTIES TIMEOUT 150 LABELS "integration;linux;http;timeout;clock;long")
        add_test(NAME idle_reclaim
            COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/idle_reclaim_regression.py" "$<TARGET_FILE:kangle>")
        set_tests_properties(idle_reclaim PROPERTIES TIMEOUT 90 LABELS "integration")
    endif()
    add_test(NAME connect_timeout
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/connect_timeout_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(connect_timeout PROPERTIES TIMEOUT 150 LABELS "integration")
    add_test(NAME access_log_credentials
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/access_log_credential_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(access_log_credentials PROPERTIES TIMEOUT 90 LABELS "integration")
    add_test(NAME password_storage
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/password_storage_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(password_storage PROPERTIES TIMEOUT 120 LABELS "integration")
    add_test(NAME request_budget
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/request_budget_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(request_budget PROPERTIES TIMEOUT 120 LABELS "integration")
    add_test(NAME rate_budget
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/rate_budget_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(rate_budget PROPERTIES TIMEOUT 120 LABELS "integration")
    add_test(NAME digest_auth
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/digest_auth_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(digest_auth PROPERTIES TIMEOUT 120 LABELS "integration")
    # 65537 challenges are needed to reach a 65536-entry cap; ~30 s on loopback.
    add_test(NAME digest_session_limit
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/digest_session_limit_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(digest_session_limit PROPERTIES TIMEOUT 300 LABELS "integration")
    add_test(NAME header_read_timeout
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/header_read_timeout_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(header_read_timeout PROPERTIES TIMEOUT 180 LABELS "integration")
    add_test(NAME header_read_deadline
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/header_read_deadline_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(header_read_deadline PROPERTIES TIMEOUT 120 LABELS "integration;http;timeout;long")
    add_test(NAME header_timeout_observer
        COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/header_timeout_observer_regression.py")
    set_tests_properties(header_timeout_observer PROPERTIES TIMEOUT 30 LABELS "unit;http;timeout")
    add_test(NAME header_field_limits
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/header_field_limits_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(header_field_limits PROPERTIES TIMEOUT 120 LABELS "integration")
    add_test(NAME auth_delay
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/auth_delay_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(auth_delay PROPERTIES TIMEOUT 120 LABELS "integration")
    # Pure HTTP against a local origin: no TLS, no h2, no OpenSSL CLI.
    add_test(NAME queue_budget
        COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/queue_budget_regression.py"
            "$<TARGET_FILE:kangle>")
    set_tests_properties(queue_budget PROPERTIES TIMEOUT 180 LABELS "integration")
    if (NOT HTTP_PROXY)
        add_executable(vhs_sqlite_result_regression_test
            test/vhs_sqlite_result_regression.cpp module/vhs_sqlite/vhs_sqlite.cpp)
        target_include_directories(vhs_sqlite_result_regression_test PRIVATE
            ${KANGLE_INCLUDE_DIR} ${CMAKE_CURRENT_SOURCE_DIR}/module/vhs_sqlite)
        target_link_libraries(vhs_sqlite_result_regression_test ${SQLITE3_LIB})
        add_test(NAME vhs_sqlite_results COMMAND vhs_sqlite_result_regression_test)
        set_tests_properties(vhs_sqlite_results PROPERTIES TIMEOUT 30 LABELS "unit;database")
        # Only this uninstalled module has a fault adapter; the release module
        # and server do not inspect the test environment variable.
        add_library(vhs_sqlite_fault_fixture MODULE
            module/vhs_sqlite/vhs_sqlite.cpp test/vhs_sqlite_fault_fixture.cpp)
        if (WIN32)
            target_sources(vhs_sqlite_fault_fixture PRIVATE test/vhs_sqlite_fault_fixture.def)
            target_compile_definitions(vhs_sqlite_fault_fixture PRIVATE _CRT_SECURE_NO_WARNINGS)
        endif()
        set_property(TARGET vhs_sqlite_fault_fixture PROPERTY PREFIX "")
        target_include_directories(vhs_sqlite_fault_fixture PRIVATE ${KANGLE_INCLUDE_DIR})
        target_compile_definitions(vhs_sqlite_fault_fixture PRIVATE
            sqlite3_step=kangle_test_sqlite_step)
        target_link_libraries(vhs_sqlite_fault_fixture ${SQLITE3_LIB})
        add_test(NAME vhs_sqlite_reload
            COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/vhs_sqlite_reload_regression.py"
                "$<TARGET_FILE:kangle>" "$<TARGET_FILE:vhs_sqlite_fault_fixture>")
        set_tests_properties(vhs_sqlite_reload PROPERTIES TIMEOUT 120 LABELS "integration;database;reload")
        add_test(NAME startup_ready
            COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/startup_ready_regression.py"
                "$<TARGET_FILE:kangle>")
        set_tests_properties(startup_ready PROPERTIES TIMEOUT 60 LABELS "integration")
        if (WIN32 OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
            add_test(NAME reload_stability
                COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/reload_stability_regression.py"
                    "$<TARGET_FILE:kangle>")
            add_test(NAME reload_control
                COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/reload_stability_regression.py"
                    "$<TARGET_FILE:kangle>" --template test/control-config-smoke.xml --uncached)
            set_tests_properties(reload_stability reload_control PROPERTIES TIMEOUT 90 LABELS "integration;reload")
        endif()
        set(QUEUE_TRANSPORT_CHECKS)
        if (CMAKE_SYSTEM_NAME STREQUAL "Linux" AND NOT LINUX_IOURING)
            list(APPEND QUEUE_TRANSPORT_CHECKS --epoll-reset)
        endif()
        add_test(NAME queue_wait
            COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/queue_wait_regression.py"
                "$<TARGET_FILE:kangle>")
        add_test(NAME queue_lifecycle
            COMMAND "${PYTHON_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/test/queue_wait_regression.py"
                "$<TARGET_FILE:kangle>" --lifecycle 128 ${QUEUE_TRANSPORT_CHECKS})
        set_tests_properties(queue_wait queue_lifecycle PROPERTIES TIMEOUT 90 LABELS "integration;queue")
    endif()
    # Only the HTTP/2 half of the body budget needs the h2 client and a TLS
    # listener; the HTTP/1 assertions use nothing beyond the standard library.
    execute_process(COMMAND "${PYTHON_EXECUTABLE}" -c "import h2, h2.config, h2.connection, h2.events; assert tuple(int(n) for n in h2.__version__.split('.')[:2]) >= (3, 2)"
        RESULT_VARIABLE KANGLE_BODY_H2_RESULT OUTPUT_QUIET ERROR_QUIET)
    find_program(KANGLE_BODY_OPENSSL NAMES openssl)
    if (KANGLE_BODY_H2_RESULT EQUAL 0 AND KANGLE_BODY_OPENSSL)
        add_test(NAME body_budget
            COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/body_budget_regression.py"
                "$<TARGET_FILE:kangle>")
        set_tests_properties(body_budget PROPERTIES TIMEOUT 120 LABELS "integration"
            ENVIRONMENT "KANGLE_TEST_OPENSSL=${KANGLE_BODY_OPENSSL}")
    else()
        message(STATUS "body_budget skipped: needs Python h2>=3.2 and the OpenSSL CLI")
    endif()
    # The io budget regression only needs a TLS listener and a certificate, so
    # it stays available where h2 is missing.
    if (KANGLE_BODY_OPENSSL)
        add_test(NAME io_budget
            COMMAND "${PYTHON_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/test/io_budget_regression.py"
                "$<TARGET_FILE:kangle>" "${KANGLE_BODY_OPENSSL}")
        set_tests_properties(io_budget PROPERTIES TIMEOUT 180 LABELS "integration")
    else()
        message(STATUS "io_budget skipped: needs the OpenSSL CLI for a test certificate")
    endif()
    set(KANGLE_TEST_RUNNER "${CMAKE_CURRENT_SOURCE_DIR}/test/ctest_runner.py")
    add_test(NAME test_kangle
        COMMAND "${PYTHON_EXECUTABLE}" "${KANGLE_TEST_RUNNER}"
            --source "${CMAKE_CURRENT_SOURCE_DIR}"
            --work-dir "${CMAKE_CURRENT_BINARY_DIR}/Testing/kangle"
            --kangle "$<TARGET_FILE:kangle>")
    set_tests_properties(test_kangle PROPERTIES TIMEOUT 240 LABELS "integration")

    option(KANGLE_ENABLE_HTTP_PROTOCOL_TESTS "Enable HTTP/TLS regressions requiring Python h2 and OpenSSL CLI" OFF)
    if (KANGLE_ENABLE_HTTP_PROTOCOL_TESTS)
        execute_process(COMMAND "${PYTHON_EXECUTABLE}" -c "import h2, h2.config, h2.connection, h2.events; assert tuple(int(n) for n in h2.__version__.split('.')[:2]) >= (3, 2)"
            RESULT_VARIABLE KANGLE_H2_RESULT)
        find_program(KANGLE_OPENSSL_EXECUTABLE NAMES openssl)
        if (NOT KANGLE_H2_RESULT EQUAL 0 OR NOT KANGLE_OPENSSL_EXECUTABLE)
            message(FATAL_ERROR "HTTP protocol tests require Python h2>=3.2 and the OpenSSL CLI")
        endif()
        add_test(NAME test_kangle_http_protocol
            COMMAND "${PYTHON_EXECUTABLE}" "${KANGLE_TEST_RUNNER}"
                --source "${CMAKE_CURRENT_SOURCE_DIR}"
                --work-dir "${CMAKE_CURRENT_BINARY_DIR}/Testing/kangle"
                --kangle "$<TARGET_FILE:kangle>"
                --http-protocol --openssl "${KANGLE_OPENSSL_EXECUTABLE}")
        set_tests_properties(test_kangle_http_protocol PROPERTIES TIMEOUT 600 LABELS "integration;http;tls")
    endif()

    # The historical Go suite binds fixed loopback ports,
    # needs Go modules and every helper target, and is not a portable smoke test.
    option(KANGLE_ENABLE_LEGACY_GO_TESTS "Opt in to the fixed-port legacy Go integration suite" OFF)
    if (KANGLE_ENABLE_LEGACY_GO_TESTS)
        if (HTTP_PROXY)
            message(FATAL_ERROR "Legacy Go tests require a non-HTTP_PROXY build")
        endif()
        find_program(KANGLE_GO_EXECUTABLE NAMES go)
        if (NOT KANGLE_GO_EXECUTABLE)
            message(FATAL_ERROR "Legacy Go tests require Go and its module dependencies")
        endif()
        # Resolve the helper from its build target, including multi-config paths.
        # Retain an explicit prebuilt fallback for older khttpd revisions.
        if (TARGET webdav_client_example)
            set(KANGLE_LEGACY_WEBDAV_ARTIFACT "$<TARGET_FILE:webdav_client_example>")
        else()
            set(KANGLE_LEGACY_WEBDAV_CLIENT "" CACHE FILEPATH
                "Prebuilt webdav_client_example helper required by the legacy Go suite")
            if (NOT EXISTS "${KANGLE_LEGACY_WEBDAV_CLIENT}" OR IS_DIRECTORY "${KANGLE_LEGACY_WEBDAV_CLIENT}")
                message(FATAL_ERROR "Legacy Go tests require a webdav_client_example target or KANGLE_LEGACY_WEBDAV_CLIENT file")
            endif()
            get_filename_component(KANGLE_LEGACY_WEBDAV_ARTIFACT "${KANGLE_LEGACY_WEBDAV_CLIENT}" ABSOLUTE)
        endif()
        add_test(NAME test_kangle_legacy_go
            COMMAND "${PYTHON_EXECUTABLE}" "${KANGLE_TEST_RUNNER}"
                --source "${CMAKE_CURRENT_SOURCE_DIR}"
                --work-dir "${CMAKE_CURRENT_BINARY_DIR}/Testing/kangle"
                --kangle "$<TARGET_FILE:kangle>" --legacy-go "${KANGLE_GO_EXECUTABLE}"
                --child "$<TARGET_FILE:test_child>"
                --artifact "$<TARGET_FILE:extworker>"
                --artifact "$<TARGET_FILE:testdso>"
                --artifact "$<TARGET_FILE:vhs_sqlite>"
                --artifact "$<TARGET_FILE:webdav>"
                --artifact "${KANGLE_LEGACY_WEBDAV_ARTIFACT}")
        set_tests_properties(test_kangle_legacy_go PROPERTIES
            TIMEOUT 960 RUN_SERIAL TRUE LABELS "integration;legacy;fixed-ports")
    endif()
endif()
set(CPACK_SOURCE_IGNORE_FILES "${PROJECT_BINARY_DIR};/.git/;.gitignore;/.vscode;/var;/test/bin;/test/cache;/test/var;/test/tmp;/test/ext;/test/webadmin")
install(TARGETS kangle
     RUNTIME DESTINATION bin 
     LIBRARY DESTINATION bin
     )

install(FILES 
     ${KANGLE_DIR}/include/ksapi.h 
     ${KANGLE_DIR}/kasync/include/kfeature.h    
     ${KANGLE_DIR}/kasync/include/kforwin32.h     
     # The two generated headers now come from their build trees, not the sources.
     ${KASYNC_CONFIG_HEADER}
     ${KHTTPD_CONFIG_HEADER}
     TYPE INCLUDE)
install(DIRECTORY
    ${KANGLE_DIR}/webadmin/
    DESTINATION "webadmin"
    PATTERN "index.html" EXCLUDE
    PATTERN "assets" EXCLUDE
    )
set(KANGLE_CONSOLE_DIST "" CACHE PATH "Optional built Vue console directory (index.html and assets)")
if (KANGLE_CONSOLE_DIST)
    file(GLOB KANGLE_CONSOLE_JS "${KANGLE_CONSOLE_DIST}/assets/*.js")
    if (NOT EXISTS "${KANGLE_CONSOLE_DIST}/index.html" OR NOT KANGLE_CONSOLE_JS)
        message(FATAL_ERROR "KANGLE_CONSOLE_DIST must contain a built index.html and assets/*.js")
    endif()
    install(FILES "${KANGLE_CONSOLE_DIST}/index.html" DESTINATION webadmin)
    install(DIRECTORY "${KANGLE_CONSOLE_DIST}/assets" DESTINATION webadmin)
endif()
install(FILES
    ${KANGLE_DIR}/etc/config-default.xml
    DESTINATION etc)
    
set(CPACK_PACKAGE_NAME "kangle")
############ NSIS ####################
set(CPACK_NSIS_DISPLAY_NAME "kangle")
set(CPACK_NSIS_EXTRA_INSTALL_COMMANDS "ExecWait '$INSTDIR/bin/kangle.exe --install'")
set(CPACK_NSIS_EXTRA_UNINSTALL_COMMANDS "ExecWait '$INSTDIR/bin/kangle.exe --uninstall'")
############ NSIS END ################
include(CPack)
