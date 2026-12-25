import { focusAreas, mapOverlays } from "./mapOverlays.js";
import { distanceLabel, mapPlaces, placeKind, priceLabel } from "./mapPlaces.js";

// Cinematic AI: a guided map tour built only from the answer's map data, so it costs no model calls.
// Each scene says where the map goes (focus), what it shows (title and caption), what the voice explains
// (narration) and whether the markers show yet.
export const MAX_TOUR_PLACES = 5;
export const SCENE_MS = 4200;

function radiusText(metres) {
  return metres >= 1000 ? `${Number((metres / 1000).toFixed(1))} km` : `${Math.round(metres)} m`;
}

function count(number, word) {
  return `${number} ${word}${number === 1 ? "" : "s"}`;
}

function placeCaption(place, where) {
  const parts = where ? [`in ${where}`] : [];
  if (typeof place.average_rating === "number") {
    parts.push(typeof place.review_count === "number" && place.review_count > 0
      ? `rated ${place.average_rating} from ${place.review_count.toLocaleString()} reviews`
      : `rated ${place.average_rating}`);
  }
  const price = priceLabel(place);
  if (price) parts.push(price);
  const distance = distanceLabel(place.distance_m);
  if (distance) parts.push(distance);
  const text = parts.join(", ");
  return text ? `${text.charAt(0).toUpperCase()}${text.slice(1)}.` : "One of the places that matched your question.";
}

function areaCaption(area) {
  const { role, score, restaurants, competitors, places, share_pct: share } = area.properties ?? {};
  const parts = [];
  if (role) parts.push(role);
  if (typeof score === "number") parts.push(`opportunity score ${score}/100`);
  if (typeof restaurants === "number") parts.push(count(restaurants, "restaurant"));
  if (typeof competitors === "number") parts.push(count(competitors, "direct competitor"));
  if (typeof places === "number") parts.push(`${places} matching${typeof share === "number" ? ` (${share}%)` : ""}`);
  const text = parts.join(", ");
  return text ? `${text.charAt(0).toUpperCase()}${text.slice(1)}.` : `I looked at places in ${area.label}.`;
}

// Spoken words: "3 kilometres" and "15 ringgit" read better aloud than "3 km" and "RM15".
function spokenRadius(metres) {
  if (metres >= 1000) {
    const km = Number((metres / 1000).toFixed(1));
    return `${km} kilometre${km === 1 ? "" : "s"}`;
  }
  return `${Math.round(metres)} metres`;
}

function spokenList(items) {
  return items.length > 1 ? `${items.slice(0, -1).join(", ")} and ${items.at(-1)}` : items[0] ?? "";
}

function spokenPrice(place) {
  if (typeof place.average_price === "number") return `costs about ${Math.round(place.average_price)} ringgit per person`;
  if (place.min_price != null && place.max_price != null) return `costs ${place.min_price} to ${place.max_price} ringgit per person`;
  return null;
}

const VENUE_WORDS = /\b(cafe|café|bakery|bar|restaurant|shop|stall|kopitiam|bistro|pub|food court|hawker)\b/i;

function spokenKind(kind) {
  const words = VENUE_WORDS.test(kind) ? kind.toLowerCase() : `${kind} place`;
  return `${/^[aeiou]/i.test(words) ? "an" : "a"} ${words}`;
}

function placeNarration(place, kind, top, where) {
  const name = place.label || "this place";
  const what = kind ? `, ${spokenKind(kind)}` : "";
  const opening = top ? `My top pick is ${name}${what}.` : `Number ${place.rank}, ${name}${what}.`;
  const facts = where ? [`is in ${where}`] : [];
  if (typeof place.average_rating === "number") {
    facts.push(typeof place.review_count === "number" && place.review_count > 0
      ? `is rated ${place.average_rating} from ${place.review_count.toLocaleString()} reviews` : `is rated ${place.average_rating}`);
  }
  const price = spokenPrice(place);
  if (price) facts.push(price);
  if (typeof place.distance_m === "number") facts.push(`is ${spokenRadius(place.distance_m)} away`);
  const detail = facts.length ? ` It ${spokenList(facts)}.` : " Open it on the map to see more about it.";
  return opening + detail;
}

