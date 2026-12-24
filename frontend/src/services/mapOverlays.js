import { contextGroups } from "./mapContext.js";
import { pointFeatures } from "./mapGeometry.js";

const GEOMETRY_TYPES = { area: ["Polygon", "MultiPolygon"], radius: ["Point"], clusters: ["MultiPoint"] };

export const OVERLAY_GROUPS = [
  { id: "areas", kind: "area", label: "Area boundaries" },
  { id: "radius", kind: "radius", label: "Search radius" },
  { id: "clusters", kind: "clusters", label: "Food hotspots" },
];

// Every area on a map takes the app's orange; the areas an answer only suggests are dashed or dotted.
export const AREA_COLOR = "#ff6129";
export const RADIUS_COLOR = "#2563eb";
// The user's own position is blue. Every other circle takes its own colour, the places searched around first (green)
// and then the landmarks the places are near, so no two are confused.
export const PLACE_COLOR = "#15803d";
export const PLACE_COLORS = [PLACE_COLOR, "#7e22ce", "#a16207", "#991b1b", "#c026d3", "#65a30d"];

function placeCircles(overlays) {
  const circles = overlays.filter((item) => item.kind === "radius" && item.id !== "radius:user");
  return [...circles.filter((item) => !item.properties?.reference), ...circles.filter((item) => item.properties?.reference)];
}

export function radiusColor(overlay, overlays = []) {
  if (overlay.id === "radius:user") return RADIUS_COLOR;
  const index = placeCircles(overlays).findIndex((item) => item.id === overlay.id);
  return PLACE_COLORS[Math.max(index, 0) % PLACE_COLORS.length];
}

// Food hotspots use the classic heat ramp: blue (few places) to red (packed). The legend swatch shows the same ramp.
export const CLUSTER_STOPS = [{ ratio: 0, color: "rgba(37, 99, 235, 0)" }, { ratio: 0.15, color: "rgba(37, 99, 235, 0.55)" },
  { ratio: 0.4, color: "rgba(34, 197, 94, 0.65)" }, { ratio: 0.7, color: "rgba(250, 204, 21, 0.75)" }, { ratio: 1, color: "rgba(220, 38, 38, 0.85)" }];
const CLUSTER_COLOR = "linear-gradient(90deg, #2563eb, #22c55e, #facc15, #dc2626)";

const FACTS = {
  score: ["Opportunity score", (value) => `${value}/100`],
  restaurants: ["Restaurants", (value) => value.toLocaleString()],
  competitors: ["Direct competitors", (value) => value.toLocaleString()],
  competitor_share: ["Competitor share", (value) => `${value}%`],
  area_price: ["Average price", (value) => `RM${value}`],
  radius_m: ["Search radius", (value) => (value >= 1000 ? `${value / 1000} km` : `${value} m`)],
  places: ["Places", (value) => value.toLocaleString()],
  share_pct: ["Share of places", (value) => `${value}%`],
  verdict: ["Verdict", (value) => value],
  demand: ["Demand", (value) => value.charAt(0).toUpperCase() + value.slice(1)],
  residents: ["Residents", (value) => value.toLocaleString()],
  residents_per_restaurant: ["Residents per restaurant", (value) => value.toLocaleString()],
};

// Figures an answer ranks areas on; its areas are shaded by the first one they all carry, light (low) to dark (high).
const SHADED_FIGURES = ["residents_per_restaurant"];
const SHADE_ALPHA = [0.12, 0.68];
const [AREA_RED, AREA_GREEN, AREA_BLUE] = [1, 3, 5].map((start) => parseInt(AREA_COLOR.slice(start, start + 2), 16));

function areaShade(alpha) {
  return `rgba(${AREA_RED}, ${AREA_GREEN}, ${AREA_BLUE}, ${alpha})`;
}

export function areaShading(overlays) {
  const areas = overlays.filter((overlay) => overlay.kind === "area" && overlay.properties?.named);
  const field = SHADED_FIGURES.find((name) => areas.length > 1 && areas.every((overlay) => typeof overlay.properties[name] === "number"));
  if (!field) return null;
  const values = areas.map((overlay) => overlay.properties[field]);
  return { field, label: FACTS[field][0], low: Math.min(...values), high: Math.max(...values) };
}

export function areaShadeColor(overlay, shading) {
  const value = shading && overlay.properties?.[shading.field];
  if (typeof value !== "number") return null;
  const ratio = shading.high > shading.low ? (value - shading.low) / (shading.high - shading.low) : 0.5;
  return areaShade(+(SHADE_ALPHA[0] + ratio * (SHADE_ALPHA[1] - SHADE_ALPHA[0])).toFixed(3));
}
// The role ("Area Assessment", "Best Fit") is the answer's own label; the card shows the figures only.
const HIDDEN_FACTS = new Set(["role", "rank", "named", "alternative", "whole", "reference"]);

