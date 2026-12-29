#pragma once
#include <stddef.h>
#if !defined(SQW_USB_MANAGEMENT) && !defined(CONSOLE_TEST) && !defined(CONSOLE_RED)
#include <Arduino.h>
#endif
namespace ConsoleSafe {
// Output-only escaping. The trusted format owns the optional final LF.
// Network/model/storage bytes are never modified. One bounded UART write.
#if defined(SQW_USB_MANAGEMENT) || defined(CONSOLE_TEST) || defined(CONSOLE_RED)
void printf(const char* format, ...) __attribute__((format(printf,1,2)));
void println(const char* text);
#else
template<class... Args> inline void printf(const char* format, Args... args) { Serial.printf(format, args...); }
inline void println(const char* text) { Serial.println(text); }
#endif
}
