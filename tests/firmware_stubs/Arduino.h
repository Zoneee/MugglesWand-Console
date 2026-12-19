#pragma once
// Minimal RTOS boundary for exercising the real firmware mailbox on a host.
#include <cstdint>
#include <mutex>
using SemaphoreHandle_t = std::mutex*;
using TaskHandle_t = void*;
constexpr int portMAX_DELAY = -1;
inline SemaphoreHandle_t xSemaphoreCreateMutex() { return new std::mutex(); }
inline void xSemaphoreTake(SemaphoreHandle_t mutex, int) { mutex->lock(); }
inline void xSemaphoreGive(SemaphoreHandle_t mutex) { mutex->unlock(); }
inline void xTaskNotifyGive(TaskHandle_t) {}
