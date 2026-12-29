#include "usb_management.h"
#if defined(SQW_USB_MANAGEMENT)
#include "usb_management_codec.h"
#include "detection.h"
#include "ignore_list.h"
#include "settings.h"
#include "security.h"
#include "clock.h"
#include <Arduino.h>
#ifndef SQW_ENV
#define SQW_ENV "host-test"
#endif
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "host-test"
#endif
#ifndef SQM_TEST
#include <esp_system.h>
#include <esp_mac.h>
#include <esp_random.h>
#include <mbedtls/sha256.h>
#else
void sqmTestWrite(const char*, size_t);
bool stationTestRead(uint8_t*);
bool stationTestHash(const uint8_t*, size_t, uint8_t*);
void stationTestRandom(uint8_t*);
#endif
extern DetectionEngine engine;
namespace UsbManagement {
using Sqm::Json;
using Sqm::Request;
static char boot[17] = {0};
static Request pending;
static bool active=false;
static unsigned stage=0, cursor=0;
static Detection page[8];
static uint8_t count=0, copied=0;
struct Ignored { uint8_t mac[6]; uint8_t type; };
static Ignored ignored[IgnoreList::MAX];
struct Snooze { uint8_t mac[6]; uint32_t remaining; bool always; };
static Snooze snoozes[IgnoreList::SNOOZE_MAX];
static uint8_t ignoreN=0,snoozeN=0,filter=0,quiet=0;
static DetectionEngine::WatchKind watchKind;
static uint8_t watchMac[6];
// Loop-owned, separate from the SQM page and stream state. No borrowed pointers.
static LogRow frozen[64];
static_assert(sizeof(frozen)<=3072, "station LOG RAM budget");
static uint32_t capturedAt;
static uint8_t frozenCount;
static bool valid;
static bool locked() {
    if(!Security::locked()) return false;
    valid=false;
    return true;
}
bool logValid() {
    if(valid && (locked() || uint32_t(millis()-capturedAt)>=25000u)) valid=false;
    return valid;
}
const LogRow* captureLog(DetectionEngine* source, uint8_t& total) {
    valid=false;
    total=0;
    if(!source || locked()) return nullptr;
    {
        DetectionModelLock lock;
        capturedAt=millis();
        frozenCount=source->logCount();
        if(frozenCount>64) return nullptr;
        for(uint8_t i=0;i<frozenCount;++i) {
            const Detection* p=source->logAt(i);
            if(!p) return nullptr;
            LogRow& r=frozen[i];
            r.firstSeen=p->firstSeen; r.hits=p->hits;
            memcpy(r.mac,p->mac,sizeof r.mac);
            r.channel=p->channel; r.rssi=p->rssi; r.type=p->type; r.conf=p->conf;
            r.active=p->active; r.restored=p->restored;
            const char* label=p->type==DetectionType::MINE ? "" : vendorText(*p);
            memset(r.vendor,0,sizeof r.vendor);
            memcpy(r.vendor,label,strnlen(label,sizeof r.vendor));
        }
    }
    valid=true;
    if(!logValid()) return nullptr;
    total=frozenCount;
    return frozen;
}
static void init() {
    if(boot[0]) return;
#ifdef SQM_TEST
    strcpy(boot,"0123456789ABCDEF");
#else
    snprintf(boot,sizeof boot,"%08lX%08lX",(unsigned long)esp_random(),(unsigned long)esp_random());
#endif
}
static void prefix(Json& j,uint32_t rid,const char* kind) {
    j.add("SQM1 {\"protocol\":1,\"rid\":%lu,\"kind\":\"%s\"",(unsigned long)rid,kind);
    if(!locked()) j.add(",\"boot\":\"%s\"",boot);
}
static void send(Json& j) {
    j.add("}\n");
    if(!j.ok()) {
        // A commit may already have happened: the client must reread, never retry.
        const char* failure="SQM1 {\"protocol\":1,\"rid\":0,\"kind\":\"error\",\"code\":\"response_too_large\",\"persistence\":\"unknown\"}\n";
#ifdef SQM_TEST
        sqmTestWrite(failure,strlen(failure));
#else
        Serial.write((const uint8_t*)failure,strlen(failure));
#endif
        active=false; return;
    }
#ifdef SQM_TEST
    sqmTestWrite(j.data,j.size());
#else
    Serial.write((const uint8_t*)j.data,j.size());
#endif
}
static void error(uint32_t rid,const char* code) { Json j; prefix(j,rid,"error"); j.add(",\"code\":\"%s\"",code); send(j); }
void malformed() { error(0,locked()?"locked":"malformed"); }
static void hexMac(const uint8_t* mac,char* out) { for(unsigned b=0;b<6;b++) snprintf(out+b*2,3,"%02X",mac[b]); }
static void idFor(char* out,char kind,const uint8_t* mac,unsigned type=0,bool ble=false) {
    char h[13]; hexMac(mac,h);
    if(kind=='d') snprintf(out,32,"d:%u:%s",type,h);
    else if(kind=='i') snprintf(out,32,"i:%s",h);
    else snprintf(out,32,"w:%s:%s",ble?"ble":"wifi",h);
}
static bool same(const uint8_t* a,const uint8_t* b) { return memcmp(a,b,6)==0; }
static int ignoreIndex(const uint8_t* mac,bool exact=false) {
    for(uint8_t i=0;i<IgnoreList::count();++i) if(same(mac,IgnoreList::macAt(i))) return i;
    if(exact) return -1;
    for(uint8_t i=0;i<IgnoreList::count();++i) { auto m=IgnoreList::macAt(i); bool eq=true; for(unsigned b=0;b<6;b++) if(mac[b]!=m[5-b]) eq=false; if(eq) return i; }
    return -1;
}
static void watchFields(Json& j) {
    DetectionEngine::WatchKind k; uint8_t mac[6]; engine.managementWatchSnapshot(k,mac);
    j.add(",\"watch_id\":");
    if(k==DetectionEngine::WatchKind::NONE) j.add("null");
    else { char id[32]; idFor(id,'w',mac,0,k==DetectionEngine::WatchKind::BLE); j.text(id,sizeof id); }
}
static void stateFields(Json& j,const uint8_t* mac) {
    const int idx=ignoreIndex(mac); j.add(",\"ignored\":%s,\"matched_ignore_id\":",idx>=0?"true":"false");
    if(idx<0) j.add("null"); else { char id[32]; idFor(id,'i',IgnoreList::macAt(idx)); j.text(id,sizeof id); }
    j.add(",\"ignore_scope\":\"mac_global_reverse_compatible\",\"snoozed\":%s",IgnoreList::snoozed(mac)?"true":"false");
    watchFields(j);
}
template<class Row> static bool supported(const Row& d) {
    bool any=false,allff=true; for(auto c:d.mac) { if(c) any=true; if(c!=255) allff=false; }
    return any && !allff && (uint8_t)d.type<(uint8_t)DetectionType::COUNT && d.type!=DetectionType::LORAWAN && d.channel<=14;
}
static void row(Json& j,const Detection& d) {
    char id[32],h[13],when[16]; idFor(id,'d',d.mac,(unsigned)d.type); hexMac(d.mac,h);
    if(d.restored) Clock::formatEpochStamp(d.firstSeen,when,sizeof when); else Clock::formatStamp(d.firstSeen,when,sizeof when);
    j.add(",\"id\":"); j.text(id,sizeof id); j.add(",\"mac_hex\":\"%s\",\"type\":%u,\"type_label\":",h,(unsigned)d.type); j.text(detectionTypeName(d.type),32);
    // Upstream vendorText is a constant matched-signature label, NOT d.name/SSID.
    j.add(",\"vendor\":"); j.text(vendorText(d),64);
    j.add(",\"rssi\":%d,\"hits\":%u,\"presence\":\"%s\",\"when\":",(int)d.rssi,(unsigned)d.hits,d.restored?"kept":d.active?"here":"gone"); j.text(when,sizeof when);
    j.add(",\"confidence\":%u,\"watchable\":%s,\"writable\":%s,\"watched\":%s",(unsigned)d.conf,supported(d)?"true":"false",supported(d)?"true":"false",engine.isWatched(d.mac,d.channel==0)?"true":"false"); stateFields(j,d.mac);
}
static void result(const Request& r,bool ok,bool changed,const char* persistence,const uint8_t* mac=nullptr) {
    Json j; prefix(j,r.rid,"result"); j.add(",\"op\":\"%s\",\"status\":\"%s\",\"changed\":%s,\"persistence\":\"%s\"",r.op,ok?(changed?"ok":"unchanged"):"error",changed?"true":"false",persistence);
    if(!ok) j.add(",\"code\":\"storage_failed\"");
    if(r.id[0]) { j.add(",\"id\":"); j.text(r.id,sizeof r.id); }
    j.add(",\"requested_value\":%u,\"alert_filter\":%u,\"autoquiet\":%u",r.value,(unsigned)Settings::minConfidence(),(unsigned)Settings::autoQuietAfter());
    if(mac) stateFields(j,mac); else watchFields(j); send(j);
}
// Private Office diagnostic. Only called by the serial loop, never a callback.
#define STATION_BUILD "office-r4"
static void stationHex(char* out, const uint8_t* bytes) {
    static const char digits[]="0123456789ABCDEF";
    for(unsigned i=0;i<16;++i) {
        *out++=digits[bytes[i]>>4];
        *out++=digits[bytes[i]&15];
    }
    *out=0;
}
static bool stationIdentity(char* board, char* session) {
    // Domain-separated pseudonym, not a secret or proof of possession.
    static const char domain[]="office-station/board/v1:";
    uint8_t input[sizeof(domain)-1+6], digest[32], nonce[16];
    memcpy(input,domain,sizeof(domain)-1);
    uint8_t* mac=input+sizeof(domain)-1;
#ifdef SQM_TEST
    if(!stationTestRead(mac)) return false;
#else
    if(esp_efuse_mac_get_default(mac)!=ESP_OK) return false;
#endif
    static const uint8_t zero[6]={};
    if((mac[0]&1) || !memcmp(mac,zero,6)) return false;
#ifdef SQM_TEST
    if(!stationTestHash(input,sizeof input,digest)) return false;
    stationTestRandom(nonce);
#else
    if(mbedtls_sha256_ret(input,sizeof input,digest,0)!=0) return false;
    esp_fill_random(nonce,sizeof nonce);
#endif
    stationHex(session,nonce);
    stationHex(board,digest);
    return true;
}
static uint32_t stationCrc(const char* s) {
    uint32_t crc=0xffffffffu;
    while(*s) {
        crc ^= (uint8_t)*s++;
        for(unsigned b=0;b<8;++b) crc=(crc>>1)^((crc&1)?0xedb88320u:0u);
    }
    return ~crc;
}
// Only watch, suppression and settings are live. No model lock over UART.
static int compactReply(char* out, size_t cap, const char* challenge,
                        const char* session, const char* op) {
    const bool summary=!strcmp(op,"S");
    unsigned index=0;
    if(!summary && (strncmp(op,"R ",2) || !Sqm::number(op+2,index) || index>=64)) return -1;
    if(!logValid() || (!summary && index>=frozenCount)) return -1;
    const unsigned total=frozenCount;
    const LogRow& d=frozen[index]; // summary never reads the row
    uint8_t mac[6];
    DetectionEngine::WatchKind kind;
    IgnoreList::LiveStatus state{};
    bool known;
    bool watched=false;
    {
        DetectionModelLock lock;
        // Do not trigger lazy Preferences::begin or a migration on cold boot.
        known=IgnoreList::liveStatus(summary?nullptr:d.mac,state);
        if(!known) state.ignores=state.snoozes=255;
        engine.managementWatchSnapshot(kind,mac);
        if(!summary) watched=engine.isWatched(d.mac,d.channel==0);
    }
    char h[13];
    if(summary) {
        hexMac(mac,h);
        const char radio=kind==DetectionEngine::WatchKind::NONE?'N':
                         kind==DetectionEngine::WatchKind::BLE?'B':'W';
        return snprintf(out,cap,"SQR2 %s %s S %u %u %u %u %u %c %s",challenge,session,
            (unsigned)total,(unsigned)Settings::minConfidence(),(unsigned)Settings::autoQuietAfter(),
            (unsigned)state.ignores,(unsigned)state.snoozes,radio,radio=='N'?"-":h);
    }
    if((unsigned)d.type>=(unsigned)DetectionType::COUNT || (unsigned)d.conf>2) return -1;
    hexMac(d.mac,h);
    // Never d.name. MINE's tag may be the owner's literal network pattern.
    const char* label=d.vendor;
    char vendor[53]="-";
    const size_t length=strnlen(label,27);
    if(length>26) return -1; // no truncated identities
    for(size_t i=0;i<length;++i) snprintf(vendor+2*i,3,"%02X",(unsigned)(uint8_t)label[i]);
    const unsigned flags=(d.active?1:0)|(d.restored?2:0)|(state.ignored?4:0)|
        (supported(d)?8:0)|(watched?16:0)|((state.always||state.remaining)?32:0)|(state.always?64:0)|
        (known?0:128);
    return snprintf(out,cap,"SQR2 %s %s R %u %u %u %s %u %d %u %u %lu %02X %lu %s",
        challenge,session,(unsigned)total,index,(unsigned)d.type,h,(unsigned)d.channel,
        (int)d.rssi,(unsigned)d.hits,(unsigned)d.conf,(unsigned long)d.firstSeen,
        flags,(unsigned long)state.remaining,vendor);
}
static void stationReply(const char* line) {
    if(locked() || active) return;
    const bool probe=!strncmp(line,"SQD1 ",5);
    if(!probe && strncmp(line,"SQD2 ",5)) return;
    const size_t length=strlen(line);
    if(probe ? length!=37 : (length<72 || line[37]!=' ' || line[70]!=' ')) return;
    char challenge[33]={};
    memcpy(challenge,line+5,32);
    for(unsigned i=0;i<32;++i) if(Sqm::hex(challenge[i])<0) return;
    static char board[33]={}, session[33]={};
    char out[201];
    int n;
    if(probe) {
        if(!board[0] && !stationIdentity(board,session)) return;
        n=snprintf(out,sizeof out,"SQR1 %s %s %s " STATION_BUILD,challenge,board,session);
        if(n!=113) return;
    } else {
        if(!board[0] || memcmp(line+38,session,32)) return;
        n=compactReply(out,sizeof out,challenge,session,line+71);
        if(n<0 || n>190) return;
    }
    const uint32_t crc=stationCrc(out);
    if(snprintf(out+n,sizeof out-n," %08lX\n",(unsigned long)crc)!=10) return;
    if(probe ? locked() : !logValid()) return;
#ifdef SQM_TEST
    sqmTestWrite(out,n+10);
#else
    Serial.write((const uint8_t*)out,n+10);
#endif
}
bool handle(const char* line) {
    if(!strncmp(line,"SQD",3)) { stationReply(line); return true; }
    // Reserve the family prefix, including malformed/unknown versions.
    if(strncmp(line,"SQM",3)) return false;
    init(); Request r;
    if(locked()) { error(0,"locked"); return true; }
    if(!Sqm::parse(line,r)) { error(0,"malformed"); return true; }
    if(active) { error(r.rid,"busy"); return true; }
    if(!strcmp(r.op,"CAPS")) {
        Json j; prefix(j,r.rid,"caps"); j.add(",\"board\":"); j.text(SQW_ENV,64); j.add(",\"firmware\":"); j.text(FIRMWARE_VERSION,64);
        j.add(",\"build\":\"" STATION_BUILD "\",\"max_request_bytes\":127,\"max_response_bytes\":1024,\"max_page_rows\":8,\"capabilities\":{\"list\":true,\"state\":true,\"get\":true,\"ignore\":true,\"watch\":true,\"alert_filter\":true,\"autoquiet\":true,\"persistence_reporting\":true,\"vendor\":true}"); send(j); return true;
    }
    if(strcmp(boot,r.boot)) { error(r.rid,"stale_boot"); return true; }
    if(!strcmp(r.op,"LIST")) {
        if(!engine.managementPage(r.value,page,8,count,copied)) { error(r.rid,"unavailable"); return true; }
        pending=r; active=true; stage=0; cursor=0; return true;
    }
    if(!strcmp(r.op,"STATE")) {
        ignoreN=IgnoreList::count(); for(uint8_t i=0;i<ignoreN;i++) { memcpy(ignored[i].mac,IgnoreList::macAt(i),6); ignored[i].type=(uint8_t)IgnoreList::typeAt(i); }
        snoozeN=IgnoreList::snoozeCount(); uint8_t n=0;
        for(uint8_t i=0;i<snoozeN;i++) if(IgnoreList::snoozeInfo(i,snoozes[n].mac,snoozes[n].remaining,snoozes[n].always)) ++n;
        snoozeN=n; engine.managementWatchSnapshot(watchKind,watchMac);
        filter=(uint8_t)Settings::minConfidence(); quiet=Settings::autoQuietAfter();
        pending=r; active=true; stage=0; cursor=0; return true;
    }
    bool changed=false;
    if(!strcmp(r.op,"ALERT_FILTER")) { bool ok=Settings::setMinConfidenceChecked(r.value,changed); result(r,ok,changed,ok?(changed?"verified_nvs":"unchanged_unverified"):"unknown"); return true; }
    if(!strcmp(r.op,"AUTOQUIET")) { bool ok=Settings::setAutoQuietChecked(r.value,changed); result(r,ok,changed,ok?(changed?"verified_nvs":"unchanged_unverified"):"unknown"); return true; }
    Sqm::Identity id; if(!Sqm::identity(r.id,id)) { error(r.rid,"malformed"); return true; }
    Detection d{}; bool ble=false;
    if(id.kind=='d') { if(!engine.managementResolve(id.type,id.mac,d)) { error(r.rid,"not_found"); return true; } ble=d.channel==0; }
    else if(id.kind=='i') { if(ignoreIndex(id.mac,true)<0) { error(r.rid,"not_found"); return true; } }
    else { if(!engine.isWatched(id.mac,id.ble)) { error(r.rid,"not_found"); return true; } ble=id.ble; }
    if(!strcmp(r.op,"GET")) { Json j; prefix(j,r.rid,"device"); if(id.kind=='d') row(j,d); else { j.add(",\"id\":"); j.text(r.id,sizeof r.id); stateFields(j,id.mac); } send(j); return true; }
    if(!strcmp(r.op,"IGNORE")) {
        if(id.kind=='w' || (id.kind=='d'&&!supported(d))) { error(r.rid,"unavailable"); return true; }
        if(r.value && ignoreIndex(id.mac)<0 && IgnoreList::count()>=IgnoreList::MAX) { error(r.rid,"full"); return true; }
        bool ok=IgnoreList::setChecked(id.mac,id.kind=='d'?d.type:DetectionType::UNKNOWN,r.value,changed); result(r,ok,changed,ok?"verified_nvs":"unknown",id.mac); return true;
    }
    if(id.kind=='i' || (id.kind=='w' && r.value) || (id.kind=='d' && !supported(d))) { error(r.rid,"not_watchable"); return true; }
    changed=engine.managementSetWatch(id.mac,ble,r.value);
    result(r,true,changed,"session_only",id.mac); return true;
}
void tick() {
    if(!active) { logValid(); return; }
    if(locked()) { active=false; error(pending.rid,"locked"); return; }
    Json j;
    if(!strcmp(pending.op,"LIST")) {
        if(stage==0) { prefix(j,pending.rid,"begin"); j.add(",\"op\":\"LIST\",\"consistency\":\"page\",\"offset\":%u,\"captured_count\":%u",pending.value,count); stage=1; }
        else if(cursor<copied) { prefix(j,pending.rid,"row"); j.add(",\"offset\":%u",pending.value+cursor); row(j,page[cursor++]); }
        else { prefix(j,pending.rid,"end"); j.add(",\"op\":\"LIST\",\"returned_count\":%u,\"next_offset\":",copied); if(pending.value+copied<count) j.add("%u",pending.value+copied); else j.add("null"); active=false; }
    } else {
        if(stage==0) { prefix(j,pending.rid,"begin"); j.add(",\"op\":\"STATE\",\"consistency\":\"per_module\""); stage=1; }
        else if(stage==1) { prefix(j,pending.rid,"settings"); j.add(",\"alert_filter\":%u,\"autoquiet\":%u",filter,quiet); stage=2; }
        else if(stage==2) { prefix(j,pending.rid,"watch"); j.add(",\"persistence\":\"session_only\",\"id\":"); if(watchKind==DetectionEngine::WatchKind::NONE) j.add("null"); else { char id[32]; idFor(id,'w',watchMac,0,watchKind==DetectionEngine::WatchKind::BLE); j.text(id,sizeof id); } stage=3; }
        else if(stage==3 && cursor<ignoreN) { prefix(j,pending.rid,"ignore"); char id[32]; idFor(id,'i',ignored[cursor].mac); j.add(",\"id\":"); j.text(id,sizeof id); j.add(",\"type\":%u,\"ignore_scope\":\"mac_global_reverse_compatible\"",ignored[cursor++].type); }
        else if(stage<=4 && (stage==3 || cursor<snoozeN)) {
            if(stage==3) { stage=4; cursor=0; }
            if(cursor<snoozeN) { auto& s=snoozes[cursor++]; char h[13]; hexMac(s.mac,h); prefix(j,pending.rid,"snooze"); j.add(",\"mac_hex\":\"%s\",\"always\":%s,\"remaining_ms_at_capture\":%lu",h,s.always?"true":"false",(unsigned long)s.remaining); }
            else stage=5;
        } else stage=5;
        if(stage==5) { prefix(j,pending.rid,"end"); j.add(",\"op\":\"STATE\",\"ignore_count\":%u,\"snooze_count\":%u",ignoreN,snoozeN); active=false; }
    }
    send(j);
}
}
#endif