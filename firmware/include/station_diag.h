#pragma once
// Only unsolicited call sites opt in. No Serial interception, transaction
// state, queues or locks. Arguments still evaluate; no formatting or I/O.
#if defined(SQW_STATION_QUIET)
namespace StationDiag {
inline void printf(const char*, ...) __attribute__((format(printf,1,2)));
inline void printf(const char*, ...) {}
inline void print(const char*) {}
inline void println(const char* = nullptr) {}
}
#define SQW_DIAG_SAFE StationDiag
#define SQW_DIAG_ETS StationDiag::printf
struct StationDiagnosticSink {
    void printf(const char*, ...) const __attribute__((format(printf,2,3))) {}
    void print(const char*) const {}
    void println(const char* = nullptr) const {}
};
#define SQW_DIAG_SERIAL StationDiagnosticSink()
#else
#define SQW_DIAG_SERIAL Serial
#define SQW_DIAG_SAFE ConsoleSafe
#define SQW_DIAG_ETS ets_printf
#endif
