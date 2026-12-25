// StatusPanelHost.cs - native Windows 11 window that hosts the Status Panel in Edge WebView2.
// A real Win32 top-level window with the standard caption, so Windows 11 DWM paints the title bar
// (DWMWA_CAPTION_COLOR / TEXT_COLOR / BORDER_COLOR / immersive dark mode / rounded corners).
// Chrome --app= draws its own grey #202124 frame instead; this host has no Chromium frame at all.
//
// Build (Windows, .NET Framework 4.x csc.exe, no SDK needed):  see build-host.ps1
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: AssemblyTitle("Status Panel Host")]
[assembly: AssemblyProduct("Status Panel Host")]
[assembly: AssemblyVersion("1.0.0.0")]

namespace StatusPanelHost
{
    internal static class Native
    {
        [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
        [StructLayout(LayoutKind.Sequential)] public struct MONITORINFO { public int cbSize; public RECT rcMonitor; public RECT rcWork; public uint dwFlags; }

        [DllImport("dwmapi.dll")] public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
        [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int X, int Y, int cx, int cy, uint flags);
        [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
        [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint flags);
        [DllImport("user32.dll")] public static extern IntPtr MonitorFromRect(ref RECT lprc, uint flags);
        [DllImport("user32.dll")] public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO mi);
        [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int cmd);
        [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);

        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWA_CAPTION_COLOR = 35;
        public const int DWMWA_TEXT_COLOR = 36;
        public const int DWMWCP_ROUND = 2;
        public const uint SWP_NOSIZE = 0x0001, SWP_NOMOVE = 0x0002, SWP_NOZORDER = 0x0004, SWP_NOACTIVATE = 0x0010, SWP_FRAMECHANGED = 0x0020, SWP_SHOWWINDOW = 0x0040;
        public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
    }

    internal sealed class Options
    {
        public int Port = 8765;
        public int X = 2560, Y = -427;
        public bool Topmost = true;
        public string DataDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "StatusPanelHost");

