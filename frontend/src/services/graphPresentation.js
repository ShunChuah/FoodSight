const DARK_TEXT = "#18181b";
const LIGHT_TEXT = "#ffffff";
export const NODE_TYPES = {
  Restaurant: { label: "Restaurant", color: "#ff6129", textColor: LIGHT_TEXT },
  Cuisine: { label: "Cuisine", color: "#8d4630", textColor: LIGHT_TEXT },
  Area: { label: "Area", color: "#253040", textColor: LIGHT_TEXT },
  City: { label: "City", color: "#9b8070", textColor: DARK_TEXT },
  Location: { label: "Location", color: "#2f6f6a", textColor: LIGHT_TEXT },
  PriceRange: { label: "Price range", color: "#f0a67a", textColor: DARK_TEXT },
  Rating: { label: "Rating", color: "#7a5c12", textColor: LIGHT_TEXT },
  BusinessProfile: { label: "Business profile", color: "#6d4c7d", textColor: LIGHT_TEXT },
  OperatingHours: { label: "Opening hours", color: "#2f6b3f", textColor: LIGHT_TEXT },
  Facility: { label: "Facility", color: "#5a6672", textColor: LIGHT_TEXT },
  Dish: { label: "Dish", color: "#43443c", textColor: LIGHT_TEXT },
  Cluster: { label: "Food hotspot", color: "#b42318", textColor: LIGHT_TEXT },
};
const FALLBACK_TYPE = { label: "Other", color: "#e4e3df", textColor: DARK_TEXT };

export const LABEL = { fontSize: 11, lineHeight: 13, maxLines: 3 };
const NODE_SIZES = { Restaurant: 96 };
const DEFAULT_NODE_SIZE = 80;
const TEXT_WIDTH_SHARE = 0.78;

export function nodeSize(label) {
  return NODE_SIZES[label] ?? DEFAULT_NODE_SIZE;
}

export function wrapLines(text, measure, maxWidth) {
  const lines = [];
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    word.split(/(?<=-)(?=.)/).forEach((part, index) => {
      const last = lines.at(-1);
      const joined = last === undefined ? part : `${last}${index > 0 ? "" : " "}${part}`;
      if (last !== undefined && measure(joined) <= maxWidth) lines[lines.length - 1] = joined;
      else lines.push(part);
    });
  }
  return lines.length ? lines : [""];
}

export function circleLabel(name, measure, size) {
  const maxWidth = size * TEXT_WIDTH_SHARE;
  const lines = wrapLines(name, measure, maxWidth);
  const kept = lines.slice(0, LABEL.maxLines);
  if (lines.length > kept.length) kept[kept.length - 1] += "…";
  return kept.map((line) => fitWidth(line, measure, maxWidth)).join("\n");
}

function fitWidth(line, measure, maxWidth) {
  if (measure(line) <= maxWidth) return line;
  let cut = line.replace(/…$/, "");
  while (cut.length > 1 && measure(`${cut}…`) > maxWidth) cut = cut.slice(0, -1);
  return `${cut.trimEnd()}…`;
}

function nodeType(label) {
  return NODE_TYPES[label] ?? FALLBACK_TYPE;
}

export function relationshipLabel(type) {
  return String(type || "related to").replaceAll("_", " ").toLowerCase();
}

const estimateWidth = (text) => String(text).length * LABEL.fontSize * 0.6;

const HUB_SPACING = 260;
const PETAL_DISTANCE = 110;
const SHARED_OFFSET = 25;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));

export function seedPositions(graphData) {
  const nodes = (graphData?.nodes ?? []).filter((node) => node?.id);
  const ids = new Set(nodes.map((node) => node.id));
  const edges = (graphData?.edges ?? []).filter((edge) => ids.has(edge.source) && ids.has(edge.target));
  const targets = new Set(edges.map((edge) => edge.target));
  const hubs = nodes.filter((node) => !targets.has(node.id));
  const neighbours = new Map(nodes.map((node) => [node.id, []]));
  for (const edge of edges) {
    neighbours.get(edge.source).push(edge.target);
    neighbours.get(edge.target).push(edge.source);
  }

  const positions = new Map();
  const ring = hubs.length > 1 ? (HUB_SPACING * hubs.length) / (2 * Math.PI) : 0;
  hubs.forEach((hub, index) => {
    const angle = (2 * Math.PI * index) / hubs.length - Math.PI / 2;
    positions.set(hub.id, { x: ring * Math.cos(angle), y: ring * Math.sin(angle) });
  });

  const petals = new Map();
  let unplaced = nodes.filter((node) => !positions.has(node.id));
  while (unplaced.length) {
    const ownersOf = new Map(unplaced.map((node) => [node.id, neighbours.get(node.id).filter((id) => positions.has(id))]));
    const nextRing = unplaced.some((node) => ownersOf.get(node.id).length)
      ? unplaced.filter((node) => ownersOf.get(node.id).length)
      : unplaced;
    for (const node of nextRing) {
      const owners = ownersOf.get(node.id);
      const centre = owners.length
        ? {
          x: owners.reduce((sum, id) => sum + positions.get(id).x, 0) / owners.length,
          y: owners.reduce((sum, id) => sum + positions.get(id).y, 0) / owners.length,
        }
        : { x: 0, y: 0 };
      const key = owners.join("|");
      const petal = petals.get(key) ?? 0;
      petals.set(key, petal + 1);
      const distance = owners.length === 1 ? PETAL_DISTANCE : SHARED_OFFSET * (1 + petal);
      positions.set(node.id, {
        x: centre.x + distance * Math.cos(petal * GOLDEN_ANGLE),
        y: centre.y + distance * Math.sin(petal * GOLDEN_ANGLE),
      });
    }
    unplaced = unplaced.filter((node) => !positions.has(node.id));
  }
  return positions;
}

