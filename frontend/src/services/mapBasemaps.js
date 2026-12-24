// With an ArcGIS API key the map uses the Navigation basemap styles (Google-like streets, parks and stations); without
// one, Esri's keyless raster services give a plain grey and satellite look.
const TILES = "https://services.arcgisonline.com/ArcGIS/rest/services/";
const KEYLESS = {
  light: { base: ["Canvas/World_Light_Gray_Base"], reference: ["Canvas/World_Light_Gray_Reference"] },
  dark: { base: ["Canvas/World_Dark_Gray_Base"], reference: ["Canvas/World_Dark_Gray_Reference"] },
  satellite: { base: ["World_Imagery"], reference: ["Reference/World_Boundaries_and_Places"] },
};
const STYLES = { light: "arcgis/navigation", dark: "arcgis/navigation-night", satellite: "arcgis/imagery/standard" };

export function basemapSpec(basemap, darkMode, apiKey) {
  const look = basemap === "satellite" ? "satellite" : darkMode ? "dark" : "light";
  if (apiKey) return { id: look, style: STYLES[look] };
  const { base, reference } = KEYLESS[look];
  return { id: look, tiles: base.map((name) => `${TILES}${name}/MapServer`), references: reference.map((name) => `${TILES}${name}/MapServer`) };
}
