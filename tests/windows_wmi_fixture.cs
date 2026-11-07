// TEST ONLY. The real local WMI provider creates a suspended, no-window cmd.
// InitialDesktop preserves command/environment/standard handles and changes
// only initial desktop semantics before the first instruction. Actual wrapper
// placement is required; no running/USER-connected process is relocated and
// no product launch owner, account, service, task or setting is changed.
namespace NexusFixtureWmiSupport {
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using Microsoft.Win32.SafeHandles;

public static class Owner {
    [DllImport("advapi32.dll",SetLastError=true)]
    static extern bool GetTokenInformation(IntPtr token,int kind,IntPtr data,int length,out int needed);
    [DllImport("advapi32.dll",SetLastError=true)]
    static extern bool OpenProcessToken(IntPtr process,uint access,out SafeAccessTokenHandle token);
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr reserved,uint flags);
    [DllImport("ole32.dll")] static extern void CoUninitialize();
    [DllImport("ole32.dll")] static extern int CoCreateInstance(ref Guid cls,IntPtr outer,uint context,ref Guid iid,out IntPtr instance);
    [DllImport("ole32.dll")] static extern int CoSetProxyBlanket(IntPtr proxy,uint authn,uint authz,IntPtr principal,uint level,uint impersonation,IntPtr auth,uint capabilities);
    [DllImport("oleaut32.dll")] static extern int VariantClear(IntPtr variant);

