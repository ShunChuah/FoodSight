import { plural } from "./adminFormat.js";

// A restaurant no longer in OpenStreetMap that a new OpenStreetMap restaurant may have replaced
// (a redraw): helpers shared by the Removed restaurants and Google matches pages.

// The removed restaurant's pin and table dot: violet, apart from the orange table heading and the
// orange dashed circle; the new OpenStreetMap pin and Google's keep the Google match pages' green
// and blue (OSM_COLOR, GOOGLE_COLOR)
export const REMOVED_COLOR = "#7c3aed";

// A removed restaurant (an item of GET /admin/removed-restaurants, or a "removed" entry of a
// Google match) as a column of the comparison table: the OpenStreetMap row's keys, from what the
// database knows (facts), plus Google's status and rating, which an OpenStreetMap row has not
export function removedSide(item) {
  const facts = item.facts || {};
  return {
    name: item.name, full_address: item.address, latitude: item.latitude, longitude: item.longitude,
    phone: facts.phone, website: facts.website, amenity_type: facts.amenity_type, cuisine_raw: facts.cuisines,
    brand: facts.brand, ...(facts.hours || {}), business_status: item.business_status,
    rating_score: facts.rating_score, total_reviews: facts.total_reviews, map: item.osm_map,
  };
}

// "34 reviews and 3 photos", "3 photos", or "" when it has none saved (photos may be unknown: null)
export function savedText(facts) {
  if (!facts) return "";
  const parts = [];
  if (facts.reviews) parts.push(plural(facts.reviews, "review"));
  if (facts.photos) parts.push(plural(facts.photos, "photo"));
  return parts.join(" and ");
}

// What Closed, Delete and Keep would do to this restaurant, with its own figures
export function removedChoiceText(value, facts, countsAsOpen = true) {
  const saved = savedText(facts);
  if (value === "closed") {
    if (!saved) return "Marked permanently closed.";
    return `Marked permanently closed. Its ${saved} ${/^1 (review|photo)$/.test(saved) ? "stays" : "stay"} as history.`;
  }
  if (value === "delete") {
    if (facts && !saved) return "Removed. Nothing is lost: it has no saved reviews or photos.";
    return `Removed with its ${saved || "reviews and links"}. Can't be undone after tonight.`;
  }
  if (!countsAsOpen) return "Stays as it is, but its details no longer update. It's in no food cluster while it isn't open.";
  return "Stays as it is and still counts in food clusters, but its details no longer update.";
}
