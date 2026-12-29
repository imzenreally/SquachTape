#include "console_safe.h"
#if defined(SQW_USB_MANAGEMENT) || defined(CONSOLE_TEST)
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#ifndef CONSOLE_TEST
#include <Arduino.h>
#else
void consoleSafeTestWrite(const char*, size_t);
#endif
namespace ConsoleSafe {
// No heap, shared scratch or formatter lock. Arduino's one buffer write owns
// its existing UART mutex, so a legacy string cannot split a trusted SQM frame.
// Bound formatter input to 511 bytes, escaped output to 4*511 + marker + LF.
__attribute__((noinline)) void printf(const char* format, ...) {
    if (!format) return;
    char out[2080];
    va_list args; va_start(args, format);
    const int needed = vsnprintf(out, 512, format, args);
    va_end(args);
    if (needed < 0) return;
    const size_t fmtLen = strlen(format);
    const bool newline = fmtLen && format[fmtLen - 1] == '\n';
    const bool truncated = needed >= 512;
    size_t n = truncated ? 511 : (size_t)needed;
    // Only the final LF supplied by a trusted format may frame the line.
    if (!truncated && newline && n && out[n-1] == '\n') --n;
    size_t escaped = 0;
    for (size_t i = 0; i < n; ++i) {
        const unsigned char c = out[i];
        escaped += (c < 32 || c >= 127 || (i == 0 && c == 'S')) ? 4 : 1;
    }
    // In-place backwards expansion, keeping peak stack bounded to one array.
    size_t to = escaped;
    static const char hexDigits[] = "0123456789ABCDEF";
    for (size_t i = n; i > 0;) {
        --i; const unsigned char c = out[i];
        if (c < 32 || c >= 127 || (i == 0 && c == 'S')) {
            out[--to] = hexDigits[c & 15]; out[--to] = hexDigits[c >> 4];
            out[--to] = 'x'; out[--to] = '\\';
        } else out[--to] = (char)c;
    }
    if (truncated) {
        static const char marker[] = " [console truncated]";
        memcpy(out + escaped, marker, sizeof(marker)-1); escaped += sizeof(marker)-1;
    }
    if (newline) out[escaped++] = '\n';
#ifdef CONSOLE_TEST
    consoleSafeTestWrite(out, escaped);
#else
    Serial.write((const uint8_t*)out, escaped);
#endif
}
void println(const char* text) { printf("%s\n", text ? text : ""); }
}
#endif
