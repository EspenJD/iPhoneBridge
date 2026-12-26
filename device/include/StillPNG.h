// Copyright 2026 iPhoneBridge contributors. SPDX-License-Identifier: GPL-2.0-only
#pragma once
#include "MirrorProtocol.h"
#include <arm_neon.h>
#include <zlib.h>
#include <cstring>

namespace ipbm {
// A complete, lossless sRGB PNG of one captured BGRA surface, already rotated for
// display. USB carries about 35 MB/s, so sending raw pixels costs far more than
// compressing them here. Independent stripes compress in parallel; their raw deflate
// streams join on sync-flush boundaries into the PNG's single zlib stream.
class StillPNG {
public:
    static constexpr size_t Stripes=12;
    // Higher levels cost more phone time than the USB time they save.
    static constexpr int Level=1;
    const uint8_t *pixels=nullptr; // Portrait BGRA rows.
    size_t stride=0;
    Geometry geometry;

    // parallel(count, body) runs body(0..<count) in any order and returns when all finish.
    template<class Parallel> bool encode(Bytes& png,Parallel parallel) const {
        const uint32_t height=geometry.displayHeight();
        const size_t count=std::min<size_t>(Stripes,height);
        if(!pixels || !count || !geometry.displayWidth()) return false;
        std::vector<Stripe> stripes(count);
        parallel(count,[&](size_t i) {
            stripes[i].ok=compress(stripes[i],uint32_t(height*i/count),uint32_t(height*(i+1)/count),i==0,i+1==count);
        });
        size_t total=128;uLong adler=adler32(0,nullptr,0);
        for(const auto& stripe:stripes) {
            if(!stripe.ok) return false;
            total+=stripe.chunk.size();
            adler=adler32_combine(adler,stripe.adler,z_off_t(stripe.raw));
        }
        png.reserve(png.size()+total);
        static constexpr uint8_t signature[]={137,80,78,71,13,10,26,10};
        png.insert(png.end(),signature,signature+sizeof(signature));
        Bytes header;put32(header,geometry.displayWidth());put32(header,height);
        header.insert(header.end(),{8,2,0,0,0}); // 8-bit RGB, no interlace.
        chunk(png,"IHDR",header);
        chunk(png,"sRGB",{0}); // The capture API renders sRGB, even on Display P3 phones.
        for(const auto& stripe:stripes) png.insert(png.end(),stripe.chunk.begin(),stripe.chunk.end());
        Bytes checksum;put32(checksum,uint32_t(adler));
        chunk(png,"IDAT",checksum);chunk(png,"IEND",{});
        return true;
    }

private:
    static constexpr size_t Bpp=3,Margin=16;
    struct Stripe { Bytes chunk;uLong adler=0;size_t raw=0;bool ok=false; };

    static void store32(uint8_t *p,uint32_t x) {
        p[0]=uint8_t(x>>24);p[1]=uint8_t(x>>16);p[2]=uint8_t(x>>8);p[3]=uint8_t(x);
    }
    static void chunk(Bytes& out,const char *type,const Bytes& data) {
        put32(out,uint32_t(data.size()));const size_t start=out.size();
        out.insert(out.end(),type,type+4);out.insert(out.end(),data.begin(),data.end());
        put32(out,uint32_t(crc32(0,out.data()+start,uInt(out.size()-start))));
    }

    // Oriented RGB for output rows [y,y+count), using the same mapping as input coordinates.
    void rows(uint32_t y,uint32_t count,uint8_t *out,size_t pitch) const {
        const uint32_t w=geometry.width,h=geometry.height,turns=geometry.turns&3;
        if(turns==0) {
            for(uint32_t r=0;r<count;++r) {
                const uint8_t *s=pixels+size_t(y+r)*stride;uint8_t *d=out+r*pitch;uint32_t x=0;
                for(;x+16<=w;x+=16,s+=64,d+=48) {
                    const uint8x16x4_t p=vld4q_u8(s);
                    vst3q_u8(d,(uint8x16x3_t{{p.val[2],p.val[1],p.val[0]}}));
                }
                for(;x<w;++x,s+=4,d+=3) { d[0]=s[2];d[1]=s[1];d[2]=s[0]; }
            }
        } else if(turns==2) {
            for(uint32_t r=0;r<count;++r) {
                const uint8_t *s=pixels+size_t(h-1-y-r)*stride+size_t(w-1)*4;uint8_t *d=out+r*pitch;
                for(uint32_t x=0;x<w;++x,s-=4,d+=3) { d[0]=s[2];d[1]=s[1];d[2]=s[0]; }
            }
        } else {
            // Quarter turns read a source column per output row; walk source rows once per band.
            for(uint32_t x=0;x<h;++x) {
                const uint8_t *s=pixels+size_t(turns==1?h-1-x:x)*stride;uint8_t *d=out+size_t(x)*3;
                for(uint32_t r=0;r<count;++r,d+=pitch) {
                    const uint8_t *p=s+size_t(turns==1?y+r:w-1-y-r)*4;
                    d[0]=p[2];d[1]=p[1];d[2]=p[0];
                }
            }
        }
    }

