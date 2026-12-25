using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace GPUPulseWindows
{
    internal static class NativeMethods
    {
        [DllImport("user32.dll", CharSet = CharSet.Auto)]
        internal static extern bool DestroyIcon(IntPtr handle);

        [DllImport("user32.dll")]
        internal static extern bool SetProcessDPIAware();
    }

    internal sealed class LiveSummary
    {
        public bool Running;
        public bool DemoEnabled;
        public int NodesOnline;
        public int NodesTotal;
        public int GpusFree;
        public int GpusTotal;
        public double AvgUtil;
        public int MaxTemp;
        public int AlertCount;
    }

    internal sealed class TrayApplication : ApplicationContext
    {
        private const string RunRegPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string RunRegName = "GPUPulse";

        private readonly string _appDir;
        private readonly string _projectDir;
        private readonly string _configPath;
        private readonly string _exampleConfigPath;
        private readonly string _runDir;
        private readonly string _pidPath;
        private readonly string _logPath;
        private readonly string _bundledServerExe;

        private readonly NotifyIcon _trayIcon;
        private readonly System.Windows.Forms.Timer _pollTimer;
        private readonly ToolStripMenuItem _statusItem;
        private readonly ToolStripMenuItem _openWebItem;
        private readonly ToolStripMenuItem _toggleServiceItem;
        private readonly ToolStripMenuItem _restartItem;
        private readonly ToolStripMenuItem _demoItem;
        private readonly ToolStripMenuItem _autoStartItem;

        private LiveSummary _summary = new LiveSummary();
        private IntPtr _currentIconHandle = IntPtr.Zero;
        private Icon _currentIcon = null;
        private volatile bool _isPolling = false;
        private int _managedServerPid = 0;

        public TrayApplication()
        {
            _appDir = Path.GetDirectoryName(Application.ExecutablePath) ?? Environment.CurrentDirectory;
            _bundledServerExe = Path.Combine(_appDir, "gpu-pulse-server.exe");

            if (File.Exists(_bundledServerExe) || Directory.Exists(Path.Combine(_appDir, "server")))
            {
                _projectDir = _appDir;
            }
            else
            {
                string parent = Directory.GetParent(_appDir) != null ? Directory.GetParent(_appDir).FullName : _appDir;
                _projectDir = Directory.Exists(Path.Combine(parent, "server")) ? parent : _appDir;
            }

            _configPath = Path.Combine(_projectDir, "config.json");
            _exampleConfigPath = Path.Combine(_projectDir, "config.example.json");
            _runDir = Path.Combine(_projectDir, "run");
            _pidPath = Path.Combine(_runDir, "gpu-pulse.pid");
            _logPath = Path.Combine(_runDir, "server.log");

            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Opening += delegate { UpdateMenuUI(); TriggerPoll(); };

            _statusItem = new ToolStripMenuItem("正在检测服务状态...");
            _statusItem.Enabled = false;
            menu.Items.Add(_statusItem);

            _openWebItem = new ToolStripMenuItem("打开监控网页", null, OnOpenDashboard);
            _openWebItem.Font = new Font(_openWebItem.Font, FontStyle.Bold);
            menu.Items.Add(_openWebItem);

            menu.Items.Add(new ToolStripSeparator());

            _toggleServiceItem = new ToolStripMenuItem("启动监控服务", null, OnToggleService);
            menu.Items.Add(_toggleServiceItem);

            _restartItem = new ToolStripMenuItem("重启监控服务", null, OnRestartService);
            menu.Items.Add(_restartItem);

            menu.Items.Add(new ToolStripSeparator());

            _demoItem = new ToolStripMenuItem("演示模式（模拟 4 台服务器）", null, OnToggleDemo);
            menu.Items.Add(_demoItem);

            _autoStartItem = new ToolStripMenuItem("开机自动启动", null, OnToggleAutoStart);
            menu.Items.Add(_autoStartItem);

            menu.Items.Add(new ToolStripSeparator());

            menu.Items.Add(new ToolStripMenuItem("打开配置文件 (config.json)", null, OnOpenConfig));
            menu.Items.Add(new ToolStripMenuItem("查看运行日志", null, OnOpenLog));
            menu.Items.Add(new ToolStripMenuItem("打开程序目录", null, OnOpenFolder));

            menu.Items.Add(new ToolStripSeparator());

            menu.Items.Add(new ToolStripMenuItem("停止服务并退出", null, OnQuitAndStop));
            menu.Items.Add(new ToolStripMenuItem("仅退出托盘图标（保持后台运行）", null, OnQuitKeepRunning));

            _trayIcon = new NotifyIcon();
            _trayIcon.ContextMenuStrip = menu;
            _trayIcon.Visible = true;
            _trayIcon.MouseDoubleClick += delegate(object s, MouseEventArgs e)
            {
                if (e.Button == MouseButtons.Left)
                {
                    OnOpenDashboard(s, e);
                }
            };

            UpdateTrayVisual();
            UpdateMenuUI();

            _pollTimer = new System.Windows.Forms.Timer();
            _pollTimer.Interval = 3000;
            _pollTimer.Tick += delegate { TriggerPoll(); };
            _pollTimer.Start();

            // Auto-start backend on launch if not already running.
            ThreadPool.QueueUserWorkItem(delegate
            {
                if (!IsServerHealthy())
                {
                    StartServerProcess();
                }
                TriggerPoll();
            });
        }

        private string GetServerBaseUrl()
        {
            string host = "127.0.0.1";
            int port = 8765;
            try
            {
                if (File.Exists(_configPath))
                {
                    string raw = File.ReadAllText(_configPath, Encoding.UTF8);
                    JavaScriptSerializer ser = new JavaScriptSerializer();
                    Dictionary<string, object> root = ser.DeserializeObject(raw) as Dictionary<string, object>;
                    if (root != null && root.ContainsKey("server"))
                    {
                        Dictionary<string, object> srv = root["server"] as Dictionary<string, object>;
                        if (srv != null)
                        {
                            if (srv.ContainsKey("host") && srv["host"] != null)
                            {
                                string h = srv["host"].ToString().Trim();
                                if (!string.IsNullOrEmpty(h))
                                {
                                    host = (h == "0.0.0.0" || h == "::") ? "127.0.0.1" : h;
                                }
                            }
                            if (srv.ContainsKey("port") && srv["port"] != null)
                            {
                                int parsed;
                                if (int.TryParse(srv["port"].ToString(), out parsed) && parsed > 0)
                                {
                                    port = parsed;
                                }
                            }
                        }
                    }
                }
            }
            catch
            {
            }
            return string.Format("http://{0}:{1}", host, port);
        }

        private bool IsServerHealthy()
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(GetServerBaseUrl() + "/api/health");
                req.Timeout = 1200;
                req.ReadWriteTimeout = 1200;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                {
                    return resp.StatusCode == HttpStatusCode.OK;
                }
            }
            catch
            {
                return false;
            }
        }

        private void EnsureConfigExists()
        {
            if (!Directory.Exists(_runDir))
            {
                Directory.CreateDirectory(_runDir);
            }
            if (!File.Exists(_configPath) && File.Exists(_exampleConfigPath))
            {
                File.Copy(_exampleConfigPath, _configPath, false);
            }
        }

        private string FindPythonExecutable()
        {
            string[] names = new string[] { "pythonw.exe", "python.exe", "pyw.exe", "py.exe" };
            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            string[] dirs = pathEnv.Split(';');
            foreach (string name in names)
            {
                foreach (string dir in dirs)
                {
                    if (string.IsNullOrWhiteSpace(dir)) continue;
                    try
                    {
                        string full = Path.Combine(dir.Trim(), name);
                        if (File.Exists(full)) return full;
                    }
                    catch
                    {
                    }
                }
            }
            return "python.exe";
        }

        private void StartServerProcess()
        {
            try
            {
                if (IsServerHealthy()) return;
                EnsureConfigExists();

                string exePath;
                string args;
                if (File.Exists(_bundledServerExe))
                {
                    exePath = _bundledServerExe;
                    args = string.Format("--config \"{0}\"", _configPath);
                }
                else
                {
                    exePath = FindPythonExecutable();
                    string pyPrefix = exePath.EndsWith("py.exe", StringComparison.OrdinalIgnoreCase)
                        || exePath.EndsWith("pyw.exe", StringComparison.OrdinalIgnoreCase)
                        ? "-3 "
                        : "";
                    args = string.Format("{0}-m server.main --config \"{1}\"", pyPrefix, _configPath);
                }

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = exePath;
                psi.Arguments = args;
                psi.WorkingDirectory = _projectDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.WindowStyle = ProcessWindowStyle.Hidden;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;

                Process proc = Process.Start(psi);
                if (proc != null)
                {
                    _managedServerPid = proc.Id;
                    File.WriteAllText(_pidPath, proc.Id.ToString(), Encoding.UTF8);

                    // Drain stdout/stderr asynchronously to server.log so pipe never blocks.
                    StreamWriter logWriter = null;
                    try
                    {
                        logWriter = new StreamWriter(_logPath, true, Encoding.UTF8);
                        logWriter.AutoFlush = true;
                        logWriter.WriteLine(string.Format("\n--- GPU Pulse starting at {0:yyyy-MM-dd HH:mm:ss} (PID {1}) ---", DateTime.Now, proc.Id));
                    }
                    catch
                    {
                    }

                    object logLock = new object();
                    proc.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                    {
                        if (e.Data != null && logWriter != null)
                        {
                            lock (logLock)
                            {
                                try { logWriter.WriteLine(e.Data); } catch { }
                            }
                        }
                    };
                    proc.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                    {
                        if (e.Data != null && logWriter != null)
                        {
                            lock (logLock)
                            {
                                try { logWriter.WriteLine(e.Data); } catch { }
                            }
                        }
                    };
                    proc.EnableRaisingEvents = true;
                    proc.Exited += delegate
                    {
                        if (logWriter != null)
                        {
                            lock (logLock)
                            {
                                try { logWriter.Dispose(); } catch { }
                                logWriter = null;
                            }
                        }
                    };
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();

                    for (int i = 0; i < 25; i++)
                    {
                        if (IsServerHealthy() || proc.HasExited) break;
                        Thread.Sleep(200);
                    }
                }
            }
            catch (Exception ex)
            {
                try
                {
                    if (!Directory.Exists(_runDir)) Directory.CreateDirectory(_runDir);
                    File.AppendAllText(_logPath, "\n[Tray Error] " + ex.Message + "\n", Encoding.UTF8);
                }
                catch
                {
                }
            }
        }

        private void StopServerProcess()
        {
            List<int> pids = new List<int>();
            if (_managedServerPid > 0)
            {
                pids.Add(_managedServerPid);
                _managedServerPid = 0;
            }
            if (File.Exists(_pidPath))
            {
                try
                {
                    int pid;
                    if (int.TryParse(File.ReadAllText(_pidPath, Encoding.UTF8).Trim(), out pid) && pid > 0)
                    {
                        if (!pids.Contains(pid)) pids.Add(pid);
                    }
                }
                catch
                {
                }
            }

            foreach (int pid in pids)
            {
                try
                {
                    ProcessStartInfo psi = new ProcessStartInfo("taskkill", string.Format("/PID {0} /T /F", pid));
                    psi.UseShellExecute = false;
                    psi.CreateNoWindow = true;
                    Process killer = Process.Start(psi);
                    if (killer != null) killer.WaitForExit(3000);
                }
                catch
                {
                }
            }

            try
            {
                if (File.Exists(_pidPath)) File.Delete(_pidPath);
            }
            catch
            {
            }
        }

        private void TriggerPoll()
        {
            if (_isPolling) return;
            _isPolling = true;
            ThreadPool.QueueUserWorkItem(delegate
            {
                LiveSummary next = new LiveSummary();
                try
                {
                    HttpWebRequest req = (HttpWebRequest)WebRequest.Create(GetServerBaseUrl() + "/api/snapshot");
                    req.Timeout = 1800;
                    req.ReadWriteTimeout = 1800;
                    using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                    using (Stream stream = resp.GetResponseStream())
                    using (StreamReader reader = new StreamReader(stream, Encoding.UTF8))
                    {
                        string json = reader.ReadToEnd();
                        JavaScriptSerializer ser = new JavaScriptSerializer();
                        ser.MaxJsonLength = 8 * 1024 * 1024;
                        Dictionary<string, object> obj = ser.DeserializeObject(json) as Dictionary<string, object>;
                        if (obj != null)
                        {
                            next.Running = true;
                            next.DemoEnabled = obj.ContainsKey("demo_enabled") && Convert.ToBoolean(obj["demo_enabled"]);
                            Dictionary<string, object> cluster = obj.ContainsKey("cluster") ? obj["cluster"] as Dictionary<string, object> : null;
                            if (cluster != null)
                            {
                                next.NodesOnline = ReadInt(cluster, "nodes_online");
                                next.NodesTotal = ReadInt(cluster, "nodes_total");
                                next.GpusFree = ReadInt(cluster, "gpus_free");
                                next.GpusTotal = ReadInt(cluster, "gpus_total");
                                next.AvgUtil = ReadDouble(cluster, "avg_gpu_util");
                                next.MaxTemp = ReadInt(cluster, "max_temp_c");
                            }
                            ICollection alerts = obj.ContainsKey("alerts") ? obj["alerts"] as ICollection : null;
                            if (alerts != null) next.AlertCount = alerts.Count;
                        }
                    }
                }
                catch
                {
                    next.Running = false;
                }
                finally
                {
                    _isPolling = false;
                }

                try
                {
                    if (_trayIcon.ContextMenuStrip != null && _trayIcon.ContextMenuStrip.IsHandleCreated)
                    {
                        _trayIcon.ContextMenuStrip.BeginInvoke((MethodInvoker)delegate
                        {
                            _summary = next;
                            UpdateTrayVisual();
                            UpdateMenuUI();
                        });
                    }
                    else
                    {
                        _summary = next;
                        UpdateTrayVisual();
                        UpdateMenuUI();
                    }
                }
                catch
                {
                }
            });
        }

        private static int ReadInt(Dictionary<string, object> dict, string key)
        {
            if (!dict.ContainsKey(key) || dict[key] == null) return 0;
            try { return Convert.ToInt32(dict[key]); } catch { return 0; }
        }

        private static double ReadDouble(Dictionary<string, object> dict, string key)
        {
            if (!dict.ContainsKey(key) || dict[key] == null) return 0.0;
            try { return Convert.ToDouble(dict[key]); } catch { return 0.0; }
        }

        private void UpdateTrayVisual()
        {
            Color badgeColor;
            if (!_summary.Running) badgeColor = Color.FromArgb(142, 142, 147);
            else if (_summary.AlertCount > 0) badgeColor = Color.FromArgb(255, 59, 48);
            else if (_summary.GpusFree > 0) badgeColor = Color.FromArgb(52, 199, 89);
            else badgeColor = Color.FromArgb(0, 122, 255);

            Icon nextIcon = CreateTrayIcon(badgeColor, _summary.Running);
            _trayIcon.Icon = nextIcon;

            if (_currentIcon != null)
            {
                _currentIcon.Dispose();
                _currentIcon = null;
            }
            if (_currentIconHandle != IntPtr.Zero)
            {
                NativeMethods.DestroyIcon(_currentIconHandle);
                _currentIconHandle = IntPtr.Zero;
            }
            _currentIcon = nextIcon;
            _currentIconHandle = nextIcon.Handle;

            string tip;
            if (_summary.Running)
            {
                if (_summary.GpusTotal > 0)
                {
                    tip = string.Format("GPU Pulse · {0}/{1} 空闲 · {2}% · {3}°C",
                        _summary.GpusFree, _summary.GpusTotal, (int)Math.Round(_summary.AvgUtil), _summary.MaxTemp);
                }
                else
                {
                    tip = "GPU Pulse · 运行中（等待节点接入）";
                }
            }
            else
            {
                tip = "GPU Pulse · 已停止";
            }

            if (tip.Length > 62) tip = tip.Substring(0, 62);
            _trayIcon.Text = tip;
        }

        private static Icon CreateTrayIcon(Color statusColor, bool active)
        {
            using (Bitmap bmp = new Bitmap(32, 32))
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);

                Color cardFill = active ? Color.FromArgb(0, 122, 255) : Color.FromArgb(110, 110, 118);
                using (GraphicsPath path = RoundedRect(new Rectangle(2, 2, 28, 28), 7))
                using (SolidBrush br = new SolidBrush(cardFill))
                {
                    g.FillPath(br, path);
                }

                // Inner GPU chip outline
                using (Pen pen = new Pen(Color.White, 2.0f))
                {
                    g.DrawRectangle(pen, 8, 9, 16, 14);
                    g.DrawEllipse(pen, 10, 12, 7, 7);
                    g.DrawLine(pen, 19, 13, 22, 13);
                    g.DrawLine(pen, 19, 16, 22, 16);
                    g.DrawLine(pen, 19, 19, 22, 19);
                }

                // Live status indicator dot at bottom-right
                using (SolidBrush border = new SolidBrush(Color.White))
                using (SolidBrush dot = new SolidBrush(statusColor))
                {
                    g.FillEllipse(border, 20, 20, 11, 11);
                    g.FillEllipse(dot, 22, 22, 7, 7);
                }

                return Icon.FromHandle(bmp.GetHicon());
            }
        }

        private static GraphicsPath RoundedRect(Rectangle bounds, int radius)
        {
            int d = radius * 2;
            GraphicsPath path = new GraphicsPath();
            path.AddArc(bounds.X, bounds.Y, d, d, 180, 90);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270, 90);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0, 90);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }

        private void UpdateMenuUI()
        {
            string urlDisplay = GetServerBaseUrl().Replace("http://", "");
            _openWebItem.Text = string.Format("打开监控网页 ({0})", urlDisplay);

            if (_summary.Running)
            {
                string mode = _summary.DemoEnabled ? "演示" : "正式";
                _statusItem.Text = string.Format("● 运行中（{0}）· {1}/{2} 节点 · {3}/{4} 空闲卡 · {5}°C",
                    mode, _summary.NodesOnline, _summary.NodesTotal, _summary.GpusFree, _summary.GpusTotal, _summary.MaxTemp);
                _toggleServiceItem.Text = "停止监控服务";
                _restartItem.Enabled = true;
                _demoItem.Enabled = true;
                _demoItem.Checked = _summary.DemoEnabled;
            }
            else
            {
                _statusItem.Text = "○ 监控服务已停止";
                _toggleServiceItem.Text = "启动监控服务";
                _restartItem.Enabled = false;
                _demoItem.Enabled = false;
                _demoItem.Checked = false;
            }

            _autoStartItem.Checked = IsAutoStartEnabled();
        }

        private bool IsAutoStartEnabled()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunRegPath, false))
                {
                    return key != null && key.GetValue(RunRegName) != null;
                }
            }
            catch
            {
                return false;
            }
        }

        private void OnOpenDashboard(object sender, EventArgs e)
        {
            string url = GetServerBaseUrl();
            if (_summary.Running)
            {
                OpenShellTarget(url);
            }
            else
            {
                ThreadPool.QueueUserWorkItem(delegate
                {
                    StartServerProcess();
                    TriggerPoll();
                    OpenShellTarget(url);
                });
            }
        }

        private void OnToggleService(object sender, EventArgs e)
        {
            bool wasRunning = _summary.Running;
            ThreadPool.QueueUserWorkItem(delegate
            {
                if (wasRunning) StopServerProcess();
                else StartServerProcess();
                TriggerPoll();
            });
        }

        private void OnRestartService(object sender, EventArgs e)
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                StopServerProcess();
                Thread.Sleep(300);
                StartServerProcess();
                TriggerPoll();
            });
        }

        private void OnToggleDemo(object sender, EventArgs e)
        {
            bool target = !_summary.DemoEnabled;
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    HttpWebRequest req = (HttpWebRequest)WebRequest.Create(GetServerBaseUrl() + "/api/demo");
                    req.Method = "POST";
                    req.ContentType = "application/json";
                    req.Timeout = 2000;
                    byte[] body = Encoding.UTF8.GetBytes(target ? "{\"enabled\":true}" : "{\"enabled\":false}");
                    using (Stream s = req.GetRequestStream())
                    {
                        s.Write(body, 0, body.Length);
                    }
                    using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                    {
                    }
                }
                catch
                {
                }
                Thread.Sleep(250);
                TriggerPoll();
            });
        }

        private void OnToggleAutoStart(object sender, EventArgs e)
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunRegPath, true))
                {
                    if (key != null)
                    {
                        if (key.GetValue(RunRegName) != null)
                        {
                            key.DeleteValue(RunRegName, false);
                        }
                        else
                        {
                            key.SetValue(RunRegName, string.Format("\"{0}\"", Application.ExecutablePath));
                        }
                    }
                }
            }
            catch
            {
            }
            UpdateMenuUI();
        }

        private void OnOpenConfig(object sender, EventArgs e)
        {
            EnsureConfigExists();
            OpenShellTarget(_configPath);
        }

        private void OnOpenLog(object sender, EventArgs e)
        {
            EnsureConfigExists();
            if (!File.Exists(_logPath)) File.WriteAllText(_logPath, "", Encoding.UTF8);
            OpenShellTarget(_logPath);
        }

        private void OnOpenFolder(object sender, EventArgs e)
        {
            OpenShellTarget(_projectDir);
        }

        private void OnQuitAndStop(object sender, EventArgs e)
        {
            _pollTimer.Stop();
            _trayIcon.Visible = false;
            StopServerProcess();
            CleanupResources();
            ExitThread();
        }

        private void OnQuitKeepRunning(object sender, EventArgs e)
        {
            _pollTimer.Stop();
            _trayIcon.Visible = false;
            CleanupResources();
            ExitThread();
        }

        private void CleanupResources()
        {
            if (_currentIcon != null)
            {
                _currentIcon.Dispose();
                _currentIcon = null;
            }
            if (_currentIconHandle != IntPtr.Zero)
            {
                NativeMethods.DestroyIcon(_currentIconHandle);
                _currentIconHandle = IntPtr.Zero;
            }
            _trayIcon.Dispose();
        }

        private static void OpenShellTarget(string target)
        {
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(target);
                psi.UseShellExecute = true;
                Process.Start(psi);
            }
            catch
            {
            }
        }
    }

    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            bool createdNew;
            using (Mutex mutex = new Mutex(true, "Local\\GPUPulseWindowsTraySingleton", out createdNew))
            {
                if (!createdNew)
                {
                    // Already running: open web dashboard and exit.
                    try
                    {
                        ProcessStartInfo psi = new ProcessStartInfo("http://127.0.0.1:8765");
                        psi.UseShellExecute = true;
                        Process.Start(psi);
                    }
                    catch
                    {
                    }
                    return;
                }

                try { NativeMethods.SetProcessDPIAware(); } catch { }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new TrayApplication());
            }
        }
    }
}
