// Encodes one raw BGRA file with the production still encoder; Python decodes and compares it.
#include "StillPNG.h"
#include <cstdlib>
#include <fstream>
#include <iterator>
#include <thread>
using namespace ipbm;

int main(int argc,char **argv) {
    if(argc!=7) return 2; // input output width height stride turns
    std::ifstream in(argv[1],std::ios::binary);
    const Bytes pixels((std::istreambuf_iterator<char>(in)),{});
    StillPNG still;still.pixels=pixels.data();still.stride=size_t(std::atoi(argv[5]));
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