    // TOKEN_STATISTICS.AuthenticationId is a LUID at byte 8. No token mutation.
    static string AuthenticationId(IntPtr token) {
        IntPtr data=Marshal.AllocHGlobal(64);
        try {
            int needed;
            if(!GetTokenInformation(token,10,data,64,out needed)) throw new Win32Exception(Marshal.GetLastWin32Error());
            return "0x"+unchecked((uint)Marshal.ReadInt32(data,12)).ToString("x")+"-"+
                unchecked((uint)Marshal.ReadInt32(data,8)).ToString("x");
        } finally {Marshal.FreeHGlobal(data);}
    }
    public static string ProcessAuthenticationId(IntPtr process) {
        SafeAccessTokenHandle token;
        if(!OpenProcessToken(process,8,out token)) throw new Win32Exception(Marshal.GetLastWin32Error());
        using(token) return AuthenticationId(token.DangerousGetHandle());
    }
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int Connect(IntPtr self,[MarshalAs(UnmanagedType.BStr)]string path,[MarshalAs(UnmanagedType.BStr)]string user,
        [MarshalAs(UnmanagedType.BStr)]string password,[MarshalAs(UnmanagedType.BStr)]string locale,int flags,
        [MarshalAs(UnmanagedType.BStr)]string authority,IntPtr context,out IntPtr service);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int GetObject(IntPtr self,[MarshalAs(UnmanagedType.BStr)]string path,int flags,IntPtr context,out IntPtr value,IntPtr result);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int Spawn(IntPtr self,int flags,out IntPtr value);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int GetMethod(IntPtr self,[MarshalAs(UnmanagedType.LPWStr)]string name,int flags,out IntPtr input,out IntPtr output);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int Put(IntPtr self,[MarshalAs(UnmanagedType.LPWStr)]string name,int flags,IntPtr value,int type);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int Get(IntPtr self,[MarshalAs(UnmanagedType.LPWStr)]string name,int flags,[MarshalAs(UnmanagedType.Struct)]out object value,IntPtr type,IntPtr flavor);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int ExecMethod(IntPtr self,[MarshalAs(UnmanagedType.BStr)]string path,[MarshalAs(UnmanagedType.BStr)]string method,
        int flags,IntPtr context,IntPtr input,out IntPtr output,IntPtr result);
    static T Method<T>(IntPtr self,int slot) where T:Delegate {
        return Marshal.GetDelegateForFunctionPointer<T>(Marshal.ReadIntPtr(Marshal.ReadIntPtr(self),slot*IntPtr.Size));
    }
    static void Value(IntPtr self,string name,object value,IntPtr unknown) {
        IntPtr variant=Marshal.AllocHGlobal(24);
        try {
            for(int i=0;i<24;i++) Marshal.WriteByte(variant,i,0);
            if(unknown!=IntPtr.Zero) {
                Guid iid=new Guid("00000000-0000-0000-C000-000000000046");IntPtr owned;
                Marshal.ThrowExceptionForHR(Marshal.QueryInterface(unknown,in iid,out owned));
                Marshal.WriteInt16(variant,13);Marshal.WriteIntPtr(variant,8,owned);
            }
            else Marshal.GetNativeVariantForObject(value,variant);
            Marshal.ThrowExceptionForHR(Method<Put>(self,5)(self,name,0,variant,0));
        } finally {
            // Put copies the embedded object. Clear our BSTR / queried-IUnknown
            // reference in both cases, as required by IWbemClassObject::Put.
            VariantClear(variant);
            Marshal.FreeHGlobal(variant);
        }
    }
    public static object Create(SafeAccessTokenHandle token,string command,string cwd,uint flags,string evidence) {
        return WindowsIdentity.RunImpersonated(token,()=>{
            IntPtr locator=IntPtr.Zero,service=IntPtr.Zero,startupClass=IntPtr.Zero,startup=IntPtr.Zero,
                processClass=IntPtr.Zero,inputDef=IntPtr.Zero,outputDef=IntPtr.Zero,input=IntPtr.Zero,output=IntPtr.Zero;
            int initialized=CoInitializeEx(IntPtr.Zero,0);
            if(initialized<0 && initialized!=unchecked((int)0x80010106)) Marshal.ThrowExceptionForHR(initialized);
            string stage="ConnectServer";
            try {
                File.AppendAllText(evidence,"local LRPC; explicit caller token auth = "+AuthenticationId(token.DangerousGetHandle())+"; EOAC_DYNAMIC_CLOAKING = 64; RPC_C_IMP_LEVEL_IMPERSONATE = 3\n");
                Guid cls=new Guid("4590f811-1d3a-11d0-891f-00aa004b2e24"),iid=new Guid("dc12a687-737f-11cf-884d-00aa004b2e24");
                Marshal.ThrowExceptionForHR(CoCreateInstance(ref cls,IntPtr.Zero,1,ref iid,out locator));
                Marshal.ThrowExceptionForHR(Method<Connect>(locator,3)(locator,@"ROOT\CIMV2",null,null,null,0,null,IntPtr.Zero,out service));
                Marshal.ThrowExceptionForHR(CoSetProxyBlanket(service,10,0,IntPtr.Zero,6,3,IntPtr.Zero,64));
                stage="GetObject/SpawnInstance Win32_ProcessStartup";
                Marshal.ThrowExceptionForHR(Method<GetObject>(service,6)(service,"Win32_ProcessStartup",0,IntPtr.Zero,out startupClass,IntPtr.Zero));
                Marshal.ThrowExceptionForHR(Method<Spawn>(startupClass,15)(startupClass,0,out startup));
                // WMI's uint16/uint32 scalar representation is VT_I4, not the
                // CLR unsigned VARIANT forms (IWbemClassObject::Put contract).
                stage="Put ShowWindow VT_I4";Value(startup,"ShowWindow",0,IntPtr.Zero);
                stage="Put CreateFlags VT_I4";Value(startup,"CreateFlags",unchecked((int)flags),IntPtr.Zero);
                stage="GetObject/GetMethod/SpawnInstance Win32_Process.Create";
                Marshal.ThrowExceptionForHR(Method<GetObject>(service,6)(service,"Win32_Process",0,IntPtr.Zero,out processClass,IntPtr.Zero));
                Marshal.ThrowExceptionForHR(Method<GetMethod>(processClass,19)(processClass,"Create",0,out inputDef,out outputDef));
                Marshal.ThrowExceptionForHR(Method<Spawn>(inputDef,15)(inputDef,0,out input));
                stage="Put CommandLine";Value(input,"CommandLine",command,IntPtr.Zero);
                stage="Put CurrentDirectory";Value(input,"CurrentDirectory",cwd,IntPtr.Zero);
                stage="Put ProcessStartupInformation VT_UNKNOWN";Value(input,"ProcessStartupInformation",null,startup);
                stage="real Win32_Process.Create ExecMethod";
                Marshal.ThrowExceptionForHR(Method<ExecMethod>(service,24)(service,"Win32_Process","Create",0,IntPtr.Zero,input,out output,IntPtr.Zero));
                object pid,code;
                Marshal.ThrowExceptionForHR(Method<Get>(output,4)(output,"ProcessId",0,out pid,IntPtr.Zero,IntPtr.Zero));
                Marshal.ThrowExceptionForHR(Method<Get>(output,4)(output,"ReturnValue",0,out code,IntPtr.Zero,IntPtr.Zero));
                File.AppendAllText(evidence,"real Win32_Process.Create returned "+Convert.ToUInt32(code)+"; pid = "+Convert.ToUInt32(pid)+"\n");
                return new {ProcessId=Convert.ToUInt32(pid),ReturnValue=Convert.ToUInt32(code)};
            } catch(Exception error) {
                File.AppendAllText(evidence,"failure stage = "+stage+"; "+error.GetType().FullName+"; hr = "+error.HResult+"; "+error.Message+"\n");throw;
            } finally {
                foreach(var value in new[]{output,input,outputDef,inputDef,processClass,startup,startupClass,service,locator})
                    if(value!=IntPtr.Zero) Marshal.Release(value);
                if(initialized>=0) CoUninitialize();
            }
        });
    }
    public static object CreateInCallerContext(string command,string cwd,uint flags,string evidence) {
        using(var identity=WindowsIdentity.GetCurrent())
            return Create(identity.AccessToken,command,cwd,flags,evidence);
    }
}