    static uint8x16_t paeth(uint8x16_t a,uint8x16_t b,uint8x16_t c) {
        const uint8x16_t pa=vabdq_u8(b,c),pb=vabdq_u8(a,c);
        // |a+b-2c| is the sum of both distances when they share a sign, else their difference.
        // Saturation cannot change either comparison below.
        const uint8x16_t same=vceqq_u8(vcgeq_u8(a,c),vcgeq_u8(b,c));
        const uint8x16_t pc=vbslq_u8(same,vqaddq_u8(pa,pb),vabdq_u8(pa,pb));
        const uint8x16_t left=vandq_u8(vcleq_u8(pa,pb),vcleq_u8(pa,pc));
        return vbslq_u8(left,a,vbslq_u8(vcleq_u8(pb,pc),b,c));
    }
    static uint32_t cost(uint8x16_t residual) {
        return vaddlvq_u8(vreinterpretq_u8_s8(vabsq_s8(vreinterpretq_s8_u8(residual))));
    }
    // PNG's minimum-sum-of-absolute-residuals heuristic over all five filters. Both rows
    // have zeroed margins on each side, so whole vectors never need a scalar tail.
    static uint8_t choose(const uint8_t *row,const uint8_t *above,size_t size) {
        uint32_t none=0,sub=0,up=0,average=0,path=0;
        for(size_t i=0;i<size;i+=16) {
            const uint8x16_t x=vld1q_u8(row+i),a=vld1q_u8(row+i-Bpp),b=vld1q_u8(above+i),c=vld1q_u8(above+i-Bpp);
            none+=cost(x);sub+=cost(vsubq_u8(x,a));up+=cost(vsubq_u8(x,b));
            average+=cost(vsubq_u8(x,vhaddq_u8(a,b)));path+=cost(vsubq_u8(x,paeth(a,b,c)));
        }
        const uint32_t costs[]={up,sub,none,average,path};
        static constexpr uint8_t filters[]={2,1,0,3,4}; // Ties take the cheapest to decode.
        return filters[std::min_element(costs,costs+5)-costs];
    }
    static void filter(uint8_t type,const uint8_t *row,const uint8_t *above,size_t size,uint8_t *out) {
        for(size_t i=0;i<size;i+=16) {
            const uint8x16_t x=vld1q_u8(row+i),a=vld1q_u8(row+i-Bpp),b=vld1q_u8(above+i);
            uint8x16_t predicted=vdupq_n_u8(0);
            switch(type) {
            case 1:predicted=a;break;
            case 2:predicted=b;break;
            case 3:predicted=vhaddq_u8(a,b);break;
            case 4:predicted=paeth(a,b,vld1q_u8(above+i-Bpp));break;
            }
            vst1q_u8(out+i,vsubq_u8(x,predicted));
        }
    }

    bool compress(Stripe& stripe,uint32_t begin,uint32_t end,bool first,bool last) const {
        constexpr uint32_t Band=16;
        const size_t size=size_t(geometry.displayWidth())*Bpp,pitch=size+2*Margin+16;
        // Row 0 of the window holds the row above the band; PNG defines it as zero at the top.
        Bytes window(pitch*(Band+1)),filtered((size+1)*(end-begin)+16);
        uint8_t *const base=window.data()+Margin;
        if(begin) rows(begin-1,1,base,pitch);
        uint8_t *out=filtered.data();
        for(uint32_t y=begin;y<end;) {
            const uint32_t count=std::min(Band,end-y);
            rows(y,count,base+pitch,pitch);
            for(uint32_t r=1;r<=count;++r) {
                const uint8_t *row=base+r*pitch,*above=row-pitch;
                // The next row overwrites this vector-width overrun, or it lands in the slack.
                *out=choose(row,above,size);filter(*out,row,above,size,out+1);out+=size+1;
            }
            std::memcpy(base,base+count*pitch,size);y+=count;
        }
        stripe.raw=(size+1)*(end-begin);
        stripe.adler=adler32(adler32(0,nullptr,0),filtered.data(),uInt(stripe.raw));

        z_stream z={};
        if(deflateInit2(&z,Level,Z_DEFLATED,-15,9,Z_DEFAULT_STRATEGY)!=Z_OK) return false;
        const size_t prefix=first?10:8,bound=deflateBound(&z,uLong(stripe.raw))+16;
        Bytes& chunk=stripe.chunk;chunk.resize(prefix+bound+4);
        std::memcpy(chunk.data()+4,"IDAT",4);
        if(first) { chunk[8]=0x78;chunk[9]=0x01; } // One zlib header for the joined stream.
        z.next_in=filtered.data();z.avail_in=uInt(stripe.raw);
        z.next_out=chunk.data()+prefix;z.avail_out=uInt(bound);
        const int status=deflate(&z,last?Z_FINISH:Z_SYNC_FLUSH);
        const size_t written=z.total_out;
        const bool complete=!z.avail_in && (last?status==Z_STREAM_END:status==Z_OK && z.avail_out);
        deflateEnd(&z);
        if(!complete) return false;
        const size_t data=prefix-8+written;
        store32(chunk.data(),uint32_t(data));
        store32(chunk.data()+8+data,uint32_t(crc32(0,chunk.data()+4,uInt(data+4))));
        chunk.resize(data+12);return true;
    }
};
} // namespace ipbm
