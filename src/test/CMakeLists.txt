include_directories(${CMAKE_INCLUDE_PATH})
include_directories("..")
link_directories("../..")

# ECC set generator (eccset/Nam_5_3_complete_ECC_set.json is shipped; this regenerates it)
add_executable(gen_ecc_set gen_ecc_set.cpp)
# QALM: greedy mode, then the advancing-k (or fixed-k) search (configuration a and the ablations)
add_executable(test_greedy_k_ablation test_greedy_k_ablation.cpp)
# QALM configuration b: greedy k <= 2, then a single fixed-k search pass
add_executable(test_qalm test_qalm.cpp)
# Quartz baseline (greedy pass, then Quartz's backtracking search)
add_executable(test_original test_original.cpp)

if(BUILD_TESTING)
    add_executable(test_rotation_precision test_rotation_precision.cpp)
    add_test(NAME rotation_precision COMMAND test_rotation_precision)
endif()

# ROQC once before and once after the fixed-depth search.
add_executable(test_endpoints test_endpoints.cpp)
# Only this driver packs large S248 candidates. Keep the library and all
# other experiments usable without LZ4.
find_library(ENDPOINT_LZ4 NAMES lz4 liblz4.so.1)
if(ENDPOINT_LZ4)
    target_compile_definitions(test_endpoints PRIVATE QALM_ENDPOINT_LZ4)
    target_link_libraries(test_endpoints ${ENDPOINT_LZ4})
else()
    message(STATUS "liblz4 not found. Large S248 endpoint runs are unavailable.")
endif()

if(BUILD_TESTING AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
    set(endpoint_test_args "")
    if(ENDPOINT_LZ4)
        list(APPEND endpoint_test_args --packed)
    endif()
    add_test(NAME endpoints
        COMMAND ${Python_EXECUTABLE}
                ${PROJECT_SOURCE_DIR}/repro/harness/check_endpoints.py
                $<TARGET_FILE:test_endpoints> ${endpoint_test_args})
endif()