// Pushes overlapping circles apart; `fixed` ones stay put.
export function spreadOverlaps(points, { gap = 6, rounds = 80, fixed = new Set() } = {}) {
  const placed = points.map((point) => ({ ...point }));
  for (let round = 0; round < rounds; round += 1) {
    let moved = false;
    for (let i = 0; i < placed.length; i += 1) {
      for (let j = i + 1; j < placed.length; j += 1) {
        const a = placed[i];
        const b = placed[j];
        const [aFixed, bFixed] = [fixed.has(a.id), fixed.has(b.id)];
        if (aFixed && bFixed) continue;
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let distance = Math.hypot(dx, dy);
        const overlap = a.r + b.r + gap - distance;
        if (overlap <= 0) continue;
        if (distance === 0) {
          [dx, dy, distance] = [Math.cos(i + j), Math.sin(i + j), 1];
        }
        const aShare = aFixed ? 0 : bFixed ? 1 : 0.5;
        a.x -= (dx * overlap * aShare) / distance;
        a.y -= (dy * overlap * aShare) / distance;
        b.x += (dx * overlap * (1 - aShare)) / distance;
        b.y += (dy * overlap * (1 - aShare)) / distance;
        moved = true;
      }
    }
    if (!moved) break;
  }
  return new Map(placed.map(({ id, x, y }) => [id, { x, y }]));
}

export const PICK_MARK = "★";

function nodeData(node, measure) {
  const name = node.name || nodeType(node.label).label;
  const size = nodeSize(node.label);
  return {
    id: node.id,
    name,
    type: node.label,
    typeLabel: nodeType(node.label).label,
    color: nodeType(node.label).color,
    textColor: nodeType(node.label).textColor,
    properties: node.properties ?? {},
    details: node.details ?? [],
    matched: Boolean(node.matched),
    pick: Boolean(node.pick),
    size,
    label: circleLabel(node.pick ? `${PICK_MARK} ${name}` : name, measure, size),
  };
}

export function graphLegend(graphData, opened = []) {
  const nodes = [...(graphData?.nodes ?? []), ...opened];
  const labels = [...new Set(nodes.map((node) => node.label))];
  return {
    types: labels.map((label) => ({ label: nodeType(label).label, color: nodeType(label).color })),
    matched: nodes.some((node) => node.matched),
    picks: nodes.some((node) => node.pick),
  };
}

const DETAIL_DISTANCE = 130;
const RING_STEP = DEFAULT_NODE_SIZE + 12;

// Details in rings around the restaurant, without overlap.
function ringPositions(count, centre) {
  const positions = [];
  for (let ring = 0; positions.length < count; ring += 1) {
    const radius = DETAIL_DISTANCE + ring * RING_STEP;
    const fits = Math.max(1, Math.floor((2 * Math.PI * radius) / RING_STEP));
    const here = Math.min(fits, count - positions.length);
    for (let index = 0; index < here; index += 1) {
      const angle = (2 * Math.PI * index) / here - Math.PI / 2 + ring * 0.3;
      positions.push({ x: centre.x + radius * Math.cos(angle), y: centre.y + radius * Math.sin(angle) });
    }
  }
  return positions;
}

// Link names show on hover, not on the line.
export function detailElements(parent, centre, measure = estimateWidth) {
  const details = parent?.details ?? [];
  const positions = ringPositions(details.length, centre);
  return details.flatMap((detail, index) => [
    {
      group: "nodes",
      classes: "is-detail",
      position: positions[index],
      data: { ...nodeData(detail, measure), link: relationshipLabel(detail.type) },
    },
    {
      group: "edges",
      classes: "is-detail",
      data: { id: `detail-${parent.id}-${detail.id}`, source: parent.id, target: detail.id, label: "" },
    },
  ]);
}

// Pushes nearby nodes out of the way of an opened restaurant's details.
export function makeRoom(points, parentId, detailIds) {
  const fixed = new Set([parentId, ...detailIds]);
  const centre = points.find((point) => point.id === parentId);
  const reach = points.filter((point) => detailIds.includes(point.id))
    .map((point) => Math.hypot(point.x - centre.x, point.y - centre.y) + point.r);
  const ring = Math.max(DETAIL_DISTANCE + DEFAULT_NODE_SIZE / 2, ...reach);
  const pushed = points.map((point) => {
    if (fixed.has(point.id)) return point;
    const [dx, dy] = [point.x - centre.x, point.y - centre.y];
    const distance = Math.hypot(dx, dy);
    const clear = ring + point.r;
    if (distance >= clear) return point;
    const [ux, uy] = distance ? [dx / distance, dy / distance] : [1, 0];
    return { ...point, x: centre.x + ux * clear, y: centre.y + uy * clear };
  });
  return spreadOverlaps(pushed, { fixed });
}

// Edges to unknown nodes are dropped (Cytoscape throws on them).
export function toCytoscapeElements(graphData, measure = estimateWidth) {
  const nodes = (graphData?.nodes ?? []).filter((node) => node?.id);
  const ids = new Set(nodes.map((node) => node.id));
  const edges = (graphData?.edges ?? []).filter((edge) => ids.has(edge.source) && ids.has(edge.target));
  const positions = seedPositions({ nodes, edges });
  return [
    ...nodes.map((node) => ({ group: "nodes", position: { ...positions.get(node.id) }, data: nodeData(node, measure) })),
    ...edges.map((edge, index) => ({
      group: "edges",
      data: { id: `edge-${index}`, source: edge.source, target: edge.target, label: relationshipLabel(edge.type) },
    })),
  ];
}
