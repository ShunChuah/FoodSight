import { useEffect, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { Link } from "react-router-dom";
import { getHistory, getReport } from "../../api/adminApi.js";
import { pipelinePath } from "./pipelinePages.js";
import { formatDateTime, formatDay, formatNumber, formatShare, plural, shortReason } from "../../services/adminFormat.js";
import ChangeShareChart from "./ChangeShareChart.jsx";
import { Badge, Card, EmptyState, ErrorBox, ExternalLinkText, Loading, Tabs } from "./AdminUi.jsx";

// Read only: every extraction's change report (data/reports), the scheduling decision made
// from it (data/state/schedule.json), and the dropped duplicate pins.

const SOURCES = { osm: "OpenStreetMap", google: "Google" };
const LIST_LIMIT = 30;

function kindOf(item, source) {
  if (item.baseline) return { label: "First extraction", tone: "gray" };
  if (!item.report) return { label: "No report", tone: "amber" };
  if (source === "google") {
    return item.kind?.startsWith("refresh") ? { label: "Refresh", tone: "brand" } : { label: "Lookups for new restaurants", tone: "blue" };
  }
  return { label: "Extraction", tone: "brand" };
}

function countText(counts) {
  if (!counts) return null;
  // "changed" as counted in the share; the records left out are in the changed records' folded line
  const shown = { ...counts, changed: (counts.changed || 0) - (counts.not_counted || 0) };
  const parts = ["new", "changed", "removed"].filter((key) => shown[key]).map((key) => `${shown[key]} ${key}`);
  return parts.length ? parts.join(", ") : null;
}

// The interval the scheduler set from this extraction and who set it: "every 21 → 30 days (calculated)"
function intervalText(decision) {
  if (!decision) return null;
  // A decision set by hand says why here (its note); its reason has a line of its own, like any other
  const who = decision.decided_by === "hand"
    ? decision.note || "set by hand"
    : { ai: "AI", formula: "calculated", default: "default", runner: "runner" }[decision.decided_by] || decision.decided_by;
  const interval = decision.interval_before != null && decision.interval_before !== decision.interval_after
    ? `every ${decision.interval_before} → ${decision.interval_after} days`
    : `every ${decision.interval_after} days`;
  return `${interval} (${who})`;
}

// A Google lookup on an OSM day: its share is not used by the scheduler, so only what was looked up is shown
const isLookup = (item, source) => source === "google" && item.report && !item.baseline && !item.kind?.startsWith("refresh");

function Records({ title, items, render }) {
  const [all, setAll] = useState(false);
  if (!items.length) return null;
  return (
    <div>
      <p className="mb-1 text-[0.875rem] font-semibold text-gray-500 dark:text-muted-dark">{title} ({items.length})</p>
      <ul className="flex flex-col gap-0.5 text-[0.9375rem]">
        {(all ? items : items.slice(0, LIST_LIMIT)).map((item) => <li key={item.key}>{render(item)}</li>)}
      </ul>
      {items.length > LIST_LIMIT && (
        <button type="button" onClick={() => setAll((on) => !on)} className="mt-1 cursor-pointer text-[0.875rem] font-semibold text-brand hover:underline">
          {all ? "Show fewer" : `Show all ${items.length}`}
        </button>
      )}
    </div>
  );
}

function Name({ item }) {
  const name = item.name || <span className="text-gray-400">(no name)</span>;
  return item.map
    ? <a href={item.map} target="_blank" rel="noreferrer" className="text-brand hover:underline">{name}</a>
    : <span>{name}</span>;
}

// Old → new only for a short value (a price, a status, one day's hours). A long one (a whole week's
// hours text, a list) only says that it changed, and a facility list always does. The report itself
// copies no value over 300 characters: its marker "long text changed" (detect_changes.py).
const LONG_VALUE = 120;

function changeText(field, change) {
  if (field === "facilities") return "Google's list changed";
  if (!Array.isArray(change)) return change === "long text changed" ? "changed" : change;
  const [before, after] = change;
  if ((before || "").length > LONG_VALUE || (after || "").length > LONG_VALUE) return "changed";
  return <>{before || "(empty)"} → {after || "(empty)"}</>;
}

// One changed record: its name on the left, each changed field on its own line beside it, a thin
// line between records
function ChangedRow({ item }) {
  return (
    <li className="grid grid-cols-[18rem_minmax(0,1fr)] gap-x-4 border-t border-zinc-200 py-1.5 first:border-t-0 dark:border-line-dark">
      <span className="min-w-0 break-words"><Name item={item} /></span>
      <div className="flex min-w-0 flex-col gap-0.5">
        {Object.entries(item.fields || {}).map(([field, change]) => (
          <span key={field} className="break-words text-gray-600 dark:text-muted-dark">{field}: {changeText(field, change)}</span>
        ))}
      </div>
    </li>
  );
}

// What the change share leaves out (NOT_COUNTED in detect_changes.py)
const NOT_COUNTED = new Set(["facilities", "price_low", "price_high", "price_level"]);
const onlyNotCounted = (item) => {
  const fields = Object.keys(item.fields || {});
  return fields.length > 0 && fields.every((field) => NOT_COUNTED.has(field));
};

// The records whose only changes are in their price or facilities are folded into one line at the
// end: a Google refresh brings many (16 Nov: 182 of 205, most when Google tidied its parking options)
function ChangedRecords({ items }) {
  const [all, setAll] = useState(false);
  const [folded, setFolded] = useState(true);
  if (!items.length) return null;
  const main = items.filter((item) => !onlyNotCounted(item));
  const notCounted = items.filter(onlyNotCounted);
  return (
    <div>
      <p className="mb-1 text-[0.875rem] font-semibold text-gray-500 dark:text-muted-dark">Changed ({items.length})</p>
      {main.length > 0 && (
        <ul className="text-[0.9375rem]">
          {(all ? main : main.slice(0, LIST_LIMIT)).map((item) => <ChangedRow key={item.key} item={item} />)}
        </ul>
      )}
      {main.length > LIST_LIMIT && (
        <button type="button" onClick={() => setAll((on) => !on)} className="mt-1 cursor-pointer text-[0.875rem] font-semibold text-brand hover:underline">
          {all ? "Show fewer" : `Show all ${main.length}`}
        </button>
      )}
      {notCounted.length > 0 && (
        <div className={main.length ? "mt-1 border-t border-zinc-200 pt-1.5 dark:border-line-dark" : ""}>
          <p className="text-[0.9375rem] text-gray-600 dark:text-muted-dark">
            {main.length ? `${notCounted.length} more` : notCounted.length} changed only their price or facilities ·{" "}
            <button type="button" onClick={() => setFolded((on) => !on)} className="cursor-pointer font-semibold text-brand hover:underline">
              {folded ? "Show them" : "Hide them"}
            </button>
          </p>
          {!folded && (
            <ul className="mt-1 text-[0.9375rem]">
              {notCounted.map((item) => <ChangedRow key={item.key} item={item} />)}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function ReportDetail({ name }) {
  const [report, setReport] = useState(null);
  const [error, setError] = useState(null);
  useEffect(() => {
    let alive = true;
    getReport(name).then((data) => { if (alive) setReport(data); }, (err) => { if (alive) setError(err); });
    return () => { alive = false; };
  }, [name]);
  if (error) return <ErrorBox error={error} />;
  if (!report) return <p className="text-[0.9375rem] text-gray-500">Loading…</p>;
  const changedFiles = report.files.filter((file) => file.new.length || file.removed.length || file.changed.length);
  if (!changedFiles.length) return <p className="text-[0.9375rem] text-gray-500 dark:text-muted-dark">No record changed.</p>;
  return (
    <div className="flex flex-col gap-4">
      {changedFiles.map((file) => (
        <div key={file.file} className="rounded-[0.625rem] bg-zinc-50 p-3 dark:bg-[#1e1e1e]">
          <p className="mb-2 text-[0.9375rem] font-bold capitalize">{file.what}</p>
          <div className="flex flex-col gap-3">
            <Records title="New" items={file.new} render={(item) => <Name item={item} />} />
            <Records title="Removed" items={file.removed} render={(item) => <Name item={item} />} />
            <ChangedRecords items={file.changed} />
          </div>
        </div>
      ))}
    </div>
  );
}

// One extraction, only what matters: how much changed, the interval set from it (with its
// reason, shortened), what changed per file, and the changed records on request
function ExtractionItem({ item, source }) {
  const [open, setOpen] = useState(false);
  const kind = kindOf(item, source);
  const changedFiles = (item.files || []).filter((file) => countText(file.counts));
  const newReviews = item.reviews?.never_seen_before || 0;
  const interval = intervalText(item.decision);
  const reason = item.decision && item.decision.decided_by !== "default" ? shortReason(item.decision.reason) : "";
  // Also a record left out of the share can be opened
  const hasRecords = (item.files || []).some(({ counts }) => counts && (counts.new || counts.changed || counts.removed));
  const totalRecords = (item.files || []).reduce((sum, file) => sum + (file.records || 0), 0);

  let summary;
  if (item.baseline) {
    summary = <>Starting point: {formatNumber(item.records ?? totalRecords)} records</>;
  } else if (isLookup(item, source)) {
    summary = !changedFiles.length && !newReviews ? "Nothing new" : null;
  } else if (item.change_share != null) {
    summary = <>{formatShare(item.change_share)} changed ({formatNumber(item.changes)} of {formatNumber(item.records)} records)</>;
  } else {
    summary = "No change figures";
  }

  return (
    <li className="relative border-l-2 border-gray-200 pb-6 pl-6 last:pb-0 dark:border-line-dark">
      <span className="absolute top-1 -left-[0.4375rem] size-[0.75rem] rounded-full border-2 border-white bg-brand dark:border-surface-dark" />
      <div className="flex flex-wrap items-center gap-2">
        <p className="text-[1.0625rem] font-bold">{formatDateTime(item.extracted_at)}</p>
        <Badge tone={kind.tone}>{kind.label}</Badge>
      </div>
      {(summary || interval) && (
        <p className="mt-1 text-[1rem] font-semibold text-gray-700 dark:text-zinc-300">
          {summary}{summary && interval && " · "}{interval}
        </p>
      )}
      {reason && <p className="mt-0.5 text-[0.9375rem] text-gray-600 dark:text-muted-dark">{reason}</p>}
      {(changedFiles.length > 0 || newReviews > 0) && (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {changedFiles.map((file) => <Badge key={file.file} tone="green">{file.what}: {countText(file.counts)}</Badge>)}
          {newReviews > 0 && <Badge tone="green">{plural(newReviews, "new review")}</Badge>}
        </div>
      )}
      {item.report && !item.baseline && hasRecords && (
        <div className="mt-2">
          <button type="button" onClick={() => setOpen((on) => !on)} className="inline-flex cursor-pointer items-center gap-1 text-[0.9375rem] font-semibold text-brand hover:underline">
            {open ? <ChevronUp className="size-[0.875rem]" /> : <ChevronDown className="size-[0.875rem]" />} {open ? "Hide the changed records" : "Show the changed records"}
          </button>
          {open && <div className="mt-2"><ReportDetail name={item.report} /></div>}
        </div>
      )}
    </li>
  );
}

function SourceView({ source, data, threshold }) {
  const schedule = data.schedule;
  // The scheduler counts only OSM extractions and full Google refreshes
  const points = data.extractions
    .filter((item) => item.change_share != null && !item.baseline && (source === "osm" || item.kind?.startsWith("refresh") || !item.report))
    .map((item) => ({
      key: item.extracted_at, when: item.extracted_at, share: item.change_share, changes: item.changes,
      records: item.records, decision: item.decision
    }))
    .reverse();
  return (
    <div className="flex flex-col gap-4">
      {schedule && (
        <p className="text-[1rem]">
          Next {SOURCES[source]} {source === "google" ? "refresh" : "extraction"}: <strong>{formatDay(schedule.next_due)}</strong> · every {plural(schedule.interval_days, "day")}
        </p>
      )}
      <Card title={`Records changed per ${source === "google" ? "refresh" : "extraction"}`}>
        <p className="-mt-2 mb-3 text-[0.9375rem] text-gray-500 dark:text-muted-dark">
          The dashed line is the limit: no more than {formatShare(threshold).replace(".0%", "%")} of the {source === "google" ? "places" : "records"} should be out of date when the next {source === "google" ? "refresh" : "extraction"} runs. The next date is worked out from how fast they changed recently, to stay within this limit.
          {source === "google" && " Only full refreshes count; lookups for new restaurants are listed below but do not change the next refresh date."}
        </p>
        {points.length
          ? <ChangeShareChart points={points} threshold={threshold} />
          : <p className="py-6 text-center text-[0.9375rem] text-gray-500 dark:text-muted-dark">
            Nothing compared yet: the first {source === "google" ? "refresh" : "extraction"} is the starting point{schedule ? `, and the next is due ${formatDay(schedule.next_due)}` : ""}.
          </p>}
      </Card>
      <Card title="Every extraction, newest first">
        <ul>
          {data.extractions.map((item) => <ExtractionItem key={item.extracted_at} item={item} source={source} />)}
        </ul>
      </Card>
    </div>
  );
}

function Duplicates({ duplicates }) {
  if (!duplicates.dropped.length) {
    return <EmptyState fill={false} title="No dropped duplicates" text="No two OpenStreetMap pins with the same name matched one Google place." />;
  }
  // The submissions table's look
  return (
    <div className="flex flex-col gap-3">
      <h2 className="text-[1.25rem] font-bold">Dropped duplicate pins ({duplicates.dropped.length})</h2>
      <p className="text-[0.9375rem] text-gray-500 dark:text-muted-dark">
        Same shop mapped twice in OpenStreetMap (same name, same Google place): the pin nearer Google's is kept and the other left out.
        With different names, both wait on{" "}
        <Link to={pipelinePath("google")} className="font-semibold text-brand hover:underline">Google matches</Link>
        {" "}for you to decide. List written {formatDateTime(duplicates.file_written)}.
      </p>
      <div className="admin-table-wrap">
        <table className="admin-table">
          <thead>
            <tr>
              <th scope="col">Dropped pin</th>
              <th scope="col">Kept pin</th>
              <th scope="col">Google place</th>
            </tr>
          </thead>
          <tbody>
            {duplicates.dropped.map((item) => (
              <tr key={item.osm_id}>
                <td>
                  <ExternalLinkText plain href={item.osm_map}>{item.osm_name}</ExternalLinkText>
                  <span className="admin-row-sub tabular-nums">{item.distance_to_google_m} m from Google's pin</span>
                </td>
                <td>
                  {item.kept_osm_map
                    ? <ExternalLinkText bold href={item.kept_osm_map}>{item.kept_osm_name}</ExternalLinkText>
                    : <span className="admin-row-title">{item.kept_osm_name}</span>}
                  <span className="admin-row-sub tabular-nums">{item.kept_distance_to_google_m} m from Google's pin</span>
                </td>
                <td><ExternalLinkText bold href={item.google_map}>{item.google_name}</ExternalLinkText></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function HistoryTab() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [version, setVersion] = useState(0);
  const [view, setView] = useState("osm");

  useEffect(() => {
    let alive = true;
    getHistory().then((result) => { if (alive) { setData(result); setError(null); } }, (err) => { if (alive) setError(err); });
    return () => { alive = false; };
  }, [version]);

  if (error) return <ErrorBox error={error} onRetry={() => setVersion((v) => v + 1)} />;
  if (!data) return <Loading />;

  const tabs = [
    ...Object.entries(SOURCES).map(([key, label]) => ({ id: key, label })),
    { id: "duplicates", label: "Dropped duplicates", count: data.duplicates.dropped.length },
  ];

  return (
    <>
      <Tabs label="History" tabs={tabs} active={view} onChange={setView} />
      {view === "duplicates"
        ? <Duplicates duplicates={data.duplicates} />
        : <SourceView source={view} data={data.sources[view]} threshold={data.change_thresholds[view]} />}
    </>
  );
}
