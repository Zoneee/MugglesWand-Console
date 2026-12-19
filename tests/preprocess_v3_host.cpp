#include "GesturePreprocessV3.h"
#include <iomanip>
#include <iostream>
#include <string>
#include <vector>

static void read(GestureV3::Frame& frame) {
    std::cin >> frame.seq >> frame.t_us >> frame.gx >> frame.gz >> frame.flags >> frame.dropped;
}
static void output(const GestureV3::Prepared& prepared) {
    std::cout << prepared.used_start << ' ' << prepared.used_end << ' ' << prepared.weak_signal << '\n';
    for (size_t i=0;i<100;++i) std::cout << prepared.features[i][0] << ' ' << prepared.features[i][1] << '\n';
}
int main() {
    std::cout << std::setprecision(9);
    std::string mode;
    int manual, seeded;
    uint32_t maximum;
    size_t count;
    std::cin >> mode >> manual >> maximum >> seeded >> count;
    if (mode=="H") { std::cout << GestureV3::profileName() << '\n' << GestureV3::profileHash() << '\n'; return 0; }
    GestureV3::FilterState seed;
    if (seeded) { seed.valid=true; read(seed.previous); std::cin >> seed.gx >> seed.gz; }
    std::vector<GestureV3::Frame> frames(count);
    for(auto& frame:frames) read(frame);
    const char* error="";
    if(mode=="F") {
        GestureV3::Filter filter(seeded?&seed:nullptr);
        for(const auto& raw:frames) {
            GestureV3::Frame filtered;
            if(filter.feed(raw,filtered,error)) std::cout << "ok " << filtered.gx << ' ' << filtered.gz << '\n';
            else std::cout << "error\n";
        }
    } else if(mode=="P") {
        GestureV3::Prepared prepared;
        if(!GestureV3::preprocess(frames.data(),frames.size(),manual,prepared,error,maximum,seeded?&seed:nullptr)) {
            std::cout << "error\n";return 0;
        }
        std::cout << "ok\n";output(prepared);
    } else if(mode=="S") {
        GestureV3::Segmenter segmenter(maximum);
        for(size_t i=0;i<count;++i) {
            auto result=segmenter.feed(frames[i]);
            if(result.status==GestureV3::Status::None) continue;
            std::cout << "event " << i << ' ' << int(result.status) << ' ' << result.start_seq << ' ' << result.end_seq << '\n';
            if(result.status==GestureV3::Status::Complete) output(segmenter.prepared());
        }
        std::cout << "capacity " << segmenter.capacity() << '\n';
    }
}
