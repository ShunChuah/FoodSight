// Builds src/services/mapSymbols.json: one OpenStreetMap Carto icon per venue type, and the context layers' icons.
// Usage: node scripts/build_map_symbols.mjs <Smart_Cartography_Symbol_Repository folder>
// Run the repository's tools/sync_assets.py first so the icons are downloaded.
//
// - Venue types and their OpenStreetMap tags come from categories.json (restaurant.amenity_type).
// - The repository's own matcher picks each icon from those tags; nothing is matched by hand.
// - Venue types named in the alcohol policy get no icon, so drinking places are never promoted.
// - Each icon's checksum is checked against the repository, and its licence is read from its wiki page.
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const knowledge = join(here, "../../backend/app/knowledge_graph");
const output = join(here, "../src/services/mapSymbols.json");
const WIKI_API = "https://wiki.openstreetmap.org/w/api.php";
// Wiki templates that put a file under CC0 (OSM Carto icon applies CC0 itself).
const CC0_TEMPLATES = ["{{OSM Carto icon}}", "{{CC0}}"];

const repoDir = process.argv[2];
if (!repoDir) throw new Error("Give the Smart_Cartography_Symbol_Repository folder.");
const readJson = (path) => JSON.parse(readFileSync(path, "utf8"));
const find = (node, key) => (node && typeof node === "object"
  ? node[key] ?? Object.values(node).map((child) => find(child, key)).find(Boolean) : undefined);

const { matchSymbols } = await import(pathToFileURL(join(repoDir, "src/symbol-intelligence.mjs")).href);
const repository = readJson(join(repoDir, "data/symbol_repository.resolved.json"));
const venues = find(readJson(join(knowledge, "categories.json")), "restaurant.amenity_type").values;
const alcohol = new Set(find(readJson(join(knowledge, "query_assumptions.json")), "alcohol").terms);

// The icon's drawing only: the XML header, metadata and the hidden 'canvas' frame are dropped.
function glyph(svg) {
  const size = (name) => /^\d+(\.\d+)?$/.exec(new RegExp(`\\s${name}="([^"]+)"`).exec(/<svg[^>]*>/.exec(svg)?.[0] ?? "")?.[1])?.[0];
  const viewBox = /viewBox="([^"]+)"/.exec(svg)?.[1] ?? (size("width") && size("height") ? `0 0 ${size("width")} ${size("height")}` : undefined);
  const inner = /<svg[^>]*>([\s\S]*)<\/svg>/.exec(svg)?.[1];
  if (!viewBox || !inner) throw new Error("Unreadable SVG");
  const body = inner.replace(/<metadata[\s\S]*?<\/metadata>/g, "").replace(/<defs[^>]*\/>|<defs[\s\S]*?<\/defs>/g, "")
    .replace(/<rect[^>]*id="canvas"[^>]*\/>/g, "").replace(/\s+/g, " ").trim();
  return { viewBox, body };
}

async function licence(fileTitle) {
  const query = new URLSearchParams({ action: "query", prop: "revisions", rvprop: "content", rvslots: "main", format: "json", titles: fileTitle });
  const reply = await fetch(`${WIKI_API}?${query}`, { headers: { "User-Agent": "FoodSightMapSymbols/1.0" } });
  if (!reply.ok) throw new Error(`Licence check failed for ${fileTitle}: HTTP ${reply.status}`);
  const page = Object.values((await reply.json()).query.pages)[0];
  const text = page.revisions?.[0]?.slots?.main?.["*"] ?? "";
  if (!CC0_TEMPLATES.some((template) => text.includes(template))) throw new Error(`${fileTitle} is not marked CC0; review it by hand.`);
  return "CC0-1.0";
}

// The first tag the matcher resolves to an SVG icon wins, in the order given.
async function osmIcon(tags) {
  const match = tags.map((tag) => ({ ...matchSymbols(repository, Object.fromEntries([tag.split("=")])), tag }))
    .find((result) => result.selected && assetOf(result.selected).local_path.endsWith(".svg"));
  if (!match) return null;
  const asset = assetOf(match.selected);
  if (!asset.bundled) throw new Error(`${asset.id} is not downloaded; run tools/sync_assets.py.`);
  const svg = readFileSync(join(repoDir, asset.local_path));
  if (createHash("sha256").update(svg).digest("hex") !== asset.content_sha256) throw new Error(`${asset.id} does not match its checksum.`);
  return {
    symbol_id: match.selected, osm_tag: match.tag, ...glyph(svg.toString("utf8")),
    source: { file: asset.wiki_filename_source, page: asset.file_page_url, licence: await licence(asset.wiki_title_normalized), sha256: asset.content_sha256 },
  };
}

function assetOf(symbolId) {
  const symbol = repository.symbols.find((item) => item.id === symbolId);
  return repository.assets.find((item) => item.id === symbol.asset_ids[0]);
}

// Lucide icons are outlines, so they are drawn as strokes.
async function lucideIcon(name) {
  const { __iconData } = await import(pathToFileURL(join(here, `../node_modules/lucide-react/dist/esm/icons/${name}.mjs`)).href);
  const shapes = __iconData.node.map(([tag, attributes]) => `<${tag} ${Object.entries(attributes)
    .filter(([key]) => key !== "key").map(([key, value]) => `${key}="${value}"`).join(" ")}/>`).join("");
  return {
    symbol_id: `lucide:${name}`, viewBox: "0 0 24 24",
    body: `<g fill="none" stroke="#000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${shapes}</g>`,
    source: { package: "lucide-react", icon: name, licence: "ISC" },
  };
}

const symbols = {};
const skipped = {};
for (const [venue, { osm }] of Object.entries(venues)) {
  if (alcohol.has(venue)) { skipped[venue] = "alcohol policy"; continue; }
  const icon = await osmIcon(osm);
  if (!icon) { skipped[venue] = "no OSM Carto icon for its tags"; continue; }
  symbols[venue] = { label: venue.charAt(0).toUpperCase() + venue.slice(1).replace(/_/g, " "), ...icon };
}

const context = {};
for (const layer of readJson(join(here, "../src/services/mapContext.json")).layers) {
  for (const { value, label, icon } of layer.classes) {
    if (!icon) continue;
    const found = icon.osm ? await osmIcon([icon.osm]) : await lucideIcon(icon.lucide);
    if (!found) throw new Error(`No icon for ${layer.id}:${value} (${JSON.stringify(icon)}).`);
    context[`${layer.id}:${value}`] = { label, ...found };
  }
}

writeFileSync(output, `${JSON.stringify({
  generated_by: "scripts/build_map_symbols.mjs",
  repository: { id: repository.repository_id, source: repository.sources?.[0]?.url ?? null, revision: repository.sources?.[0]?.revision_id ?? null },
  credit: "Map icons: OpenStreetMap Carto (CC0), Lucide (ISC)", symbols, skipped, context,
}, null, 2)}\n`);
console.log(`${Object.keys(symbols).length} venue types and ${Object.keys(context).length} context classes with icons; skipped:`, skipped);
