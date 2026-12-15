// Map marker icons: OpenStreetMap Carto glyphs per venue type, built by scripts/build_map_symbols.mjs.
import manifest from "./mapSymbols.json" with { type: "json" };

export const SYMBOL_CREDIT = manifest.credit;
// Places whose venue type has no icon of its own use the restaurant icon.
export const DEFAULT_KEY = manifest.symbols.restaurant.symbol_id;
const OTHER_LABEL = "Other food places";

function ownKey(place) {
  return manifest.symbols[place?.venue_type]?.symbol_id;
}

export function symbolKey(place) {
  return ownKey(place) ?? DEFAULT_KEY;
}

function symbolsById() {
  const byId = new Map();
  for (const entry of Object.values(manifest.symbols)) {
    const known = byId.get(entry.symbol_id);
    byId.set(entry.symbol_id, known ? { ...known, label: `${known.label} / ${entry.label}` } : entry);
  }
  return byId;
}
const SYMBOLS = symbolsById();

// A round marker: the glyph in white on a coloured disc with a white rim.
export function markerImage(key, color) {
  return disc(SYMBOLS.get(key), color);
}

export function contextImage(layerId, value, color) {
  return disc(manifest.context?.[`${layerId}:${value}`], color);
}

function disc(entry, color) {
  if (!entry) return null;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">`
    + `<defs><filter id="w"><feFlood flood-color="#fff"/><feComposite in2="SourceAlpha" operator="in"/></filter></defs>`
    + `<circle cx="32" cy="32" r="29" fill="${color}" stroke="#fff" stroke-width="4"/>`
    + `<g filter="url(#w)"><svg x="15" y="15" width="34" height="34" viewBox="${entry.viewBox}">${entry.body}</svg></g></svg>`;
  return `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(svg)}`;
}

// One legend row per icon shown, in the order the places first use it; places without an icon join the restaurant row.
export function symbolLegend(places) {
  const keys = [...new Set(places.map(symbolKey))];
  const others = places.some((place) => !ownKey(place));
  const ownsDefault = places.some((place) => ownKey(place) === DEFAULT_KEY);
  return keys.map((key) => {
    if (key !== DEFAULT_KEY || !others) return { key, label: SYMBOLS.get(key).label };
    return { key, label: ownsDefault ? `${SYMBOLS.get(key).label} / ${OTHER_LABEL}` : OTHER_LABEL };
  });
}