function areaNarration(area, ranked) {
  const { role, score, restaurants, competitors, places } = area.properties ?? {};
  const best = ranked && area.properties.rank === 1 && /^Best/.test(role ?? "");
  const opening = best ? `The best choice is ${area.label}.` : ranked ? `Number ${area.properties.rank}, ${area.label}.`
    : `I searched only inside ${area.label}, outlined on the map.`;
  const facts = [];
  if (role && !best) facts.push(`It is the ${role.toLowerCase()}.`);
  const figures = [];
  if (typeof score === "number") figures.push(`an opportunity score of ${score} out of 100`);
  if (typeof restaurants === "number") figures.push(count(restaurants, "restaurant"));
  if (typeof competitors === "number") figures.push(count(competitors, "direct competitor"));
  if (typeof places === "number") figures.push(`${places} that match`);
  if (figures.length) facts.push(`It has ${spokenList(figures)}.`);
  return [opening, ...facts].join(" ");
}

// Older saved maps have no tour field and were all picks.
function tourKind(mapData) {
  return mapData?.tour === undefined ? "picks" : mapData.tour;
}

export function cinematicScenes(mapData) {
  const tour = tourKind(mapData);
  if (!tour) return [];
  const market = tour === "market";
  const overlays = mapOverlays(mapData);
  const places = mapPlaces(mapData).filter((place) => Number.isFinite(place.latitude) && Number.isFinite(place.longitude));
  const areas = focusAreas(overlays);
  // Landmarks the places are near are not where the search started.
  const circles = overlays.filter((overlay) => overlay.kind === "radius" && !overlay.properties?.reference);
  const radius = circles.find((overlay) => overlay.properties?.radius_m > 0) ?? circles[0];
  const ranked = areas.filter((area) => Number.isInteger(area.properties?.rank));
  const scenes = [];

  if (!places.length && !areas.length) return scenes;

  // The tour opens on the search itself (the areas or the circle), not a restatement of the question.
  if (ranked.length > 1) {
    scenes.push({ id: "areas", focus: { type: "areas" }, title: `I compared ${count(ranked.length, "area")}`,
      caption: ranked.map((area) => area.label).join(", ") + ".",
      narration: `I compared ${count(ranked.length, "area")}: ${spokenList(ranked.map((area) => area.label))}. I'll start with ${ranked.some((area) => area.properties.rank === 1 && /^Best/.test(area.properties.role ?? "")) ? "the best" : "number 1"}.`,
      places: false });
    for (const area of [...ranked].sort((a, b) => a.properties.rank - b.properties.rank)) {
      scenes.push({ id: `area:${area.id}`, focus: { type: "area", id: area.id }, title: `#${area.properties.rank} ${area.label}`,
        caption: areaCaption(area), narration: areaNarration(area, true), places: false });
    }
  } else {
    // Suggested alternatives are shown on the map but were not searched.
    const searched = areas.filter((area) => !area.properties?.alternative);
    const labels = searched.map((area) => area.label);
    if (searched.length > 1) {
      scenes.push({ id: "areas", focus: { type: "areas" }, title: `I searched ${count(searched.length, "area")}`,
        caption: `${labels.join(", ")}.`,
        narration: `I searched ${count(searched.length, "area")} together: ${spokenList(labels)}, outlined on the map.`,
        places: false });
    } else if (searched.length) {
      const [area] = searched;
      scenes.push({ id: `area:${area.id}`, focus: { type: "area", id: area.id }, title: `I searched in ${area.label}`,
        caption: areaCaption(area), narration: areaNarration(area, false), places: false });
    }
  }
  // With several areas on the map, each place says which one it is in.
  const areaLabels = areas.length > 1 ? new Map(areas.map((area) => [area.id.replace(/^area:/, ""), area.label])) : new Map();

  if (radius) {
    const metres = radius.properties?.radius_m;
    // Several named places each have a circle; between two places, one circle sits halfway with a pin for each.
    const around = circles.filter((overlay) => metres > 0 && overlay.properties?.radius_m === metres).map((overlay) => overlay.label);
    const pins = circles.filter((overlay) => overlay.id !== radius.id && !(overlay.properties?.radius_m > 0)).map((overlay) => overlay.label);
    const centre = radius.id === "radius:user" ? "your location"
      : radius.id === "radius:between" ? `the point halfway between ${spokenList(pins)}`
        : spokenList(around.length ? around : [radius.label]);
    const several = around.length > 1;
    scenes.push({ id: "radius", focus: { type: "radius", id: several ? null : radius.id },
      title: metres > 0 ? `I searched within ${radiusText(metres)}` : "I searched around this point",
      caption: metres > 0 ? `${several ? "Each circle is" : "The circle is"} ${radiusText(metres)} around ${centre}.`
        : `The search started from ${centre}.`,
      narration: metres > 0 ? `I searched within ${spokenRadius(metres)} of ${centre}. Only places inside ${several ? "these circles" : "this circle"} were considered.`
        : `I searched around ${centre}, the ${radius.id === "radius:user" ? "blue" : "green"} point on the map.`,
      places: false });
  }

  if (places.length) {
    const shown = places.slice(0, MAX_TOUR_PLACES);
    const first = market ? "number 1" : "my top pick";
    scenes.push({ id: "places", focus: { type: "all" },
      title: places.length === 1 ? "I found 1 place" : market ? `${places.length} places on the map` : `I picked ${places.length} places`,
      caption: places.length > shown.length ? `Here are the top ${shown.length}, starting from #1.`
        : shown.length > 1 ? "Here they are, starting from #1." : "Here it is.",
      narration: places.length === 1 ? (market ? "One place is on the map." : "One place matched what you asked for.")
        : places.length > shown.length ? `${places.length} places matched. I'll show you the top ${shown.length}, starting with ${first}.`
          : `${places.length} places ${market ? "are on the map" : "matched what you asked for"}. I'll start with ${first}.`,
      places: true });
    for (const place of shown) {
      const kind = placeKind(place);
      const where = areaLabels.get(place.area);
      scenes.push({ id: `place:${place.id}`, focus: { type: "place", id: place.id },
        title: `#${place.rank} ${place.label || "Unnamed place"}${kind ? ` · ${kind}` : ""}`, caption: placeCaption(place, where),
        narration: placeNarration(place, kind, !market && place.rank === 1 && shown.length > 1, where), places: true });
    }
  }

  scenes.push({ id: "finish", focus: { type: "all" }, title: "That's the full picture",
    caption: places.length ? "Drag the map or open any place for its details." : "Click any area for its figures.",
    narration: places.length ? `That's the full picture. Open any place on the map to see its ${market ? "rating, prices and reviews" : "hours, address and directions"}.`
      : "That's the full comparison. Click any area on the map to see its figures.", places: true });
  return scenes;
}