// Same as the app's dark surface (--color-surface-dark).
export const MARKED_OUTLINE = "#181818";

// Several studied areas are told apart by rank ("#1 PJU 5"); one asked area by its name alone.
export function siteLabel(overlay, overlays) {
  const name = overlay.label.replace(/\s*\(.*\)$/, "");
  const ranked = overlays.filter((item) => item.kind === "area" && item.properties?.named).length > 1;
  const rank = overlay.properties?.rank;
  return ranked && Number.isInteger(rank) ? `#${rank} ${name}` : name;
}

// The areas a tour visits; the all-of-PJ region is only the backdrop.
export function focusAreas(overlays) {
  return overlays.filter((overlay) => overlay.kind === "area" && !overlay.properties?.whole);
}

function validGeometry(overlay) {
  const types = GEOMETRY_TYPES[overlay?.kind];
  return Boolean(types?.includes(overlay.geometry?.type) && Array.isArray(overlay.geometry.coordinates));
}

export function mapOverlays(mapData) {
  return (Array.isArray(mapData?.overlays) ? mapData.overlays : [])
    .filter((overlay) => typeof overlay?.id === "string" && validGeometry(overlay));
}

export function overlayGroups(mapData) {
  const kinds = new Set(mapOverlays(mapData).map((overlay) => overlay.kind));
  const groups = OVERLAY_GROUPS.filter((group) => kinds.has(group.kind));
  return [...groups, ...contextGroups({ areas: kinds.has("area"), places: pointFeatures(mapData).length > 0,
    about: Array.isArray(mapData?.context) ? mapData.context : [] })];
}

function humanise(key) {
  const words = key.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function overlayFacts(properties = {}) {
  // A landmark's circle only reaches its farthest listed place; it is not a search radius.
  return Object.entries(properties)
    .filter(([key, value]) => !HIDDEN_FACTS.has(key) && !(properties.reference && key === "radius_m")
      && value !== null && value !== undefined && value !== "")
    .map(([key, value]) => {
      const [label, format] = FACTS[key] ?? [humanise(key), (item) => (typeof item === "number" ? item.toLocaleString() : String(item))];
      return [label, format(value)];
    });
}

export function legendEntries(mapData) {
  const entries = [];
  const overlays = mapOverlays(mapData);
  for (const overlay of overlays) {
    const { alternative, named } = overlay.properties ?? {};
    // The area name alone; its role and figures are on its card.
    if (overlay.kind === "area" && !alternative && !named) entries.push({ id: overlay.id, color: AREA_COLOR, label: overlay.label });
    if (overlay.kind === "radius") entries.push({ id: overlay.id, color: radiusColor(overlay, overlays), label: overlay.properties?.radius_m ? `${overlay.label} (${FACTS.radius_m[1](overlay.properties.radius_m)})` : overlay.label });
    if (overlay.kind === "clusters") entries.push({ id: overlay.id, color: CLUSTER_COLOR, label: overlay.label });
  }
  const shading = areaShading(overlays);
  if (shading) entries.push({ id: "areas:shade", area: true, color: `linear-gradient(90deg, ${areaShade(SHADE_ALPHA[0])}, ${areaShade(SHADE_ALPHA[1])})`,
    label: `${shading.label} (darker = more)` });
  // One row per kind of area the answer suggests ("Underserved areas"), each with its own line style.
  alternativeVerdicts(overlays).forEach((verdict, index) => entries.push({ id: `areas:alternatives:${index}`, color: AREA_COLOR,
    dashed: true, line: ALTERNATIVE_LINES[index % ALTERNATIVE_LINES.length], label: `${verdict} areas` }));
  return entries;
}

// The kinds of suggested area on a map, in the backend's order (best first); each kind keeps one line style.
const ALTERNATIVE_LINES = ["dash", "dot"];

function alternativeVerdicts(overlays) {
  return [...new Set(overlays.filter((overlay) => overlay.kind === "area" && overlay.properties?.alternative)
    .map((overlay) => overlay.properties.verdict).filter(Boolean))];
}

export function alternativeLine(overlay, overlays) {
  const index = Math.max(alternativeVerdicts(overlays).indexOf(overlay.properties?.verdict), 0);
  return ALTERNATIVE_LINES[index % ALTERNATIVE_LINES.length];
}

export function polygonRings(geometry) {
  return geometry.type === "MultiPolygon" ? geometry.coordinates.flat() : geometry.coordinates;
}
