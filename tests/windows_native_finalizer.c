/* TEST ONLY. An import-free x64 DLL, not a launcher, CRT or product sink.
 * All Win32 addresses and same-file handles are supplied once while Python is
 * alive. DllMain performs only bounded stack/static work and direct kernel API
 * calls under the loader lock; no Python callback, allocation, thread, library
 * load, console attachment or independent file destination is involved. */
typedef unsigned int U32;
typedef unsigned long long U64;
typedef unsigned char U8;
typedef void *HANDLE;
#define ABI __attribute__((ms_abi))
typedef HANDLE (ABI *GETSTD)(U32);
typedef int (ABI *WRITE)(HANDLE,const void *,U32,U32 *,void *);
typedef U32 (ABI *CONSOLE)(U32 *,U32);
typedef HANDLE (ABI *OPEN)(const unsigned short *,U32,U32,void *,U32,U32,HANDLE);
typedef int (ABI *CLOSE)(HANDLE);
typedef void (ABI *SETERROR)(U32);
typedef U32 (ABI *GETERROR)(void);
typedef U32 (ABI *GETPID)(void);
typedef int (ABI *QPC)(U64 *);
typedef void (ABI *TIME)(U64 *);
typedef int (ABI *FILEINFO)(HANDLE,int,void *,U32);
typedef int (ABI *HANDLEINFO)(HANDLE,U32 *);
struct Config {
    GETSTD getstd; WRITE write; CONSOLE console; OPEN open; CLOSE close;
    SETERROR seterror; GETERROR geterror; GETPID getpid; QPC qpc; TIME time;
    FILEINFO fileinfo; HANDLEINFO handleinfo;
    HANDLE initial_out,initial_err,retained_out,retained_err;
};
struct Record {
    U8 magic[16];
    U32 version,phase,reason,termination,pid;
    U32 console_count,console_error,conout_opened,conout_error;
    U32 write_ok_mask,stdout_written,stderr_written,stdout_error,stderr_error;
    U32 file_info_ok_mask,handle_info_ok_mask;
    U64 qpc,filetime,initial_out,initial_err,current_out,current_err,retained_out,retained_err;
    U8 ids[4][24]; U32 handle_flags[4],padding[4];
};
static struct Config cfg;
static U32 configured;
static U8 buffer[131072];
static const U8 magic[16]="U02-DLL-RECORD\0\xfe";
static const U8 prefix[]="U02-DLL-PAYLOAD:ph=0:ch=0:\0\xff\n";
static const unsigned short conout[]={67,79,78,79,85,84,36,0};

static U32 ABI emit_payload(HANDLE handle,U32 phase,U32 channel,U32 *error) {
    U32 i,offset=0,written;
    for(i=0;i<sizeof(buffer);i++) buffer[i]=(U8)(i*17+3);
    for(i=0;i<sizeof(prefix)-1;i++) buffer[i]=prefix[i];
    buffer[19]=(U8)('0'+phase); buffer[24]=(U8)('0'+channel);
    for(i=0;i<sizeof(prefix)-1;i++) buffer[sizeof(buffer)-(sizeof(prefix)-1)+i]=buffer[i];
    while(offset<sizeof(buffer)) {
        written=0;
        if(!cfg.write(handle,buffer+offset,(U32)sizeof(buffer)-offset,&written,0) || !written) {
            *error=cfg.geterror(); return offset;
        }
        offset+=written;
    }
    return offset;
}

/* Consequential native owner: execute both independent console primitives,
 * observe actual file identities, then append exact bytes on the original
 * stdout and retained stderr. The native record itself uses retained stdout. */
static void ABI witness(U32 phase,U32 reason,U32 termination) {
    struct Record r={0};
    U32 i,pids[8],written=0; HANDLE device,handles[4];
    if(!configured) return;
    for(i=0;i<sizeof(magic);i++) r.magic[i]=magic[i];
    r.version=1;r.phase=phase;r.reason=reason;r.termination=termination;r.pid=cfg.getpid();
    cfg.qpc(&r.qpc);cfg.time(&r.filetime);
    cfg.seterror(0);r.console_count=cfg.console(pids,8);r.console_error=cfg.geterror();
    cfg.seterror(0);device=cfg.open(conout,0xc0000000U,3,0,3,0,0);
    r.conout_error=cfg.geterror();r.conout_opened=device!=(HANDLE)(U64)-1;
    if(r.conout_opened) cfg.close(device);
    handles[0]=cfg.getstd((U32)-11);handles[1]=cfg.getstd((U32)-12);
    handles[2]=cfg.retained_out;handles[3]=cfg.retained_err;
    r.initial_out=(U64)cfg.initial_out;r.initial_err=(U64)cfg.initial_err;
    r.current_out=(U64)handles[0];r.current_err=(U64)handles[1];
    r.retained_out=(U64)handles[2];r.retained_err=(U64)handles[3];
    for(i=0;i<4;i++) {
        if(cfg.fileinfo(handles[i],18,r.ids[i],24)) r.file_info_ok_mask|=1U<<i;
        if(cfg.handleinfo(handles[i],&r.handle_flags[i])) r.handle_info_ok_mask|=1U<<i;
    }
    r.stdout_written=emit_payload(handles[0],phase,1,&r.stdout_error);
    r.stderr_written=emit_payload(handles[3],phase,2,&r.stderr_error);
    if(r.stdout_written==sizeof(buffer)) r.write_ok_mask|=1;
    if(r.stderr_written==sizeof(buffer)) r.write_ok_mask|=2;
    cfg.write(cfg.retained_out,&r,(U32)sizeof(r),&written,0);
}

void ABI Configure(const struct Config *input) {
    U32 i;U8 *out=(U8 *)&cfg;const U8 *in=(const U8 *)input;
    for(i=0;i<sizeof(cfg);i++) out[i]=in[i];
    configured=1;
}
void ABI Execute(U32 phase) {witness(phase,0xffffffffU,0);}
int ABI DllMain(HANDLE module,U32 reason,void *reserved) {
    (void)module;
    if(reason==0) witness(reserved?3:4,reason,reserved!=0);
    return 1;
}