// The model's words for each step (see the backend's tour_script.py) replace the app's own, one step at a time,
// so a step the model left out still reads well.
export function applyTourScript(scenes, script) {
  if (!script || typeof script !== "object") return scenes;
  return scenes.map((scene) => {
    const written = script[scene.id];
    if (!written || typeof written !== "object") return scene;
    const lines = Object.fromEntries(["title", "caption", "narration"]
      .filter((key) => typeof written[key] === "string" && written[key].trim()).map((key) => [key, written[key].trim()]));
    return { ...scene, ...lines };
  });
}

function firstSentence(text) {
  // A full stop ends a sentence only before a space or the end, never in "4.6".
  const found = /^(.*?[.!?])(\s|$)/.exec(text?.trim() ?? "");
  return found ? found[1] : text;
}

export function shortOpening(scenes) {
  if (!scenes.length) return scenes;
  const [first, ...rest] = scenes;
  return [{ ...first, narration: firstSentence(first.narration), caption: firstSentence(first.caption) }, ...rest];
}

// The scenes a tour plays: the app's own, with the model's words where it gave them, opening with one short line.
export function tourScenes(mapData, script) {
  return shortOpening(applyTourScript(cinematicScenes(mapData), script));
}

export function hasCinematic(mapData) {
  return cinematicScenes(mapData).length > 1;
}
