// Context layers on area maps (land use, car parks, stations, bus stops) from the stakeholder's OpenStreetMap service.
// Settings in mapContext.json.
import config from "./mapContext.json" with { type: "json" };

export const CONTEXT = config;
export const CONTEXT_LAYERS = config.layers;

export function contextUrl(layer) {
  return `${config.service}/${layer.layer}`;
}

export function contextWhere(layer) {
  return `${config.field} IN (${layer.classes.map(({ value }) => `'${value}'`).join(", ")})`;
}

function contextSymbol(layer, color) {
  return layer.geometry === "point"
    ? { type: "simple-marker", style: "square", size: 6, color, outline: { color: "white", width: 0.8 } }
    : { type: "simple-fill", color, outline: { color: "white", width: 0.4 } };
}

export function contextRenderer(layer) {
  return {
    type: "unique-value",
    field: config.field,
    uniqueValueInfos: layer.classes.map(({ value, label, color }) => ({ value, label, symbol: contextSymbol(layer, color) })),
  };
}

export function contextLegend(layer) {
  const rows = layer.classes.map(({ value, label, color }) => ({ id: `${layer.id}:${value}`, color, area: layer.geometry !== "point", label }));
  return layer.classes.length > 1 ? [{ id: `${layer.id}:title`, heading: true, label: layer.title }, ...rows] : rows;
}

export const CONTEXT_GROUPS = CONTEXT_LAYERS.map((layer) => ({ id: layer.id, label: layer.title, startsOff: true }));
