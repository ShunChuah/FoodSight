import { errorCode } from "../api/client.js";

// Text helpers for the admin review page (kept apart from its components for fast refresh).

const MESSAGES = {
  ADMIN_FILES_NOT_MOUNTED: "The backend cannot see the pipeline's files. Restart it with docker compose up -d.",
  ADMIN_FILE_UNREADABLE: "A pipeline file could not be read (it may be being written right now). Try again in a moment.",
  REVIEW_ITEM_NOT_FOUND: "This item is no longer waiting for review: an update has probably run. Refresh the list.",
  DECISION_ALREADY_APPLIED: "An update has already applied this decision, so it can no longer be undone here.",
  GOOGLE_PLACE_ALREADY_GIVEN: "This Google place is already given to another restaurant. Undo that decision first.",
  REVIEW_ITEM_HAS_NO_GOOGLE_PLACE: "This item has no Google place to approve.",
  NOT_IN_THIS_GROUP: "That restaurant is not one of the restaurants that matched this Google place.",
  PIN_CHOICE_NOT_ALLOWED: "Google's pin can only be chosen with Same place, when the pins are more than 50 m apart.",
  NEARBY_PLACE_NOT_FOUND: "This place is no longer in the nearby places table.",
  EXCLUSION_REASON_EMPTY: "Write why this place should not be counted.",
  REPORT_NOT_FOUND: "This change report no longer exists.",
  LOG_NOT_FOUND: "This day's log no longer exists.",
  USER_NOT_FOUND: "This account no longer exists. Reload the page.",
  USER_NOT_VERIFIED: "This account has not verified its email yet, so it cannot log in or be made an admin.",
  CANNOT_REMOVE_YOURSELF: "You cannot remove your own admin rights. Ask another admin to do it.",
  REDRAW_NOT_ANSWERED: "First answer whether the new OpenStreetMap restaurant is the same shop.",
  REDRAW_SAME_SHOP: "This restaurant moves to its new OpenStreetMap ID tonight, so it needs no other decision. Undo Same shop first.",
};

export function adminErrorMessage(error) {
  if (!error?.response) return "Could not reach the server. Check your connection and try again.";
  if (error.response.status === 403) return "Only admins can use this page.";
  return MESSAGES[errorCode(error)] || "Something went wrong. Please try again.";
}

export function formatDateTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

// A date without its time: "28 Oct 2026"
export function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

// How long ago: "today", "3 days ago", "5 weeks ago", "4 months ago", "1 year ago"
export function timeAgo(value) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return "";
  const days = Math.floor((Date.now() - date.getTime()) / 86400000);
  if (days < 1) return "today";
  if (days < 14) return `${plural(days, "day")} ago`;
  if (days < 60) return `${plural(Math.round(days / 7), "week")} ago`;
  if (days < 365) return `${plural(Math.round(days / 30.4), "month")} ago`;
  return `${plural(Math.floor(days / 365), "year")} ago`;
}

// A start and end time: "17 Nov, 13:19–13:31" on one day, "17 Nov, 23:50 – 18 Nov, 00:10" across midnight.
export function formatTimeRange(start, end) {
  const from = new Date(start);
  const to = end ? new Date(end) : new Date(NaN);
  if (!start || Number.isNaN(from.getTime())) return formatDateTime(start);
  const day = (date) => date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  const time = (date) => date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  if (Number.isNaN(to.getTime())) return `${day(from)}, ${time(from)}`;
  if (from.toDateString() === to.toDateString()) return `${day(from)}, ${time(from)}–${time(to)}`;
  return `${day(from)}, ${time(from)} – ${day(to)}, ${time(to)}`;
}

// The scheduler's reason without its consequence, which the card already shows as "Every N days":
// "The change share of 0.7% is below the 3% threshold, so the interval should be increased ..."
// -> "The change share of 0.7% is below the 3% threshold." A reason with no such clause stays whole.
const CONSEQUENCE = /,\s+(?:so|requiring|therefore|thus|hence|which|meaning|indicating|warranting|suggesting|justifying)\b/i;

export function shortReason(text) {
  if (!text) return "";
  const cut = text.search(CONSEQUENCE);
  const short = (cut > 0 ? text.slice(0, cut) : text).trim().replace(/[.;:,]+$/, "");
  return `${short.charAt(0).toUpperCase()}${short.slice(1)}.`;
}

// A plain date such as "2026-11-26", shown as that day wherever the browser is.
export function formatDay(value) {
  if (!value) return "—";
  const [year, month, day] = value.split("-").map(Number);
  if (!year || !month || !day) return value;
  return new Date(year, month - 1, day).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric" });
}

export function capitalise(text) {
  return text ? text.charAt(0).toUpperCase() + text.slice(1).replaceAll("_", " ") : "";
}

export function plural(count, word, many = `${word}s`) {
  return `${count} ${count === 1 ? word : many}`;
}

