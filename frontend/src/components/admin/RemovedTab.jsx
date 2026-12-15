import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Check, Clock, Undo2, X } from "lucide-react";
import { decideGoogleMatch, decideRemoved, getRemovedRestaurants, undoGoogleMatch, undoRemoved } from "../../api/adminApi.js";
import {
  GOOGLE_COLOR, OSM_COLOR, REMOVED_DECISIONS, capitalise, formatDate, formatDateTime, plural, timeAgo,
} from "../../services/adminFormat.js";
import { REMOVED_COLOR, removedChoiceText, removedSide } from "../../services/adminRedraw.js";
import AdminMap from "./AdminMap.jsx";
import {
  ActionButton, Badge, EmptyState, ErrorBox, ExternalLinkText, Field, ListButton, ListScroll, Loading, Notice, Section, SplitView, TextInput,
} from "./AdminUi.jsx";
import { Comparison } from "./MatchParts.jsx";

// Restaurants in the database that are no longer in OpenStreetMap (data/review/removed_from_osm.json).
// The decision (closed, delete, keep) goes into src/reference/removed_restaurant_decisions.json.
// When a new OpenStreetMap restaurant took its Google place (a redraw, held on Google matches as
// "Replaces a removed restaurant"), the page first asks whether it is the same shop: the answer is
// that Google match's (src/reference/google_match_overrides.json), so both pages show the same one.
// Same shop moves the restaurant to the new ID tonight, so Closed / Delete / Keep wait until the
// question is answered and are needed only for a different shop.

const TONES = { closed: "amber", delete: "red", keep: "green" };
// The Closed and Keep buttons, in the colours of their badges (Delete is red, see below)
const CHOICE_BUTTONS = { closed: "warningOutline", keep: "successOutline" };
const ANSWER_TEXT = { same: "is the same shop", not_same: "is a different shop" };

// Nothing left to decide: a Closed / Delete / Keep, or a redraw answered Same shop
const isDone = (item) => Boolean(item.decision) || item.redraw?.decision?.kind === "same";

function DecidedBy({ decision }) {
  return (
    <>
      <span className="text-[0.9375rem] text-gray-500 dark:text-muted-dark">
        by {decision.decided_by || "hand"}{decision.decided_at && ` on ${formatDateTime(decision.decided_at)}`}
      </span>
      {decision.note && <p className="basis-full text-[0.9375rem]">Note: {decision.note}</p>}
    </>
  );
}

function Waiting() {
  return (
    <p className="inline-flex items-center gap-1.5 text-[0.9375rem] text-amber-700 dark:text-amber-300">
      <Clock className="size-[0.875rem]" /> Waiting for tonight's update. Until then you can change or undo it.
    </p>
  );
}

function RedrawAnswer({ decision }) {
  if (decision.kind === "same") return <Badge tone="green"><Check className="size-[0.75rem]" /> Same shop</Badge>;
  if (decision.kind === "not_same") return <Badge tone="gray"><X className="size-[0.75rem]" /> Different shop</Badge>;
  return <Badge tone="blue">Another Google place (by hand)</Badge>;
}