        public static Options Parse(string[] args)
        {
            Options o = new Options();
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                string next = i + 1 < args.Length ? args[i + 1] : null;
                int v;
                if (a == "--port" && next != null && int.TryParse(next, out v) && v >= 1 && v <= 65535) { o.Port = v; i++; }
                else if (a == "--x" && next != null && int.TryParse(next, out v)) { o.X = v; i++; }
                else if (a == "--y" && next != null && int.TryParse(next, out v)) { o.Y = v; i++; }
                else if (a == "--no-topmost") { o.Topmost = false; }
                else if (a == "--data-dir" && next != null) { o.DataDir = next; i++; }
            }
            return o;
        }
    }

    internal sealed class HostForm : Form
    {
        readonly Options opt;
        readonly WebView2 web = new WebView2();
        readonly string logPath, statePath;
        RectI? savedFolded;
        string theme = "dark";
        bool placed;

        public HostForm(Options o)
        {
            opt = o;
            logPath = Path.Combine(opt.DataDir, "host.log");
            statePath = Path.Combine(opt.DataDir, "folded-rect.txt");
            Text = Protocol.PanelTitle;
            FormBorderStyle = FormBorderStyle.Sizable;   // standard native caption: drag, snap, — □ ×
            MaximizeBox = true; MinimizeBox = true;
            StartPosition = FormStartPosition.Manual;
            ShowInTaskbar = true;
            TopMost = opt.Topmost;
            AutoScaleMode = AutoScaleMode.None;
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            web.Dock = DockStyle.Fill;
            Controls.Add(web);
            ApplyThemeColors("dark");
            LoadSaved();
        }

        void Log(string m)
        {
            try { File.AppendAllText(logPath, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + m + Environment.NewLine); } catch { }
        }

        void LoadSaved()
        {
            try
            {
                if (!File.Exists(statePath)) return;
                string[] p = File.ReadAllText(statePath).Trim().Split(',');
                int l, t, w, h;
                if (p.Length == 4 && int.TryParse(p[0], out l) && int.TryParse(p[1], out t) && int.TryParse(p[2], out w) && int.TryParse(p[3], out h) && w > 0 && h > 0)
                    savedFolded = new RectI(l, t, w, h);
            }
            catch { }
        }

        void SaveFolded(RectI r)
        {
            savedFolded = r;
            try
            {
                string tmp = statePath + ".tmp";
                File.WriteAllText(tmp, r.Left + "," + r.Top + "," + r.Width + "," + r.Height);
                if (File.Exists(statePath)) File.Delete(statePath);
                File.Move(tmp, statePath);
            }
            catch { }
        }

        RectI CurrentRect()
        {
            Native.RECT r;
            Native.GetWindowRect(Handle, out r);
            return new RectI(r.Left, r.Top, r.Right - r.Left, r.Bottom - r.Top);
        }

        WorkArea Work()
        {
            IntPtr mon = Native.MonitorFromWindow(Handle, 2);
            Native.MONITORINFO mi = new Native.MONITORINFO();
            mi.cbSize = Marshal.SizeOf(typeof(Native.MONITORINFO));
            Native.GetMonitorInfo(mon, ref mi);
            return new WorkArea(mi.rcWork.Left, mi.rcWork.Top, mi.rcWork.Right, mi.rcWork.Bottom);
        }

        // Work area of the monitor nearest to rect r. Used at startup, before the window has been
        // moved to (opt.X, opt.Y): the unplaced window still sits on the primary monitor, so
        // MonitorFromWindow(Handle) would return the primary work area and clamp the start rect there.
        WorkArea WorkForRect(RectI r)
        {
            Native.RECT nr = new Native.RECT();
            nr.Left = r.Left; nr.Top = r.Top; nr.Right = r.Left + r.Width; nr.Bottom = r.Top + r.Height;
            IntPtr mon = Native.MonitorFromRect(ref nr, 2); // MONITOR_DEFAULTTONEAREST
            Native.MONITORINFO mi = new Native.MONITORINFO();
            mi.cbSize = Marshal.SizeOf(typeof(Native.MONITORINFO));
            Native.GetMonitorInfo(mon, ref mi);
            return new WorkArea(mi.rcWork.Left, mi.rcWork.Top, mi.rcWork.Right, mi.rcWork.Bottom);
        }

        void Place(RectI r)
        {
            Native.SetWindowPos(Handle, IntPtr.Zero, r.Left, r.Top, r.Width, r.Height, Native.SWP_NOZORDER | Native.SWP_NOACTIVATE);
        }

        // ---- DWM title bar theming (Windows 11) ----
        static void Dwm(IntPtr h, int attr, int value) { try { Native.DwmSetWindowAttribute(h, attr, ref value, 4); } catch { } }

        void ApplyThemeColors(string t)
        {
            theme = t == "light" ? "light" : "dark";
            bool dark = theme == "dark";
            Color caption = dark ? Color.FromArgb(0x12, 0x15, 0x1C) : Color.White;
            BackColor = caption;
            web.DefaultBackgroundColor = caption;
            if (!IsHandleCreated) return;
            IntPtr h = Handle;
            Dwm(h, Native.DWMWA_USE_IMMERSIVE_DARK_MODE, dark ? 1 : 0);
            Dwm(h, Native.DWMWA_WINDOW_CORNER_PREFERENCE, Native.DWMWCP_ROUND);
            Dwm(h, Native.DWMWA_BORDER_COLOR, Protocol.HexToColorRef(dark ? "#1E2430" : "#E2E8F0"));
            Dwm(h, Native.DWMWA_CAPTION_COLOR, Protocol.HexToColorRef(dark ? "#12151C" : "#FFFFFF"));
            Dwm(h, Native.DWMWA_TEXT_COLOR, Protocol.HexToColorRef(dark ? "#F1F5F9" : "#0F1419"));
            Native.SetWindowPos(h, IntPtr.Zero, 0, 0, 0, 0, Native.SWP_NOMOVE | Native.SWP_NOSIZE | Native.SWP_NOZORDER | Native.SWP_NOACTIVATE | Native.SWP_FRAMECHANGED);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            ApplyThemeColors(theme);
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            if (!placed)
            {
                placed = true;
                RectI start = new RectI(opt.X, opt.Y, Protocol.FoldedWidth, Protocol.FoldedHeight);
                if (savedFolded.HasValue && savedFolded.Value.Width < Protocol.NarrowThreshold) start = savedFolded.Value;
                WorkArea w = WorkForRect(start);
                // keep the start rect on the monitor that contains it (second monitor by default)
                start = Protocol.ComputeFold(start, start, Protocol.FoldedWidth, w);
                uint flags = Native.SWP_NOACTIVATE | (opt.Topmost ? 0 : Native.SWP_NOZORDER);
                Native.SetWindowPos(Handle, opt.Topmost ? Native.HWND_TOPMOST : IntPtr.Zero, start.Left, start.Top, start.Width, start.Height, flags);
                Log("placed " + start + " topmost=" + opt.Topmost);
            }
            InitWebView();
        }

        async void InitWebView()
        {
            try
            {
                string udf = Path.Combine(opt.DataDir, "WebView2");
                Directory.CreateDirectory(udf);
                CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, udf);
                await web.EnsureCoreWebView2Async(env);
                CoreWebView2 c = web.CoreWebView2;
                c.Settings.AreDevToolsEnabled = false;
                c.Settings.AreDefaultContextMenusEnabled = false;
                c.Settings.IsStatusBarEnabled = false;
                c.Settings.AreHostObjectsAllowed = false;
                c.Settings.IsWebMessageEnabled = true;
                c.Settings.IsZoomControlEnabled = false;
                c.NavigationStarting += (s, a) => { if (!Protocol.IsAllowedNavigation(a.Uri, opt.Port)) { a.Cancel = true; Log("blocked navigation"); } };
                c.NewWindowRequested += (s, a) => { a.Handled = true; };
                c.DownloadStarting += (s, a) => { a.Cancel = true; };
                c.PermissionRequested += (s, a) => { a.State = CoreWebView2PermissionState.Deny; };
                c.WebMessageReceived += OnWebMessage;
                c.ProcessFailed += (s, a) => { Log("webview process failed " + a.ProcessFailedKind); };
                c.Navigate("http://127.0.0.1:" + opt.Port + "/panel.html");
                Log("webview ready, runtime " + CoreWebView2Environment.GetAvailableBrowserVersionString());
            }
            catch (Exception ex)
            {
                Log("webview init failed: " + ex.GetType().Name + ": " + ex.Message);
                MessageBox.Show(this, "The Status Panel could not start its WebView2 view.\n" + ex.Message, Protocol.PanelTitle, MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        void OnWebMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (!Protocol.IsTrustedSource(e.Source, opt.Port)) { Log("ignored message from untrusted source"); return; }
            string json;
            try { json = e.WebMessageAsJson; } catch { return; }
            // postMessage(object) arrives as the object; postMessage(string) arrives as a JSON string -> unwrap once.
            if (json != null && json.Length > 1 && json[0] == '"')
            {
                try { json = (string)new System.Web.Script.Serialization.JavaScriptSerializer().DeserializeObject(json); } catch { return; }
            }
            HostCommand cmd = Protocol.ParseMessage(json);
            if (!cmd.Ok) { Log("rejected message: " + cmd.Error); return; }
            if (cmd.Kind == HostCommandKind.Theme) { ApplyThemeColors(cmd.Theme); return; }
            if (cmd.Kind == HostCommandKind.Window) { ApplyWindow(cmd.Expanded); }
        }

        void ApplyWindow(bool expanded)
        {
            if (WindowState != FormWindowState.Normal) return; // don't fight a maximized window
            RectI cur = CurrentRect();
            WorkArea w = Work();
            RectI target;
            if (expanded)
            {
                if (cur.Width < Protocol.NarrowThreshold) SaveFolded(cur);
                RectI basis = (cur.Width < Protocol.NarrowThreshold || !savedFolded.HasValue) ? cur : savedFolded.Value;
                target = Protocol.ComputeExpand(basis, w, Protocol.ExpandedWidth);
            }
            else target = Protocol.ComputeFold(cur, savedFolded, Protocol.FoldedWidth, w);
            if (!target.Equals(cur)) Place(target);
            Log((expanded ? "expand " : "fold ") + cur + " -> " + target);
        }

        // Second launch asks the running host to come forward (registered message).
        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Program.ShowMsg && Program.ShowMsg != 0)
            {
                if (Native.IsIconic(Handle)) Native.ShowWindow(Handle, 9);
                Native.SetForegroundWindow(Handle);
            }
            base.WndProc(ref m);
        }
    }

    internal static class Program
    {
        public static int ShowMsg;

        [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int RegisterWindowMessage(string s);
        [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr ctx);

        [STAThread]
        static void Main(string[] args)
        {
            Options opt = Options.Parse(args);
            try { Directory.CreateDirectory(opt.DataDir); } catch { }
            try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { try { SetProcessDPIAware(); } catch { } }

            bool created;
            using (Mutex mutex = new Mutex(true, "Local\\StatusPanelHost", out created))
            {
                ShowMsg = RegisterWindowMessage("StatusPanelHost.Show");
                if (!created)
                {
                    if (ShowMsg != 0) PostMessage(new IntPtr(0xffff), (uint)ShowMsg, IntPtr.Zero, IntPtr.Zero);
                    return;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new HostForm(opt));
                GC.KeepAlive(mutex);
            }
        }

        [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
        [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
    }
}
