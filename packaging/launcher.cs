// Compiled by build.py with the Windows .NET Framework compiler.
// No shell, PATH lookup or system Python is needed to start the application.
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyTitle("Video Screenshot Compiler")]
[assembly: AssemblyProduct("Video Screenshot Compiler")]

internal static class Launcher
{
    const string Title = "Video Screenshot Compiler";
    static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    static readonly string App = Path.Combine(Root, "_app");
    static readonly string Runtime = Path.Combine(App, "python");
    static readonly string Python = Path.Combine(Runtime, "python.exe");

    static void Configure()
    {
        Environment.SetEnvironmentVariable("PYTHONHOME", null);
        Environment.SetEnvironmentVariable("PYTHONPATH", null);
        foreach (string name in new[] { "PYTHONUTF8", "PYTHONNOUSERSITE", "VSC_PORTABLE",
                   "ORT_DISABLE_TELEMETRY", "HF_HUB_DISABLE_TELEMETRY", "PIP_DISABLE_PIP_VERSION_CHECK" })
            Environment.SetEnvironmentVariable(name, "1");
        Environment.SetEnvironmentVariable("PIP_CACHE_DIR", Path.Combine(App, "pip-cache"));
        Environment.SetEnvironmentVariable("TCL_LIBRARY", Path.Combine(Runtime, @"tcl\tcl8.6"));
        Environment.SetEnvironmentVariable("TK_LIBRARY", Path.Combine(Runtime, @"tcl\tk8.6"));
        string tools = Path.Combine(App, "tools");
        Environment.SetEnvironmentVariable("FFMPEG_EXE", Path.Combine(tools, "ffmpeg.exe"));
        Environment.SetEnvironmentVariable("FFPROBE_EXE", Path.Combine(tools, "ffprobe.exe"));
        Environment.SetEnvironmentVariable("PATH", Runtime + ";" + tools + ";" + Environment.GetEnvironmentVariable("PATH"));
    }

    // Only fixed arguments are used. Paths with spaces and shell characters
    // travel separately through FileName and WorkingDirectory.
    static void Run(string file, string args, string cwd)
    {
        var start = new ProcessStartInfo(file, args) {
            WorkingDirectory = cwd, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        using (var child = new Process { StartInfo = start })
        {
            string last = "";
            DataReceivedEventHandler read = (sender, line) => {
                if (!String.IsNullOrWhiteSpace(line.Data))
                    last = line.Data.Substring(0, Math.Min(500, line.Data.Length));
            };
            child.OutputDataReceived += read;
            child.ErrorDataReceived += read;
            child.Start();
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            child.WaitForExit();
            if (child.ExitCode != 0)
                throw new InvalidOperationException("Exit code " + child.ExitCode + ". " + last);
        }
    }

    static bool RuntimeReady()
    {
        if (!File.Exists(Python)) return false;
        try {
            Run(Python, "-I -S -c \"import hashlib,json,pathlib,ssl,tarfile,tempfile,urllib.request,zipfile\"", Root);
            return true;
        }
        catch (Win32Exception) { return false; }
        catch (InvalidOperationException) { return false; }
    }

    // Only needed if Python itself cannot run portable_repair.py. Both the URL
    // and the checksum are embedded at build time from the reviewed inputs.
    static void RestoreRuntime()
    {
        string work = Directory.CreateDirectory(Path.Combine(App, Guid.NewGuid().ToString())).FullName;
        try {
            string archive = Path.Combine(work, "python.tar.gz");
            using (var pin = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("python-pin")))
            using (var web = new WebClient())
            using (var hash = SHA256.Create()) {
                ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
                web.Headers[HttpRequestHeader.UserAgent] = "VSC-portable-repair";
                web.DownloadFile(pin.ReadLine(), archive);
                using (var input = File.OpenRead(archive)) {
                    string hex = BitConverter.ToString(hash.ComputeHash(input)).Replace("-", "");
                    if (!String.Equals(hex, pin.ReadLine(), StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("Python package checksum mismatch.");
                }
            }
            Run(Path.Combine(Environment.SystemDirectory, "tar.exe"), "-xzf python.tar.gz", work);
            foreach (string src in Directory.EnumerateFiles(Path.Combine(work, "python"), "*", SearchOption.AllDirectories)) {
                string dest = Path.Combine(App, src.Substring(work.Length + 1));
                if (File.Exists(dest) && new FileInfo(dest).Length == new FileInfo(src).Length) continue;
                Directory.CreateDirectory(Path.GetDirectoryName(dest));
                File.Copy(src, dest, true);
            }
        }
        finally { Directory.Delete(work, true); }
    }

    static void Prepare()
    {
        foreach (string file in new[] { "portable_repair.py", @"notices\portable-files.json", @"notices\dependencies.json" })
            if (!File.Exists(Path.Combine(App, file)))
                throw new FileNotFoundException("Missing _app\\" + file + ".");
        if (!RuntimeReady()) {
            RestoreRuntime();
            if (!RuntimeReady()) throw new InvalidDataException("The included Python runtime could not start.");
        }
        Run(Python, @"-I -S _app\portable_repair.py", Root);
        // Optional speech or connection setup failures must not block local work.
        try { Run(Python, @"-u _app\setup_ai.py", Root); }
        catch (InvalidOperationException) { }
    }

    [STAThread]
    static int Main()
    {
        bool prepared = false;
        try {
            Configure();
            Task setup = Task.Run((Action)Prepare);
            // Avoid flashing a window on fast starts. Show progress during repair or model setup.
            if (!setup.Wait(1000)) {
                Application.EnableVisualStyles();
                using (var form = new Form { Text = Title, Width = 400, Height = 108,
                        ControlBox = false, FormBorderStyle = FormBorderStyle.FixedDialog,
                        StartPosition = FormStartPosition.CenterScreen, Padding = new Padding(12) }) {
                    form.Controls.Add(new Label { Text = "Preparing local tools...", Dock = DockStyle.Top });
                    form.Controls.Add(new ProgressBar { Style = ProgressBarStyle.Marquee, Dock = DockStyle.Bottom });
                    form.Shown += async (sender, e) => {
                        await Task.WhenAny(setup);
                        form.Close();
                    };
                    Application.Run(form);
                }
                setup.GetAwaiter().GetResult();
            }
            prepared = true;
            Run(Python, @"-u _app\video_screenshot_compiler.py", Root);
            return 0;
        }
        catch (Exception error) {
            string help = prepared ? "VSC closed unexpectedly." :
                "VSC could not start. Extract the complete ZIP to a writable folder and keep _app beside VSC.exe.";
            MessageBox.Show(help + "\n\n" + error.GetBaseException().Message,
                Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
