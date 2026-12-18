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
            Application.Run(new QuantHub(Array.IndexOf(args, "--software") >= 0));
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
    }

    private void UpdateMemoryMode()
    {
        if (view.IsDisposed || view.CoreWebView2 == null) return;
        // Keep session heartbeats and alerts alive even when minimized.
        view.CoreWebView2.MemoryUsageTargetLevel = WindowState == FormWindowState.Minimized
            ? CoreWebView2MemoryUsageTargetLevel.Low : CoreWebView2MemoryUsageTargetLevel.Normal;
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
            UpdateMemoryMode();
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
