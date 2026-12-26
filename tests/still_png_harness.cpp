// Encodes one raw BGRA file with the production still encoder; Python decodes and compares it.
#include "StillPNG.h"
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <sys/mman.h>
#include <thread>
#include <unistd.h>
using namespace ipbm;

// Ends the capture exactly at an unreadable page, so reading one byte too far crashes
// without depending on a sanitizer runtime.
static const uint8_t *guarded(const Bytes& pixels) {
    const size_t page=size_t(getpagesize()),room=(pixels.size()+page-1)/page*page;
    auto *base=static_cast<uint8_t*>(mmap(nullptr,room+page,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANON,-1,0));
    if(base==MAP_FAILED || mprotect(base+room,page,PROT_NONE)) std::exit(5);
    uint8_t *start=base+room-pixels.size();
    std::memcpy(start,pixels.data(),pixels.size());
    return start;
}

int main(int argc,char **argv) {
    if(argc!=7) return 2; // input output width height stride turns
    std::ifstream in(argv[1],std::ios::binary);
    const Bytes pixels((std::istreambuf_iterator<char>(in)),{});
    StillPNG still;still.pixels=guarded(pixels);still.stride=size_t(std::atoi(argv[5]));
    still.geometry.width=uint32_t(std::atoi(argv[3]));still.geometry.height=uint32_t(std::atoi(argv[4]));
    still.geometry.turns=uint32_t(std::atoi(argv[6]));
    if(pixels.size()!=still.stride*still.geometry.height) return 3;
    Bytes png={'p','r','e','f','i','x'}; // The caller's response header must survive.
    const bool ok=still.encode(png,[](size_t count,auto body) {
        std::vector<std::thread> workers;
        for(size_t i=0;i<count;++i) workers.emplace_back([&body,i]{ body(i); });
        for(auto& worker:workers) worker.join();
    });
    if(!ok || std::string(png.begin(),png.begin()+6)!="prefix") return 4;
    std::ofstream(argv[2],std::ios::binary).write(reinterpret_cast<const char*>(png.data())+6,std::streamsize(png.size()-6));
}
