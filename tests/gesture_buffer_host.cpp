#include "gesture_buffer.h"
#include <atomic>
#include <cassert>
#include <thread>

int main() {
    initGestureBuffer();
    g_gesture_buffer.inference_task = reinterpret_cast<void*>(1);
    float first[100][2] = {}, second[100][2] = {};
    for (int i = 0; i < 100; ++i) { first[i][0] = float(i); first[i][1] = float(-i); second[i][0] = second[i][1] = 7; }
    assert(!submitGestureWindow(first));
    setGestureBufferEnabled(true);
    assert(submitGestureWindow(first, 172));
    assert(!submitGestureWindow(second));
    float immutable[200]; uint32_t old_generation = 0;
    uint32_t trigger=0;
    assert(acquireBuffer(immutable, old_generation, &trigger));
    assert(trigger==172);
    assert(gestureGenerationIsCurrent(old_generation));
    assert(submitGestureWindow(second));
    for (int i = 0; i < 100; ++i) {
        assert(immutable[2 * i] == float(i));
        assert(immutable[2 * i + 1] == float(-i));
    }
    setGestureBufferEnabled(false);
    assert(!gestureGenerationIsCurrent(old_generation));
    uint32_t generation = 0;
    assert(!acquireBuffer(immutable, generation));
    setGestureBufferEnabled(true);
    assert(!gestureGenerationIsCurrent(old_generation));
    // The old partial history is never joined to a new inference session.
    for (int i = 0; i < 99; ++i) addSample(float(i), float(-i), i == 98);
    assert(!acquireBuffer(immutable, generation));
    addSample(99, -99, true, 291);
    assert(acquireBuffer(immutable, generation, &trigger));
    assert(trigger==291);
    assert(gestureGenerationIsCurrent(generation));
    assert(generation != old_generation);
    for (int i = 0; i < 100; ++i) assert(immutable[2 * i] == float(i));

    // A producer may prepare the next window while Invoke owns the previous
    // local copy. Every observed copy must remain a whole, immutable window.
    std::atomic<int> received{0};
    constexpr int rounds = 500;
    std::thread consumer([&]() {
        float local[200]; uint32_t ticket;
        while (received.load() < rounds) {
            if (!acquireBuffer(local, ticket)) { std::this_thread::yield(); continue; }
            float expected = local[0];
            std::this_thread::yield();
            for (float value : local) assert(value == expected);
            assert(gestureGenerationIsCurrent(ticket));
            ++received;
        }
    });
    for (int iteration = 0; iteration < rounds; ++iteration) {
        float window[100][2];
        for (auto& row : window) row[0] = row[1] = float(iteration);
        while (!submitGestureWindow(window)) std::this_thread::yield();
    }
    consumer.join();
    assert(received == rounds);
    delete g_gesture_buffer.mutex;
}
