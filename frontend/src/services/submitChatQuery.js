export async function submitChatQuery(query, {
  prepare, send, browser = globalThis.navigator,
  now = () => performance.now(), reportTiming = (message) => console.info(message),
}) {
  const startedAt = now();
  let traceId = globalThis.crypto?.randomUUID?.() ?? "client";
  const log = (operation, start, status) => {
    const elapsed = now() - start;
    reportTiming(`[TIMING] operation=chat.client.${operation} status=${status} elapsed_s=${(elapsed / 1000).toFixed(3)} trace_id=${traceId}`);
  };
  const timed = async (operation, work) => {
    const start = now();
    let status = "success";
    try { return await work(); }
    catch (error) { status = "error"; throw error; }
    finally { log(operation, start, status); }
  };
  let status = "success";
  // With location already allowed, the lookup runs while the preflight does, so a "near me" question need not wait.
  prefetchLocation(browser);
  try {
    let preflight;
    try {
      preflight = await timed("preflight", async () => {
        const result = await prepare(query);
        traceId = result.traceId ?? traceId;
        return result;
      });
    } catch {
      return await timed("send", () => send(query, null));
    }
    if (!preflight.isFnb || !preflight.locationRequired) {
      return await timed("send", () => send(query, preflight.detectedLocation
        ? { source: "query", name: preflight.detectedLocation }
        : null));
    }
    const { location, denied } = await timed("location", () => browserLocation(browser));
    return await timed("send", () => denied === undefined ? send(query, location) : send(query, location, denied));
  } catch (error) {
    status = "error";
    throw error;
  } finally {
    log("total", startedAt, status);
  }
}

const LOCATION_OPTIONS = { enableHighAccuracy: false, timeout: 30000, maximumAge: 300000 };
const LOCATION_FRESH_MS = 300000;
// Per browser: the last position found, and the lookup still running, so two callers share one lookup.
const savedLocations = new WeakMap();
const pendingLookups = new WeakMap();

async function permissionState(browser) {
  try {
    return (await browser.permissions?.query({ name: "geolocation" }))?.state;
  } catch {
    // Some browsers support geolocation without the Permissions API.
    return undefined;
  }
}

function freshLocation(browser, now = Date.now()) {
  const saved = savedLocations.get(browser);
  return saved && now - saved.at < LOCATION_FRESH_MS ? saved.location : null;
}

function lookUpLocation(browser) {
  if (pendingLookups.has(browser)) return pendingLookups.get(browser);
  // Never rejects: a failed lookup sends the question without a location, as a refused one does.
  const lookup = new Promise((resolve) => {
    try {
      browser.geolocation.getCurrentPosition(
        (position) => {
          const location = { source: "browser", latitude: position.coords.latitude, longitude: position.coords.longitude };
          savedLocations.set(browser, { location, at: Date.now() });
          resolve({ location });
        },
        (error) => resolve({ location: null, denied: error?.code === 1 }),
        LOCATION_OPTIONS,
      );
    } catch {
      resolve({ location: null, denied: false });
    }
  }).finally(() => pendingLookups.delete(browser));
  pendingLookups.set(browser, lookup);
  return lookup;
}

// Finds the location in the background, but only once the user has allowed it: this never shows the browser prompt.
export async function prefetchLocation(browser = globalThis.navigator) {
  if (!browser?.geolocation || freshLocation(browser) || pendingLookups.has(browser)) return;
  if (await permissionState(browser) !== "granted") return;
  await lookUpLocation(browser);
}

async function browserLocation(browser) {
  if (!browser?.geolocation) return { location: null, denied: true };
  if (await permissionState(browser) === "denied") return { location: null, denied: true };
  const saved = freshLocation(browser);
  return saved ? { location: saved } : lookUpLocation(browser);
}

const SEND_FAILED = "Your message couldn't be sent.";

export function sendErrorText(error) {
  const detail = error?.response?.data?.detail;
  return error?.response?.status === 429 && typeof detail === "string" ? detail : SEND_FAILED;
}

export function sendFailure(query, error, chatId, draftChatId) {
  return { chatId: chatId === draftChatId ? null : chatId, query, message: sendErrorText(error) };
}

export function failureFor(failedSend, chatId) {
  return failedSend?.chatId === (chatId ?? null) ? failedSend : null;
}
