using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class QuantHub : Form
{
    private const string Caption = "QuantHub · 星云量化工作台";
    private const string Home = "http://127.0.0.1:8788/";
    private readonly WebView2 view;
    private readonly bool software;
    private readonly System.Windows.Forms.Timer inactive = new System.Windows.Forms.Timer { Interval = 15000 };
    private bool locked, background, registered, ready;
    private CoreWebView2MemoryUsageTargetLevel? memoryMode;

    [DllImport("wtsapi32.dll")] static extern bool WTSRegisterSessionNotification(IntPtr hwnd, int flags);
    [DllImport("wtsapi32.dll")] static extern bool WTSUnRegisterSessionNotification(IntPtr hwnd);
    [DllImport("wtsapi32.dll")] static extern bool WTSQuerySessionInformationW(
        IntPtr server, int session, int infoClass, out IntPtr buffer, out int bytes);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr buffer);

    // x64 WTSINFOEX level 1 has the aligned union at offset 8. The first
    // three DWORDs in it are session id, connection state and session flags.
    private static bool IsSessionLocked()
    {
        IntPtr data;
        int bytes;
        if (!WTSQuerySessionInformationW(IntPtr.Zero, -1, 25, out data, out bytes)) return false;
        try { return bytes >= 20 && Marshal.ReadInt32(data) == 1 && Marshal.ReadInt32(data, 16) == 0; }
        finally { WTSFreeMemory(data); }
    }

    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        registered = WTSRegisterSessionNotification(Handle, 0);
        locked = registered && IsSessionLocked();
    }

    protected override void OnHandleDestroyed(EventArgs e)
    {
        if (registered) WTSUnRegisterSessionNotification(Handle);
        registered = false;
        base.OnHandleDestroyed(e);
    }

    protected override void WndProc(ref Message m)
    {
        const int SessionChange = 0x02B1, SessionLock = 7, SessionUnlock = 8;
        base.WndProc(ref m);
        if (m.Msg != SessionChange || !registered) return;
        int reason = m.WParam.ToInt32();
        if (reason != SessionLock && reason != SessionUnlock) return;
        locked = reason == SessionLock;
        UpdateMemoryMode();
    }

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hwnd, int command);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr FindWindow(string cls, string title);

    [STAThread]
    static void Main(string[] args)
    {
        bool first;
        using (var gate = new Mutex(true, @"Local\QuantHub.Workbench.8788", out first))
        {
            if (!first)
            {
                var hwnd = FindWindow(null, Caption);
                if (IsIconic(hwnd)) ShowWindow(hwnd, 9);
                SetForegroundWindow(hwnd);
                return;
            }
            SetProcessDPIAware();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            // Use all icon sizes so WinForms can select small and large window
            // icons independently of the Explorer executable icon.
            var iconFile = Path.Combine(Application.StartupPath, "QuantHub.ico");
            using (var icon = File.Exists(iconFile) ? new Icon(iconFile, SystemInformation.IconSize)
                                                    : Icon.ExtractAssociatedIcon(Application.ExecutablePath))
            using (var window = new QuantHub(Array.IndexOf(args, "--software") >= 0))
            {
                window.Icon = icon;
                Application.Run(window);
            }
        }
    }

    QuantHub(bool useSoftware)
    {
        software = useSoftware;
        Text = Caption;
        BackColor = Color.FromArgb(12, 12, 11);
        StartPosition = FormStartPosition.CenterScreen;
        Size = new Size(1350, 850);
        WindowState = FormWindowState.Maximized;
        view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = BackColor };
        Controls.Add(view);
        Shown += Open;
        Resize += delegate { UpdateMemoryMode(); };
        Deactivate += delegate { inactive.Start(); };
        Activated += delegate {
            inactive.Stop();
            background = false;
            if (registered) locked = IsSessionLocked();
            UpdateMemoryMode();
        };
        inactive.Tick += delegate {
            inactive.Stop();
            background = true;
            UpdateMemoryMode();
        };
        FormClosed += delegate { inactive.Dispose(); };
    }

    private void UpdateMemoryMode()
    {
        if (!ready || view.IsDisposed || view.CoreWebView2 == null) return;
        // Hide only while locked. An inactive window can still be visible on
        // another monitor. Never suspend script execution or session renewals.
        if (view.Visible == locked && Visible) view.Visible = !locked;
        var mode = locked || background || WindowState == FormWindowState.Minimized
            ? CoreWebView2MemoryUsageTargetLevel.Low : CoreWebView2MemoryUsageTargetLevel.Normal;
        if (memoryMode == mode) return;
        view.CoreWebView2.MemoryUsageTargetLevel = mode;
        memoryMode = mode;
    }

    private async void Open(object sender, EventArgs e)
    {
        try
        {
            var profile = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                       "QuantHub", "Desktop");
            var options = new CoreWebView2EnvironmentOptions();
            if (software) options.AdditionalBrowserArguments = "--disable-gpu";
            var env = await CoreWebView2Environment.CreateAsync(null, profile, options);
            if (IsDisposed) return;
            await view.EnsureCoreWebView2Async(env);
            if (IsDisposed) return;
            var core = view.CoreWebView2;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsWebMessageEnabled = false;
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.IsGeneralAutofillEnabled = false;
            core.Settings.IsPasswordAutosaveEnabled = false;
            core.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs nav) {
                if (!nav.Uri.StartsWith(Home, StringComparison.Ordinal)) nav.Cancel = true;
            };
            core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs win) {
                win.Handled = true;
                Uri uri;
                if (win.IsUserInitiated && Uri.TryCreate(win.Uri, UriKind.Absolute, out uri)
                    && (uri.Scheme == Uri.UriSchemeHttps || uri.Scheme == Uri.UriSchemeHttp))
                    Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
            };
            core.NavigationCompleted += delegate {
                ready = true;
                UpdateMemoryMode();
            };
            core.Navigate(Home);
        }
        catch (Exception ex)
        {
            if (IsDisposed) return;
            MessageBox.Show(this, "无法打开桌面版，请检查 WebView2 运行库或使用原工作台入口。\n" + ex.Message,
                            Caption, MessageBoxButtons.OK, MessageBoxIcon.Error);
            Close();
        }
    }
}