// Test-only initial parameters, not the product's launch contract. Keep the
// desktop string INSIDE a complete normalized parameter block: the earlier
// out-of-block descriptor read back correctly but cmd failed DLL initialization.
// Copy existing strings/numeric fields with exact pointer relocation, leave the
// original environment/standard handles untouched, then publish the initial
// parameter pointer while cmd is still unexecuted. No running target is moved.
public static class InitialDesktop {
    [DllImport("ntdll.dll")] static extern int NtQueryInformationProcess(IntPtr process,int kind,IntPtr data,int length,out int needed);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool IsWow64Process2(IntPtr process,out ushort machine,out ushort native);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool ReadProcessMemory(IntPtr process,IntPtr address,byte[] data,UIntPtr size,out UIntPtr read);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool WriteProcessMemory(IntPtr process,IntPtr address,byte[] data,UIntPtr size,out UIntPtr written);
    [DllImport("kernel32.dll",SetLastError=true)] static extern IntPtr VirtualAllocEx(IntPtr process,IntPtr address,UIntPtr size,uint allocation,uint protection);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool VirtualFreeEx(IntPtr process,IntPtr address,UIntPtr size,uint free);
    static byte[] Read(IntPtr process,IntPtr address,int count) {
        byte[] data=new byte[count];UIntPtr read;
        if(!ReadProcessMemory(process,address,data,new UIntPtr((uint)count),out read) || read.ToUInt64()!=(ulong)count)
            throw new Win32Exception(Marshal.GetLastWin32Error(),"exact owned initial-parameter read failed");
        return data;
    }
    static void Write(IntPtr process,IntPtr address,byte[] data) {
        UIntPtr written;
        if(!WriteProcessMemory(process,address,data,new UIntPtr((uint)data.Length),out written) || written.ToUInt64()!=(ulong)data.Length)
            throw new Win32Exception(Marshal.GetLastWin32Error(),"exact owned initial-descriptor write failed");
    }
    static string Unicode(IntPtr process,byte[] parameters,int offset) {
        int length=BitConverter.ToUInt16(parameters,offset),maximum=BitConverter.ToUInt16(parameters,offset+2);
        IntPtr address=new IntPtr(BitConverter.ToInt64(parameters,offset+8));
        if((length&1)!=0 || length>maximum || (length!=0 && address==IntPtr.Zero)) throw new Exception("invalid initial UNICODE_STRING geometry");
        return length==0?"":System.Text.Encoding.Unicode.GetString(Read(process,address,length));
    }
    public static object Install(IntPtr process,int tid,string command,string qualified,string evidence) {
        ushort machine,native;
        if(IntPtr.Size!=8 || !IsWow64Process2(process,out machine,out native) || machine!=0 || native!=0x8664)
            throw new Exception("test-only initial-desktop layout requires the observed native AMD64 process");
        IntPtr actual=NexusFixtureNative.GetThreadDesktop((uint)tid);
        if(actual!=IntPtr.Zero || Marshal.GetLastWin32Error()!=0) throw new Exception("initial desktop candidate will not relocate a USER-connected target");
        IntPtr info=Marshal.AllocHGlobal(48);IntPtr peb;
        try {
            int needed;int status=NtQueryInformationProcess(process,0,info,48,out needed);
            if(status<0 || needed!=48) throw new Exception("owned ProcessBasicInformation unavailable: "+status);
            peb=Marshal.ReadIntPtr(info,8);
        } finally {Marshal.FreeHGlobal(info);}
        // Native AMD64 PEB.ProcessParameters at 0x20. The RTL prefix through
        // DesktopInfo is pinned to phnt 232b706f; independent string/length
        // checks and full-prefix parity must hold before any fixture resume.
        IntPtr parameters=new IntPtr(BitConverter.ToInt64(Read(process,IntPtr.Add(peb,0x20),8),0));
        byte[] prefix=Read(process,parameters,0xd0);
        int originalLength=checked((int)BitConverter.ToUInt32(prefix,0));
        if(BitConverter.ToUInt32(prefix,4)!=(uint)originalLength || originalLength<0x448 || (BitConverter.ToUInt32(prefix,8)&1)==0 || Unicode(process,prefix,0x70)!=command)
            throw new Exception("initial normalized process parameters do not match exact WMI command");
        byte[] before=Read(process,parameters,originalLength);
        string oldDesktop=Unicode(process,before,0xc0),image=Unicode(process,before,0x60);
        File.AppendAllText(evidence,"before first execution; original desktop = "+oldDesktop+"; image = "+image+"; original parameter bytes = "+originalLength+"\n");
        byte[] text=System.Text.Encoding.Unicode.GetBytes(qualified+"\0");
        if(text.Length>ushort.MaxValue) throw new Exception("owned test desktop descriptor cannot be represented");
        int desktopOffset=checked((originalLength+7)&~7),newLength=checked(desktopOffset+text.Length);
        IntPtr allocation=VirtualAllocEx(process,IntPtr.Zero,new UIntPtr((uint)newLength),0x3000,4);
        if(allocation==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        bool published=false;
        try {
            byte[] expected=new byte[newLength];Array.Copy(before,expected,before.Length);Array.Copy(text,0,expected,desktopOffset,text.Length);
            var offsets=new System.Collections.Generic.List<int>{0x38,0x50,0x60,0x70,0xb0,0xc0,0xd0,0xe0,0x410,0x420};
            for(int i=0;i<32;i++) offsets.Add(0xf8+24*i);
            var relocated=new System.Collections.Generic.List<object>();
            foreach(int offset in offsets) {
                int length=BitConverter.ToUInt16(before,offset),maximum=BitConverter.ToUInt16(before,offset+2);
                long pointer=BitConverter.ToInt64(before,offset+8),relative=pointer-parameters.ToInt64();
                // Drive-directory records use counted ANSI STRING, not Unicode.
                if(length>maximum) throw new Exception("invalid initial string layout at "+offset);
                if(pointer==0) {if(length!=0) throw new Exception("null nonempty initial string");continue;}
                if(relative<0 || relative+maximum>originalLength) throw new Exception("initial string outside its counted parameter block at "+offset);
                Array.Copy(BitConverter.GetBytes(allocation.ToInt64()+relative),0,expected,offset+8,8);
                relocated.Add(new {descriptor_offset=offset,string_offset=relative,length=length,maximum=maximum});
            }
            Array.Copy(BitConverter.GetBytes((uint)newLength),0,expected,0,4);
            Array.Copy(BitConverter.GetBytes((uint)newLength),0,expected,4,4);
            Array.Clear(expected,0xc0,16);
            Array.Copy(BitConverter.GetBytes((ushort)(text.Length-2)),0,expected,0xc0,2);
            Array.Copy(BitConverter.GetBytes((ushort)text.Length),0,expected,0xc2,2);
            Array.Copy(BitConverter.GetBytes(allocation.ToInt64()+desktopOffset),0,expected,0xc8,8);
            // The complete source copy differs only in lengths, known counted
            // string pointers and DesktopInfo. Environment is an external
            // pointer at 0x80, and standard handles are at 0x20/0x28/0x30.
            Write(process,allocation,expected);
            byte[] after=Read(process,allocation,newLength);
            for(int i=0;i<expected.Length;i++) if(after[i]!=expected[i]) throw new Exception("complete initial-parameter copy readback mismatch at "+i);
            if(Unicode(process,after,0xc0)!=qualified) throw new Exception("initial owned desktop readback mismatch");
            if(Unicode(process,after,0x70)!=command || Unicode(process,after,0x60)!=image) throw new Exception("initial command/image changed during copy");
            for(int i=0x20;i<0x38;i++) if(before[i]!=after[i]) throw new Exception("initial standard handle changed");
            for(int i=0x80;i<0x88;i++) if(before[i]!=after[i]) throw new Exception("initial environment pointer changed");
            Write(process,IntPtr.Add(peb,0x20),BitConverter.GetBytes(allocation.ToInt64()));published=true;
            if(BitConverter.ToInt64(Read(process,IntPtr.Add(peb,0x20),8),0)!=allocation.ToInt64()) throw new Exception("initial parameter pointer publication mismatch");
            File.AppendAllText(evidence,"owned desktop readback = "+qualified+"; complete normalized copy and initial pointer published; command/environment/standard handles unchanged; still before first resume\n");
            return new {original_desktop=oldDesktop,desktop_readback=qualified,image=image,
                descriptor_offset=192,descriptor_size=16,original_parameter_bytes=originalLength,new_parameter_bytes=newLength,
                original_parameter_address=parameters.ToInt64(),initial_parameter_address=allocation.ToInt64(),relocated_strings=relocated.ToArray(),
                before_parameters_hex=Convert.ToHexString(before),after_parameters_hex=Convert.ToHexString(after),
                command_and_standard_handles_unchanged=true,initial_descriptor_before_execution=true,
                actual_placement_proved=false,target_not_relocated=true,requires_actual_first_wrapper_witness=true};
        } finally {
            // A published initial block lives until this exact process exits.
            // Failed post-publication checks get owned suspended cleanup.
            if(!published && !VirtualFreeEx(process,allocation,UIntPtr.Zero,0x8000))
                throw new Win32Exception(Marshal.GetLastWin32Error(),"owned test descriptor allocation cleanup failed");
        }
    }
}

}
