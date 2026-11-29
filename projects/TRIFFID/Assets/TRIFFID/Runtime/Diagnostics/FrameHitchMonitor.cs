using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text;
using System.Threading;
using UnityEngine;
using Debug = UnityEngine.Debug;

// Finds what makes a frame slow. Suspect operations are wrapped in a probe:
//
//   using (FrameHitchMonitor.Measure("JsonSpawner.SpawnFromJson")) { ... }
//
// Each probe costs two timestamps. When a frame takes longer than
// ThresholdMs, one line is logged with the frame time, the time covered by
// probes, garbage collections in that frame and every probe that ran in it:
//
//   [TRIFFID][FrameHitch] Frame 5321 took 846.2 ms: probes 790.4 ms, other 55.8 ms, GC 1
//     JsonSpawner.SpawnFromJson        1x  790.4 ms
//       SurfaceQuery                  42x  612.0 ms (max 31.2)
//         SurfaceQuery.EnableCollider 42x  540.1 ms (max 28.0)
//
// Indentation shows nesting. "other" is time no probe covered: rendering, GC,
// asset loading or scripts without a probe. A large "other" with no probes
// therefore points away from the probed code.
//
// Only main-thread work is recorded; probes on worker threads do nothing.
// Find the lines with: adb logcat -s Unity | grep FrameHitch (Quest), or in
// the Player.log / Editor console.
[DefaultExecutionOrder(-32000)]
public sealed class FrameHitchMonitor : MonoBehaviour
{
    // Switch at runtime if needed; the probes become free when off.
    public static bool Enabled = true;
    // A frame at least this long is logged.
    public static float ThresholdMs = 100f;
    // The first frames after start, and the frame after a pause or focus
    // change, are long by nature and are not logged.
    public static float IgnoreFirstSeconds = 8f;

    private const string Source = "FrameHitch";

    private struct Entry
    {
        public string name;
        public int depth;
        public double ms;
    }

    private static readonly List<Entry> entries = new List<Entry>(64);
    private static int depth;
    private static int mainThreadId = -1;
    private static FrameHitchMonitor instance;

    private int gcCountAtFrameStart;
    private bool skipNextFrame = true;
    private int hitchCount;

    // The entry is reserved when the probe starts, so the list stays in call
    // order with parents before their children; the time is filled in at the end.
    public readonly struct Probe : IDisposable
    {
        private readonly string name;
        private readonly long started;
        private readonly int probeDepth;
        private readonly int slot;

        internal Probe(string name)
        {
            this.name = name;
            probeDepth = depth++;
            slot = entries.Count;
            entries.Add(new Entry { name = name, depth = probeDepth, ms = 0d });
            started = Stopwatch.GetTimestamp();
        }

        public void Dispose()
        {
            if (name == null)
                return;

            double ms = (Stopwatch.GetTimestamp() - started) * 1000d / Stopwatch.Frequency;
            depth = probeDepth;

            // The list is cleared once per frame; ignore a slot from before that.
            if (slot < entries.Count && ReferenceEquals(entries[slot].name, name))
            {
                Entry entry = entries[slot];
                entry.ms = ms;
                entries[slot] = entry;
            }
        }
    }

    // A probe that ends when disposed. Does nothing off the main thread or
    // while the monitor is switched off.
    public static Probe Measure(string name)
    {
        if (!Enabled || instance == null || Thread.CurrentThread.ManagedThreadId != mainThreadId)
            return default;
        return new Probe(name);
    }

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.SubsystemRegistration)]
    private static void ResetStatics()
    {
        entries.Clear();
        depth = 0;
        instance = null;
        mainThreadId = Thread.CurrentThread.ManagedThreadId;
    }

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.BeforeSceneLoad)]
    private static void Install()
    {
        if (instance != null)
            return;

        GameObject host = new GameObject("Frame Hitch Monitor");
        DontDestroyOnLoad(host);
        host.AddComponent<FrameHitchMonitor>();
    }

    private void Awake()
    {
        if (instance != null && instance != this)
        {
            Destroy(gameObject);
            return;
        }

        instance = this;
        mainThreadId = Thread.CurrentThread.ManagedThreadId;
        gcCountAtFrameStart = GC.CollectionCount(0);
    }

    private void OnDestroy()
    {
        if (instance == this)
            instance = null;
    }

    private void OnApplicationPause(bool paused) { skipNextFrame = true; }
    private void OnApplicationFocus(bool focused) { skipNextFrame = true; }

    // Runs first in every frame. unscaledDeltaTime is then the length of the
    // previous frame, and the entries are what ran during it.
    private void Update()
    {
        float frameMs = Time.unscaledDeltaTime * 1000f;
        int gcCount = GC.CollectionCount(0);
        int collections = gcCount - gcCountAtFrameStart;
        gcCountAtFrameStart = gcCount;

        bool report = Enabled && !skipNextFrame && frameMs >= ThresholdMs &&
            Time.realtimeSinceStartup >= IgnoreFirstSeconds;
        skipNextFrame = false;

        if (report)
            Report(frameMs, collections);

        entries.Clear();
        depth = 0;
    }

    private void Report(float frameMs, int collections)
    {
        hitchCount++;

        // Same name at the same depth is summed; order of first appearance is kept.
        var groups = new List<(string name, int depth, int count, double total, double max)>();
        var index = new Dictionary<string, int>();
        double covered = 0d;

        foreach (Entry entry in entries)
        {
            if (entry.depth == 0)
                covered += entry.ms;

            string key = entry.depth + "|" + entry.name;
            int at;
            if (index.TryGetValue(key, out at))
            {
                var g = groups[at];
                groups[at] = (g.name, g.depth, g.count + 1, g.total + entry.ms, Math.Max(g.max, entry.ms));
            }
            else
            {
                index[key] = groups.Count;
                groups.Add((entry.name, entry.depth, 1, entry.ms, entry.ms));
            }
        }

        StringBuilder text = new StringBuilder();
        text.Append("Frame ").Append(Time.frameCount - 1).Append(" took ").Append(frameMs.ToString("F1")).Append(" ms: probes ")
            .Append(covered.ToString("F1")).Append(" ms, other ").Append(Math.Max(0d, frameMs - covered).ToString("F1"))
            .Append(" ms, GC ").Append(collections).Append(" (hitch #").Append(hitchCount).Append(')');

        if (groups.Count == 0)
            text.Append("\n  no probe ran in this frame");

        foreach (var g in groups)
        {
            text.Append("\n  ").Append(' ', g.depth * 2).Append(g.name.PadRight(Math.Max(1, 36 - g.depth * 2)))
                .Append(' ').Append(g.count.ToString().PadLeft(3)).Append("x ")
                .Append(g.total.ToString("F1").PadLeft(8)).Append(" ms");
            if (g.count > 1)
                text.Append(" (max ").Append(g.max.ToString("F1")).Append(')');
        }

        TriffidLog.Warning(Source, text.ToString(), this);
    }
}
