param([Parameter(Mandatory=$true)][string]$OutputPin)
$ErrorActionPreference='Stop'
$probeRoot=[IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $PSScriptRoot) 'data\private'))
$probeOutput=[IO.Path]::GetFullPath($OutputPin)
if(-not $probeOutput.StartsWith($probeRoot+[IO.Path]::DirectorySeparatorChar,[StringComparison]::OrdinalIgnoreCase)){throw 'Probe output must stay in data/private'}
if(Test-Path -LiteralPath $probeOutput){throw 'An existing probe record must not be overwritten'}
Add-Type -ReferencedAssemblies System.Windows.Forms,System.Drawing,System.Web.Extensions -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public class AnswerAgentProbeForm : Form {
 protected override bool ShowWithoutActivation { get { return true; } }
 protected override CreateParams CreateParams {
  get { CreateParams p=base.CreateParams; p.ExStyle|=0x08000000|0x00000080; return p; }
 }
}
public class AnswerAgentProbeCursor : AnswerAgentProbeForm {
 public AnswerAgentProbeCursor(string token) {
  Text="Answer Agent cursor "+token;
  StartPosition=FormStartPosition.Manual;Bounds=new Rectangle(3350,1330,24,32);
  FormBorderStyle=FormBorderStyle.None;ShowInTaskbar=false;TopMost=true;
  BackColor=Color.Magenta;TransparencyKey=Color.Magenta;
 }
 protected override CreateParams CreateParams {
  get { CreateParams p=base.CreateParams;p.ExStyle|=0x20;return p; }
 }
 protected override void OnPaint(PaintEventArgs e) {
  base.OnPaint(e);
  Point[] points={new Point(2,2),new Point(2,26),new Point(9,20),new Point(15,30),new Point(19,27),new Point(13,17),new Point(22,17)};
  e.Graphics.FillPolygon(Brushes.DodgerBlue,points);e.Graphics.DrawPolygon(Pens.White,points);
 }
}
public static class AnswerAgentFixedInputProbe {
 [StructLayout(LayoutKind.Sequential)] public struct Rect { public int Left,Top,Right,Bottom; }
 [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)] public struct MonitorInfo {
  public int Size; public Rect Monitor,Work; public uint Flags;
  [MarshalAs(UnmanagedType.ByValTStr,SizeConst=32)] public string Device;
 }
 public delegate bool MonitorCallback(IntPtr monitor,IntPtr dc,IntPtr rect,IntPtr data);
 [DllImport("user32.dll")] public static extern bool EnumDisplayMonitors(IntPtr dc,IntPtr clip,MonitorCallback callback,IntPtr data);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] public static extern bool GetMonitorInfo(IntPtr monitor,ref MonitorInfo info);
 [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
 public static void Run(string output) {
  IntPtr old=SetThreadDpiAwarenessContext(new IntPtr(-4));
  if(old==IntPtr.Zero)throw new Exception("PHYSICAL_COORDINATES_REQUIRED");
  try {
   bool approved=false;
   MonitorCallback monitorCallback=delegate(IntPtr monitor,IntPtr dc,IntPtr rect,IntPtr data) {
    MonitorInfo info=new MonitorInfo();info.Size=Marshal.SizeOf(typeof(MonitorInfo));
    if(GetMonitorInfo(monitor,ref info) && info.Monitor.Left==2560 && info.Monitor.Top==886 && info.Monitor.Right==5120 && info.Monitor.Bottom==2486)approved=true;
    return true;
   };
   if(!EnumDisplayMonitors(IntPtr.Zero,IntPtr.Zero,monitorCallback,IntPtr.Zero)||!approved)throw new Exception("APPROVED_DISPLAY_NOT_PRESENT");
   string token=Guid.NewGuid().ToString("N");
   Application.EnableVisualStyles();
   AnswerAgentProbeForm form=new AnswerAgentProbeForm();
   form.Text="Answer Agent input probe "+token;form.StartPosition=FormStartPosition.Manual;
   form.Bounds=new Rectangle(3200,1200,650,300);form.ShowInTaskbar=false;
   form.AutoScaleMode=AutoScaleMode.None;
   Label title=new Label();title.Text="匿名窗口输入隔离试验（不会发送微信消息）";
   title.Location=new Point(24,25);title.Size=new Size(590,32);form.Controls.Add(title);
   TextBox edit=new TextBox();edit.Name="AnonymousProbeEdit";edit.Text="probe ready";
   edit.Location=new Point(24,85);edit.Size=new Size(580,32);form.Controls.Add(edit);
   Label notice=new Label();notice.Text="蓝色箭头是虚拟光标；系统鼠标与前台应保持不变。";
   notice.Location=new Point(24,145);notice.Size=new Size(590,45);form.Controls.Add(notice);
   AnswerAgentProbeCursor cursor=new AnswerAgentProbeCursor(token);
   form.Shown+=delegate {
    cursor.Show();
    Dictionary<string,object> pin=new Dictionary<string,object>();
    pin["purpose"]="ANONYMOUS_INPUT_PROBE";pin["token"]=token;pin["pid"]=Process.GetCurrentProcess().Id;
    pin["window_handle"]=form.Handle.ToInt64();pin["edit_handle"]=edit.Handle.ToInt64();
    pin["cursor_handle"]=cursor.Handle.ToInt64();pin["display_bounds"]=new int[]{2560,886,5120,2486};
    File.WriteAllText(output,new JavaScriptSerializer().Serialize(pin),new UTF8Encoding(false));
   };
   Timer deadline=new Timer();deadline.Interval=90000;
   deadline.Tick+=delegate {form.Close();};deadline.Start();
   form.FormClosed+=delegate {deadline.Dispose();cursor.Close();};
   Application.Run(form);
  } finally {SetThreadDpiAwarenessContext(old);}
 }
}
'@
[AnswerAgentFixedInputProbe]::Run($probeOutput)
