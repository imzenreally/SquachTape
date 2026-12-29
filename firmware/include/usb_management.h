#pragma once
namespace UsbManagement {
// Only SQW_USB_MANAGEMENT builds register this separate, closed dispatcher.
bool handle(const char* line);
void tick();
void malformed();
}
#if defined(SQW_USB_MANAGEMENT)
#include "state.h"
class DetectionEngine;
namespace UsbManagement {
struct LogRow {
    uint32_t firstSeen;
    uint16_t hits;
    uint8_t mac[6], channel;
    int8_t rssi;
    DetectionType type;
    Confidence conf;
    bool active, restored;
    char vendor[27]; // no terminator means overlong: reject R, never truncate
};
// Loop only. Returned rows remain owned by the station until next LOG.
const LogRow* captureLog(DetectionEngine* source, uint8_t& total);
bool logValid();
}
#endif
