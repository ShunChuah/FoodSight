// Context layers (land use, car parks, stations, bus stops) from the stakeholder's OpenStreetMap service.
// Settings in mapContext.json.
import config from "./mapContext.json" with { type: "json" };
import { contextImage } from "./mapSymbols.js";

export const CONTEXT = config;
export const CONTEXT_LAYERS = config.layers;
const ICON_SIZE = 18;

export function contextUrl(layer) {
  return `${config.service}/${layer.layer}`;
}

export function contextWhere(layer) {
  return `${config.field} IN (${layer.classes.map(({ value }) => `'${value}'`).join(", ")})`;
}

const rgba = (hex) => [1, 3, 5].map((start) => parseInt(hex.slice(start, start + 2), 16)).concat(255);

// A polygon with an icon keeps its fill and gets the icon at its centre.
function iconPolygon(url, color) {
  return { type: "cim", data: { type: "CIMSymbolReference", symbol: { type: "CIMPolygonSymbol", symbolLayers: [
    { type: "CIMPictureMarker", enable: true, url, size: ICON_SIZE,
      markerPlacement: { type: "CIMMarkerPlacementPolygonCenter", method: "OnPolygon", clipAtBoundary: false } },
    { type: "CIMSolidStroke", enable: true, width: 0.4, color: [255, 255, 255, 255] },
    { type: "CIMSolidFill", enable: true, color: rgba(color) },
  ] } } };
}

function contextSymbol(layer, { value, color }) {
  const icon = contextImage(layer.id, value, color);
  if (layer.geometry === "point") {
    return icon ? { type: "picture-marker", url: icon, width: ICON_SIZE, height: ICON_SIZE }
      : { type: "simple-marker", style: "square", size: 6, color, outline: { color: "white", width: 0.8 } };
  }
  return icon ? iconPolygon(icon, color) : { type: "simple-fill", color, outline: { color: "white", width: 0.4 } };
}

export function contextRenderer(layer) {
  return {
    type: "unique-value",
    field: config.field,
    uniqueValueInfos: layer.classes.map((item) => ({ value: item.value, label: item.label, symbol: contextSymbol(layer, item) })),
  };
}

export function contextLegend(layer) {
  const rows = layer.classes.map(({ value, label, color }) => ({ id: `${layer.id}:${value}`, color, area: layer.geometry !== "point",
    icon: contextImage(layer.id, value, color) ?? undefined, label }));
  return layer.classes.length > 1 ? [{ id: `${layer.id}:title`, heading: true, label: layer.title }, ...rows] : rows;
}

export function contextName(layer, attributes) {
  const name = attributes?.[config.name_field];
  if (typeof name === "string" && name.trim()) return name.trim();
  return layer.classes.find((item) => item.value === attributes?.[config.field])?.item ?? null;
}

// A layer starts on when the answer is about one of its kinds of place (mapContext.json "about").
const contextGroup = (layer, about = []) => ({ id: layer.id, label: layer.title,
  startsOff: !(layer.about ?? []).some((kind) => about.includes(kind)) });

export const CONTEXT_GROUPS = CONTEXT_LAYERS.map((layer) => contextGroup(layer));

export function contextGroups({ areas, places, about = [] }) {
  return CONTEXT_LAYERS.filter((layer) => areas || (places && layer.maps === "all")).map((layer) => contextGroup(layer, about));
}
