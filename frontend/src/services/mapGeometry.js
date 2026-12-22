export function pointFeatures(mapData) {
  return (mapData?.feature_collection?.features ?? []).filter((feature) => {
    const coordinates = feature.geometry?.coordinates;
    return feature.geometry?.type === "Point" && Array.isArray(coordinates)
      && coordinates.length >= 2 && Number.isFinite(coordinates[0]) && Number.isFinite(coordinates[1])
      && Math.abs(coordinates[0]) <= 180 && Math.abs(coordinates[1]) <= 90;
  });
}

export function zoomView(view, step) {
  return view?.goTo({ zoom: view.zoom + step }).catch(() => {});
}

// Where "Show my location" centres the map: closer for a precise fix, never further out than the current view.
export function locationView(coords, zoom) {
  return {
    longitude: coords.longitude, latitude: coords.latitude,
    zoom: Math.max(zoom, coords.accuracy > 500 ? 14 : 16), showAccuracy: coords.accuracy > 20,
  };
}

export function locationError(reason) {
  return reason?.code === 1
    ? "Location is blocked. Allow it from the icon at the left of the address bar, then try again."
    : "I couldn't find your location. Check that location is turned on, then try again.";
}

export function featurePosition(feature) {
  return [feature.geometry.coordinates[1], feature.geometry.coordinates[0]];
}

export function safeWebsite(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}
