// TEST ONLY: a private requested GUI, never an installed editor or launcher.
using System;
using System.IO;
using System.Text;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public static class NexusRequestedGui {
    [DllImport("kernel32.dll", SetLastError=true)] static extern uint GetConsoleProcessList(uint[] values, uint length);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern IntPtr CreateFile(string name, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll")] static extern uint GetFileType(IntPtr handle);
    [DllImport("user32.dll")] static extern IntPtr GetProcessWindowStation();
    [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool GetUserObjectInformation(IntPtr handle, int index, IntPtr value, uint length, out uint needed);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetFileInformationByHandleEx(IntPtr handle, int kind, byte[] data, uint length);
    [DllImport("ntdll.dll")] static extern int NtQueryInformationProcess(IntPtr process, int kind, IntPtr data, uint length, out uint needed);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);

    static string Name(IntPtr handle) {
        IntPtr data=Marshal.AllocHGlobal(65536); uint needed;
        try {if(!GetUserObjectInformation(handle,2,data,65536,out needed)) throw new Exception("owned USER name unavailable");return Marshal.PtrToStringUni(data);}
        finally {Marshal.FreeHGlobal(data);}
    }
    static uint Flags(IntPtr handle) {
        IntPtr data=Marshal.AllocHGlobal(12);uint needed;
        try {if(!GetUserObjectInformation(handle,1,data,12,out needed)) throw new Exception("owned station flags unavailable");return (uint)Marshal.ReadInt32(data,8);}
        finally {Marshal.FreeHGlobal(data);}
    }
    static List<object> Handles(IntPtr process) {
        uint size=65536,needed;
        while(true) {
            IntPtr data=Marshal.AllocHGlobal((int)size);
            try {
                int status=NtQueryInformationProcess(process,51,data,size,out needed);
                if(status<0) {if(status!=unchecked((int)0xc0000004) && status!=unchecked((int)0x80000005)) throw new Exception("native handle query failed "+status);size=Math.Max(size*2,needed);continue;}
                long count=Marshal.ReadInt64(data);if(16+40*count>size) throw new Exception("incomplete native handle table");
                List<object> rows=new List<object>();
                for(int i=0;i<count;i++) {
                    IntPtr at=IntPtr.Add(data,16+40*i);long handle=Marshal.ReadInt64(at);
                    byte[] id=new byte[24];bool ok=GetFileInformationByHandleEx(new IntPtr(handle),18,id,24);
                    int error=ok?0:Marshal.GetLastWin32Error();
                    rows.Add(new {handle=handle,access=(uint)Marshal.ReadInt32(at,24),type=(uint)Marshal.ReadInt32(at,28),file_type=GetFileType(new IntPtr(handle)),file_id=ok?BitConverter.ToString(id).Replace("-","").ToLowerInvariant():null,error=error});
                }
                return rows;
            } finally {Marshal.FreeHGlobal(data);}
        }
    }
    static void Save(string path,object value) {
        string temp=path+".tmp";File.WriteAllText(temp,new JavaScriptSerializer().Serialize(value));File.Move(temp,path);
    }
    [STAThread] public static int Main(string[] args) {
        string root=Environment.GetEnvironmentVariable("D2_EXIT_CASE_ROOT");
        string label=Environment.GetEnvironmentVariable("D2_GUI_LABEL");
        Process process=Process.GetCurrentProcess();
        IntPtr station=GetProcessWindowStation(), desktop=GetThreadDesktop(GetCurrentThreadId());
        uint flags=Flags(station);if((flags&1)!=0) throw new Exception("fixture station is visible");
        var record=new {pid=process.Id,creation_filetime=process.StartTime.ToUniversalTime().ToFileTimeUtc(),executable=process.MainModule.FileName,
            phase="requested-GUI-stub",spawn_kind="private-GUI-subsystem-stub",job_name=Environment.GetEnvironmentVariable("NEXUS_FIXTURE_JOB_NAME"),
            source_root=Environment.GetEnvironmentVariable("NEXUS_RESTART_SOURCE_ROOT"),station=Name(station),desktop=Name(desktop),uoi_flags=flags,console_visible=false};
        Save(Path.Combine(root,"process-records",process.Id+"-"+record.creation_filetime+".json"),record);
        uint[] consolePids=new uint[64];uint count=GetConsoleProcessList(consolePids,64);int listError=Marshal.GetLastWin32Error();
        IntPtr fresh=CreateFile("CONOUT$",0x40000000,3,IntPtr.Zero,3,0,IntPtr.Zero);int freshError=Marshal.GetLastWin32Error();bool opened=fresh!=new IntPtr(-1);
        if(opened) CloseHandle(fresh);
        List<object> handles=Handles(process.Handle);
        using(Form form=new Form()) {
            form.Text="Private requested GUI stub";form.Show();Application.DoEvents();uint owner;GetWindowThreadProcessId(form.Handle,out owner);
            Save(Path.Combine(root,"gui-"+label+".json"),new {identity=record,args=args,command=Environment.CommandLine,handles=handles,
                get_console_process_list_count=count,get_console_process_list_error=listError,fresh_conout_opened=opened,fresh_conout_error=freshError,
                window=form.Handle.ToInt64(),window_owner=owner,window_visible=IsWindowVisible(form.Handle),requested_gui=true});
            while(!File.Exists(Path.Combine(root,"gui-release-"+label))) {Application.DoEvents();Thread.Sleep(20);}
            form.Close();
        }
        return 0;
    }
}
