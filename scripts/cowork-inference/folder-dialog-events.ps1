# Observe native window events independently of the UI Automation search.
Add-Type @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public sealed class CoworkFolderDialogEvents : IDisposable {
    private delegate void WinEventProc(IntPtr hook, uint evt, IntPtr window, int objectId, int childId, uint thread, uint eventTick);
    [StructLayout(LayoutKind.Sequential)]
    private struct Message { public IntPtr window; public uint message; public UIntPtr wParam; public IntPtr lParam; public uint time; public int x; public int y; public uint privateData; }
    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr SetWinEventHook(uint first, uint last, IntPtr module, WinEventProc callback, uint process, uint thread, uint flags);
    [DllImport("user32.dll")]
    private static extern bool UnhookWinEvent(IntPtr hook);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern int GetMessage(out Message message, IntPtr window, uint first, uint last);
    [DllImport("user32.dll")]
    private static extern bool PeekMessage(out Message message, IntPtr window, uint first, uint last, uint remove);
    [DllImport("user32.dll")]
    private static extern IntPtr DispatchMessage(ref Message message);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool PostThreadMessage(uint thread, uint message, UIntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder text, int maximum);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();
    [DllImport("kernel32.dll")]
    public static extern uint GetTickCount();

    public sealed class Observation {
        public uint Event { get; set; }
        public uint EventTick { get; set; }
        public uint ReceivedTick { get; set; }
        public long Window { get; set; }
        public uint Process { get; set; }
        public bool Visible { get; set; }
    }
    private readonly List<Observation> observations = new List<Observation>();
    private readonly ManualResetEventSlim ready = new ManualResetEventSlim();
    private readonly WinEventProc callback;
    private readonly Thread worker;
    private readonly string title;
    private volatile uint workerId;
    private volatile bool cancelled;
    private Exception startupError;
    private Exception listenerError;
    public bool Overflow { get; private set; }
    public string CallbackError { get; private set; }
    public string Error { get { return listenerError == null ? null : listenerError.GetType().Name; } }
    public int? ErrorCode { get { return (listenerError as Win32Exception)?.NativeErrorCode; } }

    public CoworkFolderDialogEvents(string title) {
        this.title = title;
        callback = Record;
        worker = new Thread(Run) { IsBackground = true };
        worker.Start();
        if (!ready.Wait(TimeSpan.FromSeconds(5))) {
            cancelled = true;
            uint id = workerId;
            if (id != 0) PostThreadMessage(id, 0x0012, UIntPtr.Zero, IntPtr.Zero);
            throw new TimeoutException("Window event listener did not start");
        }
        if (startupError != null) throw new InvalidOperationException("Window event listener could not start", startupError);
    }

    private void Run() {
        var hooks = new List<IntPtr>();
        bool started = false;
        try {
            workerId = GetCurrentThreadId();
            Message ignored;
            PeekMessage(out ignored, IntPtr.Zero, 0, 0, 0);
            foreach (uint evt in new uint[] { 0x8000, 0x8002, 0x800C }) {
                if (cancelled) return;
                IntPtr hook = SetWinEventHook(evt, evt, IntPtr.Zero, callback, 0, 0, 0);
                if (hook == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
                hooks.Add(hook);
            }
            if (cancelled) return;
            started = true;
            ready.Set();
            int status;
            while ((status = GetMessage(out ignored, IntPtr.Zero, 0, 0)) > 0) {
                if (cancelled) return;
                DispatchMessage(ref ignored);
            }
            if (status < 0) throw new Win32Exception(Marshal.GetLastWin32Error());
        } catch (Exception error) {
            if (started) listenerError = error;
            else startupError = error;
            ready.Set();
        } finally {
            foreach (IntPtr hook in hooks) UnhookWinEvent(hook);
        }
    }

    private void Record(IntPtr hook, uint evt, IntPtr window, int objectId, int childId, uint thread, uint eventTick) {
        try {
            if (window == IntPtr.Zero || objectId != 0 || childId != 0) return;
            var title = new StringBuilder(this.title.Length + 2);
            GetWindowText(window, title, title.Capacity);
            if (!String.Equals(title.ToString(), this.title, StringComparison.Ordinal)) return;
            uint process;
            GetWindowThreadProcessId(window, out process);
            lock (observations) {
                if (observations.Count == 32) { Overflow = true; return; }
                observations.Add(new Observation { Event = evt, EventTick = eventTick, ReceivedTick = GetTickCount(), Window = window.ToInt64(), Process = process, Visible = IsWindowVisible(window) });
            }
        } catch (Exception error) {
            lock (observations) CallbackError = error.GetType().Name;
        }
    }

    public Observation[] Snapshot() { lock (observations) return observations.ToArray(); }
    public void Dispose() {
        if (worker.IsAlive) {
            if (!PostThreadMessage(workerId, 0x0012, UIntPtr.Zero, IntPtr.Zero)) {
                int error = Marshal.GetLastWin32Error();
                if (!worker.Join(0)) throw new Win32Exception(error);
            }
            if (!worker.Join(TimeSpan.FromSeconds(5))) throw new TimeoutException("Window event listener did not stop");
        }
    }
}
'@

function Set-CoworkFolderEventEvidence {
    param($Observer, [Collections.IDictionary]$Report)
    try { $Observer.Dispose() }
    catch { $Report.folderEventStopError = $_.Exception.GetType().Name }
    try {
        $Report.folderEvents = @($Observer.Snapshot())
        $Report.folderEventsOverflow = $Observer.Overflow
        $Report.folderEventListenerError = $Observer.Error
        $Report.folderEventListenerErrorCode = $Observer.ErrorCode
        $Report.folderEventCallbackError = $Observer.CallbackError
    } catch { $Report.folderEventReadError = $_.Exception.GetType().Name }
}
