// TEST ONLY: create the packaged PowerShell caller from its existing controller.
// Product Start and its native daemon binding are not changed or called here.
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class NexusGraphCaller {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct Startup {
        public int cb; public string reserved,desktop,title;
        public int x,y,xSize,ySize,xChars,yChars,fill,flags;
        public short show,reservedSize; public IntPtr reservedBytes,input,output,error;
    }
    [StructLayout(LayoutKind.Sequential)] public struct StartupEx {public Startup basic;public IntPtr attributes;}
    [StructLayout(LayoutKind.Sequential)] public struct Info {public IntPtr process,thread;public int pid,tid;}
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool DuplicateHandle(IntPtr source, IntPtr value, IntPtr target, out IntPtr duplicate, uint access, bool inherit, uint options);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool UpdateProcThreadAttribute(IntPtr list, uint flags, IntPtr key, IntPtr value, IntPtr size, IntPtr previous, IntPtr returned);
    [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool CreateProcess(string app, StringBuilder line, IntPtr pa, IntPtr ta, bool inherit, uint flags, IntPtr env, string cwd, ref StartupEx startup, out Info info);
    public static Info Create(IntPtr owner, long[] originals, string app, string command, string environment, string cwd, string desktop, out long[] copied) {
        IntPtr size=IntPtr.Zero, list=IntPtr.Zero, values=IntPtr.Zero, block=IntPtr.Zero;
        var handles=new IntPtr[originals.Length]; copied=new long[originals.Length];
        try {
            for(int i=0;i<handles.Length;i++) {
                if(!DuplicateHandle(owner,new IntPtr(originals[i]),GetCurrentProcess(),out handles[i],0,true,2)) throw new Win32Exception();
                copied[i]=handles[i].ToInt64();
            }
            InitializeProcThreadAttributeList(IntPtr.Zero,1,0,ref size);
            list=Marshal.AllocHGlobal(size);
            if(!InitializeProcThreadAttributeList(list,1,0,ref size)) throw new Win32Exception();
            values=Marshal.AllocHGlobal(handles.Length*IntPtr.Size);
            for(int i=0;i<handles.Length;i++) Marshal.WriteIntPtr(values,i*IntPtr.Size,handles[i]);
            if(!UpdateProcThreadAttribute(list,0,new IntPtr(0x20002),values,new IntPtr(handles.Length*IntPtr.Size),IntPtr.Zero,IntPtr.Zero)) throw new Win32Exception();
            var startup=new StartupEx();
            startup.basic.cb=Marshal.SizeOf<StartupEx>();
            startup.basic.desktop=desktop; startup.basic.flags=0x100;
            startup.basic.input=handles[0]; startup.basic.output=handles[1]; startup.basic.error=handles[2]; startup.attributes=list;
            block=Marshal.StringToHGlobalUni(environment);
            Info info;
            if(!CreateProcess(app,new StringBuilder(command),IntPtr.Zero,IntPtr.Zero,true,0x08080604,block,cwd,ref startup,out info)) throw new Win32Exception();
            return info;
        } finally {
            foreach(var handle in handles) if(handle!=IntPtr.Zero) CloseHandle(handle);
            if(list!=IntPtr.Zero) {DeleteProcThreadAttributeList(list);Marshal.FreeHGlobal(list);}
            if(values!=IntPtr.Zero) Marshal.FreeHGlobal(values);
            if(block!=IntPtr.Zero) Marshal.FreeHGlobal(block);
        }
    }
}
