#include "GesturePreprocess.h"
#include <cfenv>
#include <iomanip>
#include <iostream>
#include <string>
#include <vector>
using namespace GestureV2;

static void prepared(const Prepared& output) {
    std::cout << output.used_start << ' ' << output.used_end << ' ' << output.weak_signal << '\n';
    for (const auto& pair : output.features) std::cout << pair[0] << ' ' << pair[1] << '\n';
}
int main() {
    std::fesetround(FE_TONEAREST);
    std::cout << std::setprecision(9);
    char mode;
    size_t count;
    int manual;
    std::cin >> mode >> manual >> count;
    if (mode == 'H') { std::cout << profileName() << '\n' << profileHash() << '\n'; return 0; }
    if (mode == 'Q') {
        for (size_t i = 0; i < count; ++i) {
            float value, scale; int zero;
            std::cin >> value >> scale >> zero;
            std::cout << int(quantize(value, scale, zero)) << '\n';
        }
        return 0;
    }
    std::vector<Frame> frames(count);
    for (auto& frame : frames)
        std::cin >> frame.seq >> frame.t_us >> frame.gx >> frame.gz >> frame.flags >> frame.dropped;
    if (mode == 'P') {
        Prepared output;
        const char* error = "";
        if (!preprocess(frames.data(), frames.size(), manual, output, error)) {
            std::cout << "error " << error << '\n'; return 0;
        }
        std::cout << "ok\n";
        prepared(output);
        return 0;
    }
    Segmenter segmenter;
    for (size_t i = 0; i < frames.size(); ++i) {
        auto result = segmenter.feed(frames[i]);
        if (result.status == Status::None) continue;
        std::cout << (result.status == Status::Complete ? "complete" : "rejected") << ' '
                  << i << ' ' << result.frames.size() << ' '
                  << (result.frames.empty() ? 0 : result.frames.front().seq) << ' '
                  << (result.frames.empty() ? 0 : result.frames.back().seq) << '\n';
        if (result.status == Status::Complete) {
            Prepared output; const char* error = "";
            if (!preprocess(result.frames.data(), result.frames.size(), false, output, error)) return 2;
            prepared(output);
        }
    }
}
