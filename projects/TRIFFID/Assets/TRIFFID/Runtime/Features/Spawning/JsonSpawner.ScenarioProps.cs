using System;
using System.Collections.Generic;
using UnityEngine;

[Serializable]
public class ScenarioObjectEntry
{
    [Tooltip("GeoJSON class that switches the object on, e.g. scene_fire.")]
    public string name;
    [Tooltip("Object placed by hand in the scene (under Map Origin), inactive by default.")]
    public Transform target;
}

// Scenery the server switches on and off, for example the fire and debris of
// the user study. The objects are placed by hand in the scene; a feature whose
// class names one of them shows it, and that feature is not drawn as a POI.
public partial class JsonSpawner
{
    // Makes each scenario object a child of the map (Gaussian Renderer), keeping
    // the pose it was given in the editor, so it moves with the reconstruction
    // when the map is rotated, moved or scaled.
    private void AttachScenarioObjectsToMap()
    {
        Transform map = mapTransform != null ? mapTransform : transform;
        if (scenarioObjects == null)
            return;

        foreach (ScenarioObjectEntry entry in scenarioObjects)
        {
            if (entry == null || entry.target == null || entry.target.parent == map)
                continue;
            entry.target.SetParent(map, true);
            TriffidLog.Info("JsonSpawner", $"Scenario object '{entry.name}' attached to {map.name}.");
        }
    }

    private bool IsScenarioObjectFeature(Feature feature)
    {
        string className = feature?.properties?.className;
        if (string.IsNullOrWhiteSpace(className) || scenarioObjects == null)
            return false;

        foreach (ScenarioObjectEntry entry in scenarioObjects)
            if (entry != null && !string.IsNullOrWhiteSpace(entry.name) &&
                string.Equals(entry.name.Trim(), className.Trim(), StringComparison.OrdinalIgnoreCase))
                return true;

        return false;
    }

    private void ApplyScenarioObjects(IEnumerable<Feature> features)
    {
        if (scenarioObjects == null || scenarioObjects.Count == 0)
            return;

        HashSet<string> present = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (features != null)
            foreach (Feature feature in features)
            {
                string className = feature?.properties?.className;
                if (!string.IsNullOrWhiteSpace(className))
                    present.Add(className.Trim());
            }

        foreach (ScenarioObjectEntry entry in scenarioObjects)
        {
            if (entry == null || entry.target == null || string.IsNullOrWhiteSpace(entry.name))
                continue;

            bool show = present.Contains(entry.name.Trim());
            if (entry.target.gameObject.activeSelf != show)
            {
                entry.target.gameObject.SetActive(show);
                TriffidLog.Info("JsonSpawner", $"Scenario object '{entry.name}' {(show ? "shown" : "hidden")}.");
            }
        }
    }
}
