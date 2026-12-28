cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
# cJSON calls itself for each level of an answer, and 200 of them are more than the main task's stack holds. The controller uses two or three.
idf_build_set_property(COMPILE_DEFINITIONS "CJSON_NESTING_LIMIT=16" APPEND)
project(dragoman-esp32)