export const REASON_LABELS = {
  too_far: "Pins too far apart",
  name_partly_alike: "Names partly alike",
  shared_google_place: "Shared Google place",
  replaces_removed: "Replaces a removed restaurant",
};

// What each does to the restaurant, with its own figures: removedChoiceText() in adminRedraw.js
export const REMOVED_DECISIONS = {
  closed: { label: "Closed" },
  delete: { label: "Delete" },
  keep: { label: "Keep" },
};

// The two sources' colours on the Google matches pages: titles, pins and table headings
export const OSM_COLOR = "#16a34a";
export const GOOGLE_COLOR = "#2563eb";

export const WEEKDAYS =["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];

export const TONIGHT = "It takes effect in tonight's update (00:00, while the laptop is on).";

// 0.0066 -> "0.7%"
export function formatShare(share) {
  if (share == null) return "—";
  const percent = share * 100;
  return `${percent < 10 ? percent.toFixed(1) : Math.round(percent)}%`;
}

export function formatNumber(value) {
  return value == null ? "—" : value.toLocaleString("en-GB");
}

export const STAGE_LABELS = {
  "run_1_extraction.py": "1 Extraction",
  "run_2_preprocessing.py": "2 Cleaning",
  "run_3_merging.py": "3 Merging",
  "run_4_profiling.py": "4 AI profiling",
  "run_5_validation.py": "5 Validation",
  "run_6_clustering.py": "6 Clustering",
  "run_7_loading.py": "7 Loading",
  "run_8_graph.py": "8 Knowledge graph",
};

// What a run in the log is: the update runner, its status check, or a stage run by hand.
export function runLabel(run) {
  if (run.script === "run_update.py") {
    if (run.args.startsWith("--stat")) return "Status check";
    return run.args ? `Update (${run.args})` : "Update";
  }
  const stage = STAGE_LABELS[run.script] || run.script;
  return `${stage}${run.args ? ` ${run.args}` : ""}`;
}

export const ALL_STAGES_DONE = "all stages done";

// Whether the stages of a failed update already show every reason in its result, so the Logs
// card leaves its "Result:" line out (the log file, the days list and the Overview keep it):
// "OSM not extracted" by stage 1's "was due but nothing was extracted" warning, "stage 8
// failed" and "stopped at stage 4" by a red line under that stage. A stage 4 that ran out of
// AI quota writes none (it only prints a message), so that Result is kept
export function resultShownBelow(run) {
  const result = run.result || "";
  const notExtracted = result.includes(" not extracted (");
  if (notExtracted && !run.stages.some((stage) => stage.script.startsWith("run_1_")
      && stage.problems.some((problem) => problem.text.includes("was due but nothing was extracted")))) {
    return false;
  }
  const failed = result.match(/stage (\d) failed|stopped at stage (\d)/);
  if (failed) {
    const number = failed[1] || failed[2];
    const stage = run.stages.filter((item) => item.script.startsWith(`run_${number}_`)).at(-1);
    return Boolean(stage && stage.errors > 0);
  }
  return notExtracted;
}

// The runner's "why" without the files it names in brackets:
// "2 restaurants and 44 reviews with no AI answer yet (data\review\ai_failed.json)" -> "... yet"
export function withoutPaths(text) {
  return (text || "").replace(/\s*\((?:see )?data[\\/][^)]*\)/g, "");
}

// The days list's line for a day, from its first update (logs.py): "Update done · 8 min 32 s",
// "Nothing to do", "Stopped at stage 4", "OSM not extracted" (a due source the night did not
// extract, named before anything else in the result), or "No update · 15 runs by hand"
export function daySummary(day) {
  const update = day.update;
  let text;
  if (!update) text = `No update · ${plural(day.runs, "run")} by hand`;
  else if (update.open) text = "Update running, or cut off";
  else if (update.result === ALL_STAGES_DONE) text = `Update done · ${update.duration}`;
  else if (update.result) text = capitalise(update.result.split(/ \(|[:;,]/)[0]);
  else text = "Nothing to do";
  return day.more_updates ? `${text} · ${plural(day.more_updates, "more update")}` : text;
}

// Lines the full text hides until "Show every line": one per restaurant ("[12/939] KFC -> CACHE",
// "[3/641] Subway → NOT FOUND"), HTTP requests and progress counters. A line saying FAILED stays.
const PROGRESS_LINES = [
  /^\s*\[\d+\/\d+\] .*(?:->|→)/,
  / - INFO - HTTP Request: /,
  /^\s*Compared \d+\/\d+ restaurants/,
  /^\s*Processing element \d+\/\d+/,
  /^\s*\d+ places done, \d+ photos downloaded/,
];

export function isProgressLine(line) {
  return !line.includes("FAILED") && PROGRESS_LINES.some((pattern) => pattern.test(line));
}