// "Is the new OpenStreetMap restaurant the same shop?", with the three columns side by side
// until it is answered; then only the answer, so Closed / Delete / Keep come right after it
function RedrawSection({ item, note, onNote, busy, onAnswer, onUndo }) {
  const { redraw } = item;
  const answer = redraw.decision;
  return (
    <Section title="Probably redrawn with a new ID">
      <div className="flex flex-col gap-3">
        <p className="text-[1rem]">
          A new OpenStreetMap restaurant, <strong>{redraw.name}</strong>,
          {redraw.moved_m != null && <> {redraw.moved_m} m away,</>} now has this restaurant's Google place.
          {!answer && " Is it the same shop?"}
        </p>
        {answer ? (
          <>
            <Notice>Saved: "{redraw.name}" {ANSWER_TEXT[answer.kind] || "has another Google place (set by hand)"}. Takes effect tonight.</Notice>
            {answer.note && <p className="text-[0.9375rem]">Note: {answer.note}</p>}
            <div className="flex gap-2">
              {answer.kind !== "same" && <ActionButton tone="primary" disabled={busy} onClick={() => onAnswer(true)}><Check /> Change to same shop</ActionButton>}
              {answer.kind !== "not_same" && <ActionButton disabled={busy} onClick={() => onAnswer(false)}><X /> Change to different shop</ActionButton>}
              <ActionButton tone="undo" disabled={busy} onClick={onUndo}><Undo2 /> Undo</ActionButton>
            </div>
          </>
        ) : (
          <div className="flex gap-2">
            <TextInput className="min-w-0 flex-1" value={note} maxLength={300} onChange={(event) => onNote(event.target.value)}
              placeholder="Note (optional): why, e.g. same phone, same unit" />
            <ActionButton className="shrink-0" tone="primary" disabled={busy} onClick={() => onAnswer(true)}
              title="It moves to the new ID tonight, with its reviews and photos">
              <Check /> Same shop
            </ActionButton>
            <ActionButton className="shrink-0" disabled={busy} onClick={() => onAnswer(false)}
              title="The new one goes on with OpenStreetMap data only; then decide below what happens to this one">
              <X /> Different shop
            </ActionButton>
          </div>
        )}
        {!answer && (
          <Comparison
            osmSides={[
              { key: "old", title: "Removed from OpenStreetMap", color: REMOVED_COLOR, osm: removedSide(item) },
              { key: "new", title: "New in OpenStreetMap", osm: redraw.osm },
            ]}
            google={redraw.google}
          />
        )}
      </div>
    </Section>
  );
}

function DecisionSection({ item, note, onNote, busy, onDecide, onUndo }) {
  const [confirmDelete, setConfirmDelete] = useState(false);
  const { decision, redraw } = item;
  // Closed / Delete / Keep wait for the redraw question (greyed out), and a same shop needs none
  const waitForRedraw = Boolean(redraw) && !redraw.decision;

  const choose = (value) => {
    if (value === "delete" && !confirmDelete) {
      setConfirmDelete(true);
      return;
    }
    setConfirmDelete(false);
    onDecide(value);
  };

  if (decision) {
    return (
      <Section>
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={TONES[decision.decision]}>{REMOVED_DECISIONS[decision.decision]?.label || decision.decision}</Badge>
            <DecidedBy decision={decision} />
          </div>
          <p className="text-[0.9375rem]">{removedChoiceText(decision.decision, item.facts, item.counts_as_open)}</p>
          <Waiting />
          <div><ActionButton tone="undo" disabled={busy} onClick={onUndo}><Undo2 /> Undo</ActionButton></div>
        </div>
      </Section>
    );
  }
  if (redraw?.decision?.kind === "same") return null;
  return (
    <Section title="What should happen to it?">
      <div className={`flex flex-col gap-3 ${waitForRedraw ? "opacity-50" : ""}`} aria-disabled={waitForRedraw || undefined}>
        {waitForRedraw && <p className="text-[0.9375rem] font-semibold">Answer the question above first.</p>}
        <TextInput value={note} maxLength={300} disabled={waitForRedraw} onChange={(event) => onNote(event.target.value)}
          placeholder="Note (optional): why, e.g. shut, Google says permanently closed" />
        <ul className="flex flex-col gap-2">
          {Object.entries(REMOVED_DECISIONS).map(([value, { label }]) => (
            <li key={value} className="flex items-center gap-3">
              {/* Delete is red: outlined at first, solid for "Yes, delete" */}
              <ActionButton className="w-[9rem] shrink-0" disabled={busy || waitForRedraw} onClick={() => choose(value)}
                tone={value !== "delete" ? CHOICE_BUTTONS[value] : confirmDelete ? "danger" : "dangerOutline"}>
                {value === "delete" && confirmDelete ? "Yes, delete" : label}
              </ActionButton>
              <span className="text-[0.9375rem] text-gray-600 dark:text-muted-dark">{removedChoiceText(value, item.facts, item.counts_as_open)}</span>
            </li>
          ))}
        </ul>
        {confirmDelete && (
          <p className="text-[0.9375rem] text-red-600 dark:text-red-400">
            Click "Yes, delete" to confirm, or <button type="button" className="cursor-pointer underline" onClick={() => setConfirmDelete(false)}>cancel</button>.
          </p>
        )}
      </div>
    </Section>
  );
}

