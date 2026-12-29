#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdio.h>
#include <stdarg.h>
#include "state.h"
namespace Sqm {
// No allocation, no prefix execution after overflow, no embedded CR/NUL.
class Frame {
    unsigned n=0; bool bad=false, cr=false, done=false, good=false;
public:
    char line[128]={0};
    bool feed(unsigned char c) {
        if(done) { n=0; bad=false; cr=false; done=false; good=false; }
        if(c=='\n') { line[n]=0; good=!bad; done=true; return true; }
        if(c=='\r' && !cr) { cr=true; return false; }
        if(cr || c<32 || c>126) bad=true;
        if(n<127) line[n++]=(char)c; else bad=true;
        return false;
    }
    bool valid() const { return done && good; }
};
inline bool number(const char* s,unsigned& v) {
    v=0; if(!s || !*s || (s[0]=='0' && s[1])) return false;
    for(;*s;++s) { if(*s<'0'||*s>'9') return false; unsigned d=*s-'0'; if(v>(UINT32_MAX-d)/10) return false; v=v*10+d; } return true;
}
inline int hex(char c) { return c>='0'&&c<='9'?c-'0':c>='A'&&c<='F'?c-'A'+10:-1; }
struct Identity { char kind=0; unsigned type=0; bool ble=false; uint8_t mac[6]={0}; };
inline bool identity(const char* s,Identity& i) {
    i=Identity{}; if(!s) return false; const char* h=nullptr;
    if(!strncmp(s,"d:",2)) { const char* p=strchr(s+2,':'); if(!p || p-s>4) return false; char t[3]={0}; memcpy(t,s+2,p-s-2); if(!number(t,i.type)||i.type>=(unsigned)DetectionType::COUNT) return false; i.kind='d'; h=p+1; }
    else if(!strncmp(s,"i:",2)) { i.kind='i'; h=s+2; }
    else if(!strncmp(s,"w:ble:",6)) { i.kind='w'; i.ble=true; h=s+6; }
    else if(!strncmp(s,"w:wifi:",7)) { i.kind='w'; h=s+7; }
    else return false;
    if(strlen(h)!=12) return false;
    for(unsigned b=0;b<6;++b) { int a=hex(h[2*b]),c=hex(h[2*b+1]); if(a<0||c<0) return false; i.mac[b]=(a<<4)|c; } return true;
}
struct Request { uint32_t rid=0; char boot[17]={0}; char op[16]={0}; char id[32]={0}; unsigned value=0; };
inline bool parse(const char* line,Request& r) {
    r=Request{}; size_t len=strlen(line); if(!len||len>127) return false;
    for(size_t k=0;k<len;++k) if((unsigned char)line[k]<32 || (unsigned char)line[k]>126) return false;
    char buf[128]; memcpy(buf,line,len+1); char* tok[7]; unsigned n=0; char* p=buf;
    for(;;) { if(n==7 || !*p) return false; tok[n++]=p; char* q=strchr(p,' '); if(!q) break; *q=0; if(!*p) return false; p=q+1; }
    unsigned rid; if(n<3 || strcmp(tok[0],"SQM1") || !number(tok[1],rid)||!rid) return false; r.rid=rid;
    if(n==3 && !strcmp(tok[2],"CAPS")) { strcpy(r.op,"CAPS"); return true; }
    if(n<4||strlen(tok[2])!=16) return false; for(char* h=tok[2];*h;++h) if(hex(*h)<0) return false;
    strcpy(r.boot,tok[2]); if(strlen(tok[3])>=sizeof r.op) return false; strcpy(r.op,tok[3]);
    if(!strcmp(r.op,"STATE")) return n==4;
    if(!strcmp(r.op,"LIST")) return n==5 && number(tok[4],r.value) && r.value<64;
    if(!strcmp(r.op,"ALERT_FILTER")||!strcmp(r.op,"AUTOQUIET")) return n==5 && number(tok[4],r.value) && (!strcmp(r.op,"ALERT_FILTER")?r.value<3:r.value==0||r.value==5||r.value==10);
    Identity id;
    if(!strcmp(r.op,"GET")||!strcmp(r.op,"IGNORE")||!strcmp(r.op,"WATCH")) {
        bool get=!strcmp(r.op,"GET"); if(n!=(get?5u:6u)||!identity(tok[4],id)) return false;
        strcpy(r.id,tok[4]); return get || (number(tok[5],r.value)&&r.value<=1);
    }
    return false;
}
// A complete bounded line is assembled before sending any bytes.
class Json {
    size_t n=0; bool ok_=true;
public:
    char data[1024]={0};
    void add(const char* fmt,...) { if(!ok_) return; va_list a; va_start(a,fmt); int k=vsnprintf(data+n,sizeof(data)-n,fmt,a); va_end(a); if(k<0||(size_t)k>=sizeof(data)-n) { ok_=false; return; } n+=(size_t)k; }
    void text(const char* s,size_t cap) { add("\""); for(size_t i=0;i<cap && s[i];++i) { unsigned char c=s[i]; if(c=='"'||c=='\\') add("\\%c",c); else if(c<32||c>126) add("\\u%04X",c); else add("%c",c); } add("\""); }
    bool ok() const { return ok_ && n+1<sizeof(data); }
    size_t size() const { return n; }
};
}
