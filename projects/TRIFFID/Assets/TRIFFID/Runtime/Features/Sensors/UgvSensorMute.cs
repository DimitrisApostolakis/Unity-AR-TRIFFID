using System;
using System.Collections.Generic;
using UnityEngine;

// Which UGV readings the user has muted. A muted reading still updates on the
// menu strip; it only stops producing alert cards and the new-alert glow.
// Muting is switched by pressing the reading on the menu strip.
//
// With UgvSensorSettings.rememberMutedReadings the set is stored on the
// device, so it survives a restart; otherwise each start begins unmuted.
public static class UgvSensorMute
{
    private const string PrefsKey = "TRIFFID.UgvSensors.Muted";
    private const char Separator = '|';

    public static event Action Changed;

    private static readonly HashSet<string> muted = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
    private static bool loaded;

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.SubsystemRegistration)]
    private static void ResetStatics()
    {
        Changed = null;
        muted.Clear();
        loaded = false;
    }

    public static bool IsMuted(string key)
    {
        Load();
        return !string.IsNullOrEmpty(key) && muted.Contains(key);
    }

    public static void Toggle(string key)
    {
        SetMuted(key, !IsMuted(key));
    }

    public static void SetMuted(string key, bool mute)
    {
        if (string.IsNullOrEmpty(key))
            return;

        Load();
        bool changed = mute ? muted.Add(key) : muted.Remove(key);
        if (!changed)
            return;

        Save();
        TriffidLog.Info("UgvSensorMute", (mute ? "Muted " : "Unmuted ") + key + " alerts.");

        Action handler = Changed;
        if (handler != null)
            handler();
    }

    private static void Load()
    {
        if (loaded)
            return;

        loaded = true;
        if (!UgvSensorSettings.Current.rememberMutedReadings)
            return;

        string stored = PlayerPrefs.GetString(PrefsKey, string.Empty);
        foreach (string key in stored.Split(new[] { Separator }, StringSplitOptions.RemoveEmptyEntries))
            muted.Add(key);
    }

    private static void Save()
    {
        if (!UgvSensorSettings.Current.rememberMutedReadings)
            return;

        PlayerPrefs.SetString(PrefsKey, string.Join(Separator.ToString(), muted));
        PlayerPrefs.Save();
    }
}
