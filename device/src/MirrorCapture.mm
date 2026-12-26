/* Capture mechanism derived from TrollVNC ScreenCapturer.mm, a3e40816.
 * Copyright (c) 2025 82Flex <82flex@gmail.com> and contributors.
 * Copyright 2026 iPhoneBridge contributors. SPDX-License-Identifier: GPL-2.0-only
 * See vendor/COPYING. Original attribution and source inventory: device-sources.lock.json.
 */
#import <UIKit/UIKit.h>
#import <QuartzCore/QuartzCore.h>
#import "MirrorCapture.h"
#import "IOSurfaceSPI.h"
#import "UIScreen+Private.h"
#include "CaptureSchedule.h"
#include "MirrorColor.h"
#include <array>
#include <cmath>
#include <time.h>
extern "C" CFIndex CARenderServerGetDirtyFrameCount(void *);
extern "C" void CARenderServerRenderDisplay(kern_return_t,CFStringRef,IOSurfaceRef,int,int);

@implementation MirrorCapture {
    std::array<std::shared_ptr<MirrorSurface>,3> _surfaces;
    CADisplayLink *_displayLink;
    void (^_tick)(void);
    CFIndex _lastDirty;
    uint64_t _lastTick;
    BOOL _haveFrame;
    int _fps;
    ipbm::CaptureSchedule _schedule;
    dispatch_source_t _wakeTimer,_watchTimer;
    uint64_t _watchUntil;
    BOOL _watching;
    ipbm::CaptureCounters _timing;
}
- (instancetype)initWithFrameRate:(int)fps tick:(void (^)(void))tick {
    if (!(self=[super init])) return nil;
    CGSize size=[[UIScreen mainScreen] _unjailedReferenceBoundsInPixels].size;
    _width=uint32_t(lround(size.width)); _height=uint32_t(lround(size.height));
    if (!_width || !_height || uint64_t(_width)*_height*4+32>ipbm::MaxBody) return nil;
    _fps=fps; _tick=[tick copy];
    size_t row=IOSurfaceAlignProperty(kIOSurfaceBytesPerRow,_width*4);
    CGColorSpaceRef color=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CFPropertyListRef colorProperties=CGColorSpaceCopyPropertyList(color);
    CGColorSpaceRelease(color);
    NSDictionary *properties=@{(__bridge NSString*)kIOSurfaceWidth:@(_width),
        (__bridge NSString*)kIOSurfaceHeight:@(_height),
        (__bridge NSString*)kIOSurfaceBytesPerElement:@4,
        (__bridge NSString*)kIOSurfaceBytesPerRow:@(row),
        (__bridge NSString*)kIOSurfaceAllocSize:@(row*_height),
        (__bridge NSString*)kIOSurfacePixelFormat:@(kCVPixelFormatType_32BGRA),
        (__bridge NSString*)kIOSurfaceColorSpace:CFBridgingRelease(colorProperties)};
    for(auto& slot:_surfaces) {
        slot=std::make_shared<MirrorSurface>();
        IOSurfaceRef surface=IOSurfaceCreate((__bridge CFDictionaryRef)properties);
        if (!surface) return nil;
        NSDictionary *attrs=@{(NSString*)kCVPixelBufferIOSurfacePropertiesKey:@{}};
        CVReturn status=CVPixelBufferCreateWithIOSurface(kCFAllocatorDefault,surface,
            (__bridge CFDictionaryRef)attrs,&slot->pixels);
        CFRelease(surface); if(status!=kCVReturnSuccess) return nil;
        if(!ipbm::attachCaptureColor(slot->pixels)) return nil;
    }
    return self;
}
- (void)start {
    if (_displayLink) return;
    const uint64_t generation=_schedule.start(_fps);
    _wakeTimer=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,DISPATCH_TIMER_STRICT,
                                     dispatch_get_main_queue());
    __weak MirrorCapture *weakSelf=self;
    dispatch_source_set_event_handler(_wakeTimer, ^{
        MirrorCapture *capture=weakSelf;
        if(capture && capture->_schedule.takeWake(generation)) [capture attemptTick];
    });
    dispatch_source_set_timer(_wakeTimer,DISPATCH_TIME_FOREVER,DISPATCH_TIME_FOREVER,0);
    dispatch_activate(_wakeTimer);
    _watchTimer=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,DISPATCH_TIMER_STRICT,
                                       dispatch_get_main_queue());
    dispatch_source_set_event_handler(_watchTimer, ^{ [weakSelf watchTick]; });
    dispatch_source_set_timer(_watchTimer,DISPATCH_TIME_FOREVER,DISPATCH_TIME_FOREVER,0);
    dispatch_activate(_watchTimer);
    _displayLink=[CADisplayLink displayLinkWithTarget:self selector:@selector(tick:)];
    _displayLink.preferredFrameRateRange=CAFrameRateRangeMake(_fps,_fps,_fps);
    [_displayLink addToRunLoop:NSRunLoop.mainRunLoop forMode:NSRunLoopCommonModes];
}
- (void)stop {
    _schedule.stop();
    [_displayLink invalidate]; _displayLink=nil;_lastTick=0;
    if(_wakeTimer) dispatch_source_cancel(_wakeTimer);
    _wakeTimer=nil;
    if(_watchTimer) dispatch_source_cancel(_watchTimer);
    _watchTimer=nil;_watching=NO;_watchUntil=0;
}
// Display ticks alone notice a change up to a whole frame late. While something is
// happening, read the cheap dirty counter every 4 ms; a static screen costs nothing extra.
- (void)expectChange {
    if(!_watchTimer) return;
    _watchUntil=clock_gettime_nsec_np(CLOCK_UPTIME_RAW)+250000000;
    if(_watching) return;
    _watching=YES;
    dispatch_source_set_timer(_watchTimer,DISPATCH_TIME_NOW,4000000,0);
}
- (void)watchTick {
    if(!_watching) return;
    if(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)>=_watchUntil) {
        _watching=NO;
        dispatch_source_set_timer(_watchTimer,DISPATCH_TIME_FOREVER,DISPATCH_TIME_FOREVER,0);
        return;
    }
    if(!_haveFrame || self.dirtyCount==_lastDirty) return;
    _schedule.request();
    [self attemptTick];
}
- (void)tick:(CADisplayLink*)sender {
    if(sender!=_displayLink) return;
    ++_timing.displayTicks;_lastTick=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    _schedule.request();
    [self attemptTick];
}
- (void)attemptTick {
    const uint64_t now=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    const auto plan=_schedule.plan(now);
    if(!plan.generation) return;
    if(plan.delay) {
        // Retain an early display request until the cap deadline instead of
        // dropping it and waiting a full extra display interval.
        if(_schedule.claimWake(plan.generation))
            dispatch_source_set_timer(_wakeTimer,dispatch_time(DISPATCH_TIME_NOW,int64_t(plan.delay)),
                                      DISPATCH_TIME_FOREVER,0);
        return;
    }
    if(!_schedule.beginCapture(plan.generation,now)) return;
    ++_timing.attempts;
    dispatch_source_set_timer(_wakeTimer,DISPATCH_TIME_FOREVER,DISPATCH_TIME_FOREVER,0);
    if(_tick) _tick();
}
- (BOOL)live { return _lastTick && clock_gettime_nsec_np(CLOCK_UPTIME_RAW)-_lastTick<100000000; }
- (CFIndex)dirtyCount { return CARenderServerGetDirtyFrameCount(nullptr); }
- (MirrorFramePtr)captureForced:(BOOL)force {
    const uint64_t began=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    CFIndex dirty=CARenderServerGetDirtyFrameCount(nullptr);
    const uint64_t checked=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    if (!force && _haveFrame && dirty==_lastDirty) { ++_timing.dirtySkips;_schedule.skipped();return {}; }
    std::shared_ptr<MirrorSurface> slot;
    for (auto& candidate:_surfaces) if(candidate->claim()) { slot=candidate; break; }
    if (!slot) { ++_timing.noSurface;return {}; } // Never write a retained surface.
    auto frame=std::make_shared<MirrorFrame>(); frame->surface=slot;frame->dirty=dirty;
    frame->timing.captureBegin=began;frame->timing.dirtyRead=checked;
    // Render only into the claimed BGRA surface; the frame retains its lease
    // through encoder completion. No intermediate surface or transfer is needed.
    CARenderServerRenderDisplay(0,CFSTR("LCD"),CVPixelBufferGetIOSurface(slot->pixels),0,0);
    frame->timing.renderEnd=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    frame->pts=frame->timing.renderEnd;
    frame->timing.pts=frame->pts;frame->timing.transferEnd=frame->pts;
    if(!_haveFrame || dirty!=_lastDirty) [self expectChange];
    _lastDirty=dirty; _haveFrame=YES; return frame;
}
- (ipbm::CaptureCounters)timingCounters { return _timing; }
- (void)dealloc {
    [self stop];
}
@end