// The same fields for every restaurant, redrawn or not
function Details({ item }) {
  const facts = item.facts || {};
  const status = item.business_status && capitalise(item.business_status.toLowerCase());
  return (
    <Section title="About the removed restaurant">
      <dl className="grid grid-cols-2 gap-4">
        <Field label="Address">{item.address}</Field>
        <Field label="Status on Google">
          {facts.google_checked_at ? `${status} (as of ${formatDate(facts.google_checked_at)})` : `${status || "Unknown"} (no Google match)`}
        </Field>
        <Field label="Newest review">
          {facts.newest_review ? `${formatDate(facts.newest_review)} (${timeAgo(facts.newest_review)})` : "None saved"}
        </Field>
        <Field label="Phone">{facts.phone}</Field>
        <Field label="Website">{facts.website && <ExternalLinkText href={facts.website}>{facts.website.replace(/^https?:\/\//, "")}</ExternalLinkText>}</Field>
        <Field label="Open in">
          <span className="flex gap-4">
            <ExternalLinkText href={item.osm_map}>OpenStreetMap (history)</ExternalLinkText>
            <ExternalLinkText href={item.google_map}>Google Maps</ExternalLinkText>
          </span>
        </Field>
      </dl>
    </Section>
  );
}

function RemovedDetail({ item, notes, onNote, busy, error, notice, onDecide, onUndo, onAnswer, onUndoAnswer }) {
  const { redraw } = item;
  // A redraw once answered hides its table and map, so Closed / Delete / Keep come right after it
  const answered = Boolean(redraw?.decision);
  const map = useMemo(() => {
    const points = [];
    const lines = [];
    const here = item.latitude != null ? { longitude: item.longitude, latitude: item.latitude } : null;
    if (redraw) {
      const location = redraw.google?.details?.location;
      if (location) points.push({ longitude: location.longitude, latitude: location.latitude, color: GOOGLE_COLOR, label: "Google", labelSide: "right" });
      const osm = { longitude: Number(redraw.osm.longitude), latitude: Number(redraw.osm.latitude) };
      points.push({ ...osm, color: OSM_COLOR, label: "New in OSM", labelSide: "above" });
      // No distance label: the pins are close, and the sentence above gives it
      if (here) lines.push({ from: [here.longitude, here.latitude], to: [osm.longitude, osm.latitude] });
    }
    // Its name when alone; "Removed" beside a redraw's other pins
    if (here) {
      points.push({
        ...here, color: REMOVED_COLOR, size: 16,
        ...(redraw ? { label: "Removed", labelSide: "left" } : { label: item.name })
      });
    }
    return { points, lines };
  }, [item.latitude, item.longitude, item.name, redraw]);
  const showMap = !answered && map.points.length > 0;

  return (
    <div className="flex flex-col gap-4 p-6">
      <div>
        <h2 className="text-[1.5rem] font-bold">{item.name}</h2>
        <p className="mt-1 text-[1rem] text-gray-600 dark:text-muted-dark">
          {item.last_seen_in_osm
            ? `Last seen in OpenStreetMap on ${formatDate(item.last_seen_in_osm.replace(" ", "T"))}.`
            : "No longer in OpenStreetMap."}
        </p>
      </div>
      <Notice>{notice}</Notice>
      <ErrorBox error={error} />
      {redraw && (
        <RedrawSection item={item} note={notes[`redraw:${item.osm_id}`] || ""} onNote={(value) => onNote(`redraw:${item.osm_id}`, value)}
          busy={busy} onAnswer={onAnswer} onUndo={onUndoAnswer} />
      )}
      <DecisionSection key={`${item.osm_id}:${redraw?.decision?.kind || ""}`} item={item} note={notes[item.osm_id] || ""}
        onNote={(value) => onNote(item.osm_id, value)} busy={busy} onDecide={onDecide} onUndo={onUndo} />
      {showMap && (
        <AdminMap {...map} satellite={Boolean(redraw)} fitLabel={map.points.length > 1 ? "Show all" : "Show the pin"} className="h-[22rem]" />
      )}
      <Details item={item} />
    </div>
  );
}

export default function RemovedTab({ onChanged }) {
  const [params, setParams] = useSearchParams();
  const [list, setList] = useState(null);
  const [listError, setListError] = useState(null);
  const [version, setVersion] = useState(0);
  const [notes, setNotes] = useState({});   // osm_id (or redraw:osm_id) -> note
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState(null);
  const [notice, setNotice] = useState(null);

  useEffect(() => {
    let alive = true;
    getRemovedRestaurants().then(
      (data) => { if (alive) { setList(data); setListError(null); } },
      (error) => { if (alive) setListError(error); },
    );
    return () => { alive = false; };
  }, [version]);

  if (listError) return <ErrorBox error={listError} onRetry={() => setVersion((v) => v + 1)} />;
  if (!list) return <Loading />;
  const items = list.items;
  if (!items.length) {
    return (
      <EmptyState title="Nothing to decide"
        text="Restaurants that disappear from OpenStreetMap while they are still in the database appear here after the next load." />
    );
  }
  // The restaurant in ?osm= (so a link from Google matches, Back and a reload keep it), else the first still to decide
  const selectedId = params.get("osm");
  const current = items.find((item) => item.osm_id === selectedId) || items.find((item) => !isDone(item)) || items[0];

  const select = (osmId) => {
    setParams({ osm: osmId }, { replace: true });
    setActionError(null);
    setNotice(null);
  };

  const patch = (changes) => setList((old) => ({
    ...old, items: old.items.map((item) => (item.osm_id === current.osm_id ? { ...item, ...changes } : item)),
  }));

  const run = async (work) => {
    setBusy(true);
    setActionError(null);
    try {
      setNotice(await work());
      onChanged();
    } catch (error) {
      setActionError(error);
    } finally {
      setBusy(false);
    }
  };

  const decide = (value) => run(async () => {
    const { decision } = await decideRemoved(current.osm_id, value, notes[current.osm_id] || "");
    patch({ decision });
    return `Saved: ${REMOVED_DECISIONS[value].label} for "${current.name}". Takes effect tonight.`;
  });

  const undo = () => run(async () => {
    await undoRemoved(current.osm_id);
    patch({ decision: null });
    return `Undone: "${current.name}" is waiting for a decision again.`;
  });

  // The redraw's answer is the new restaurant's Google match: Same shop gives it the Google place
  // (and the backend takes out a Closed / Delete / Keep for this one), Different shop gives it none
  const answer = (same) => run(async () => {
    const { redraw } = current;
    const { decision, cleared_removed_decisions: cleared = [] } = await decideGoogleMatch(redraw.osm_id, same, notes[`redraw:${current.osm_id}`] || "");
    patch({ redraw: { ...redraw, decision }, ...(cleared.includes(current.osm_id) ? { decision: null } : {}) });
    // The section itself now says what was saved; only a cleared decision needs saying here
    return cleared.length ? `The Closed / Delete / Keep decision for "${current.name}" was taken out.` : null;
  });

  const undoAnswer = () => run(async () => {
    await undoGoogleMatch(current.redraw.osm_id);
    patch({ redraw: { ...current.redraw, decision: null } });
    return "Undone: the same-shop question is waiting for an answer again.";
  });

  return (
    <SplitView
      list={(
        <>
          <div className="admin-split-tools">
            <p className="admin-split-note">
              {plural(items.length, "restaurant")} no longer in OpenStreetMap · List written on {formatDateTime(list.file_written)}
            </p>
          </div>
          <ListScroll>
            {items.map((item) => (
              <ListButton key={item.osm_id} selected={item.osm_id === current.osm_id} onClick={() => select(item.osm_id)}>
                <p className="admin-row-title truncate">{item.name}</p>
                <p className="admin-row-sub truncate">{item.address || "No address"}</p>
                {(item.redraw || item.decision) && (
                  <div className="mt-1.5 flex flex-wrap gap-1.5">
                    {item.redraw && <Badge tone="brand">Probably redrawn</Badge>}
                    {item.redraw?.decision && <RedrawAnswer decision={item.redraw.decision} />}
                    {item.decision && <Badge tone={TONES[item.decision.decision]}>{REMOVED_DECISIONS[item.decision.decision]?.label}</Badge>}
                  </div>
                )}
              </ListButton>
            ))}
          </ListScroll>
        </>
      )}
    >
      <RemovedDetail
        key={current.osm_id}
        item={current}
        notes={notes}
        onNote={(key, value) => setNotes((old) => ({ ...old, [key]: value }))}
        busy={busy}
        error={actionError}
        notice={notice}
        onDecide={decide}
        onUndo={undo}
        onAnswer={answer}
        onUndoAnswer={undoAnswer}
      />
    </SplitView>
  );
}
