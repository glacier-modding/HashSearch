cmake_minimum_required(VERSION 3.20)
project(HashSearch LANGUAGES C CXX)
find_package(Threads REQUIRED)
include(FetchContent)
if(POLICY CMP0135)
  cmake_policy(SET CMP0135 NEW)
endif()

# Fetch sources only. Skip upstream build targets, tests and optional dependencies.
function(fetch_sources name url checksum)
  FetchContent_Declare(${name}
    URL "${url}"
    URL_HASH "SHA256=${checksum}"
    TLS_VERIFY ON
    SOURCE_SUBDIR hashsearch-no-subproject)
  FetchContent_MakeAvailable(${name})
  set(${name}_SOURCE_DIR "${${name}_SOURCE_DIR}" PARENT_SCOPE)
endfunction()

fetch_sources(httplib
  https://codeload.github.com/yhirose/cpp-httplib/tar.gz/refs/tags/v0.72.0
  9de44ef21c61ed0ab09d2f3d3ee31fb3d51b7c2926c6da4623f409df8ba2f510)
fetch_sources(sqlite_amalgamation
  https://www.sqlite.org/2026/sqlite-amalgamation-3550000.zip
  c3408626159420e3096ff78825648787eb92e3e1250ecbae1ea096cfeb1fd782)
fetch_sources(nlohmann_json
  https://codeload.github.com/nlohmann/json/tar.gz/refs/tags/v3.9.1
  4cf0df69731494668bdd6460ed8cb269b68de9c19ad8c27abc24cd72605b2d5b)

configure_file("${httplib_SOURCE_DIR}/LICENSE" licenses/httplib.LICENSE COPYONLY)
configure_file("${nlohmann_json_SOURCE_DIR}/LICENSE.MIT" licenses/nlohmann-json.LICENSE COPYONLY)

add_library(sqlite STATIC "${sqlite_amalgamation_SOURCE_DIR}/sqlite3.c")
target_include_directories(sqlite PUBLIC "${sqlite_amalgamation_SOURCE_DIR}")
target_compile_definitions(sqlite PRIVATE SQLITE_OMIT_LOAD_EXTENSION SQLITE_THREADSAFE=1)
add_executable(hashsearch hashsearch.cpp)
target_include_directories(hashsearch PRIVATE
  "${httplib_SOURCE_DIR}" "${nlohmann_json_SOURCE_DIR}/single_include")
target_compile_features(hashsearch PRIVATE cxx_std_17)
target_link_libraries(hashsearch PRIVATE sqlite Threads::Threads)
if(WIN32)
  target_compile_definitions(hashsearch PRIVATE NOMINMAX _WIN32_WINNT=0x0A00)
  target_link_libraries(hashsearch PRIVATE ws2_32 crypt32)
endif()
if(MSVC)
  target_compile_options(hashsearch PRIVATE /bigobj /utf-8)
endif()
include(CTest)
if(BUILD_TESTING)
  find_package(Python3 REQUIRED COMPONENTS Interpreter)
  add_test(NAME api COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/api.py" $<TARGET_FILE:hashsearch>)
endif()
