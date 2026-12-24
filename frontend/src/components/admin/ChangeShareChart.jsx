import { useEffect, useRef, useState } from "react";
import { formatDateTime, formatNumber, formatShare } from "../../services/adminFormat.js";

// One series, so no legend: the share of records that changed in each compared extraction,
// one column per extraction, with the scheduler's threshold as a dashed line (dashed means
// a threshold; the grid is solid). Drawn like the submissions overview's weekly chart (grid,
// labels, column width, tooltip; hover darkens), except the column colour: #ee5320 passes
// the palette checks on white and on the dark surface #181818, the submissions' #ff6129 does
// not (2.92:1 on white, too light on dark). Every column carries its value while the labels
// fit; when the columns get close, every Nth does, counted back from the newest, which always
// keeps its own. All values are also in the tooltip and in the list under the chart.

const BAR = "#ee5320";
const BAR_HOVER = "#d4461a";
const STEPS = [0.005, 0.01, 0.02, 0.025, 0.05, 0.1, 0.2, 0.25, 0.5, 1];
// The room one value label needs, in px at a 16px root size ("32.1%" in bold, with a gap)
const LABEL_WIDTH = 54;

function niceTop(points, threshold) {
  const top = Math.max(threshold * 1.6, ...points.map((p) => p.share * 1.15));
  const step = STEPS.find((s) => top / s <= 5) || 1;
  return { step, max: Math.ceil(top / step) * step };
}

// A column with a 4px rounded top and a square foot on the baseline
function columnPath(x, y, w, h, r) {
  const radius = Math.min(r, h, w / 2);
  return `M${x},${y + h} V${y + radius} Q${x},${y} ${x + radius},${y} H${x + w - radius} Q${x + w},${y} ${x + w},${y + radius} V${y + h} Z`;
}

function shortDay(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

export default function ChangeShareChart({ points, threshold }) {
  const box = useRef(null);
  const [size, setSize] = useState({ width: 0, rem: 16 });
  const [hover, setHover] = useState(null);

  // Sizes follow the root font size (it scales with the window height) and the box width
  useEffect(() => {
    const node = box.current;
    if (!node) return undefined;
    const measure = () => setSize({
      width: node.clientWidth,
      rem: parseFloat(getComputedStyle(document.documentElement).fontSize) || 16,
    });
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    window.addEventListener("resize", measure);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, []);

  const unit = size.rem / 16;
  const pad = { top: 22 * unit, right: 64 * unit, bottom: 30 * unit, left: 40 * unit };
  const height = 13 * size.rem;
  const plotWidth = Math.max(0, size.width - pad.left - pad.right);
  const plotHeight = height - pad.top - pad.bottom;
  const { step, max } = niceTop(points, threshold);
  const y = (share) => pad.top + plotHeight * (1 - share / max);
  const band = plotWidth / Math.max(points.length, 1);
  const barWidth = Math.min(46 * unit, band * 0.5);
  const every = Math.max(1, Math.ceil(points.length / Math.max(1, Math.floor(plotWidth / (56 * unit)))));
  const labelEvery = Math.max(1, Math.ceil((LABEL_WIDTH * unit) / Math.max(band, 1)));
  const ticks = [];
  for (let value = 0; value <= max + 1e-9; value += step) ticks.push(value);
  const text = { fontSize: "0.875rem" };
  const shown = hover != null ? points[hover] : null;

  return (
    <div ref={box} className="relative w-full" style={{ height }}>
      {size.width > 0 && (
        <svg width={size.width} height={height} role="img" aria-label={`Share of records changed per extraction; the ${formatShare(threshold)} line is the most that may be out of date at the next extraction`}>
          {ticks.map((value) => (
            <g key={value}>
              <line x1={pad.left} x2={pad.left + plotWidth} y1={y(value)} y2={y(value)} strokeWidth={1}
                className={value === 0 ? "stroke-[#d4d4d8] dark:stroke-[#52525b]" : "stroke-[#f0f0f1] dark:stroke-line-dark"} />
              <text x={pad.left - 6 * unit} y={y(value)} dy="0.32em" textAnchor="end" style={text} className="fill-gray-500 tabular-nums dark:fill-muted-dark">
                {formatShare(value).replace(".0%", "%")}
              </text>
            </g>
          ))}
          {points.map((point, index) => {
            const center = pad.left + band * (index + 0.5);
            const top = y(point.share);
            const active = hover === index;
            return (
              <g key={point.key}>
                {point.share > 0 && (
                  <path d={columnPath(center - barWidth / 2, top, barWidth, pad.top + plotHeight - top, 4 * unit)} fill={active ? BAR_HOVER : BAR} />
                )}
                {index % every === 0 && (
                  <text x={center} y={pad.top + plotHeight + 20 * unit} textAnchor="middle" style={text} className="fill-gray-500 dark:fill-muted-dark">
                    {shortDay(point.when)}
                  </text>
                )}
              </g>
            );
          })}
          <line x1={pad.left} x2={pad.left + plotWidth} y1={y(threshold)} y2={y(threshold)} strokeDasharray="5 4" strokeWidth={1.5} className="stroke-gray-500 dark:stroke-muted-dark" />
          <text x={pad.left + plotWidth + 6 * unit} y={y(threshold)} dy="0.32em" style={text} className="fill-gray-600 dark:fill-muted-dark">
            {formatShare(threshold).replace(".0%", "%")} limit
          </text>
          {/* The values, over the dashed line: a halo in the card's colour keeps one near it readable */}
          {points.map((point, index) => (points.length - 1 - index) % labelEvery === 0 && (
            <text
              key={point.key}
              x={pad.left + band * (index + 0.5)}
              y={y(point.share) - 6 * unit}
              textAnchor="middle"
              strokeWidth={3 * unit}
              strokeLinejoin="round"
              style={{ ...text, paintOrder: "stroke" }}
              className="fill-ink stroke-white font-bold tabular-nums dark:fill-white dark:stroke-surface-dark"
            >
              {formatShare(point.share)}
            </text>
          ))}
          {/* Hit areas: the whole column slot, bigger than the column; also reachable by keyboard */}
          {points.map((point, index) => (
            <rect
              key={point.key}
              x={pad.left + band * index}
              y={pad.top}
              width={band}
              height={plotHeight}
              fill="transparent"
              tabIndex={0}
              aria-label={`${shortDay(point.when)}: ${formatShare(point.share)} changed`}
              onPointerEnter={() => setHover(index)}
              onPointerLeave={() => setHover(null)}
              onFocus={() => setHover(index)}
              onBlur={() => setHover(null)}
              className="cursor-default outline-none"
            />
          ))}
        </svg>
      )}
      {/* The submissions chart's tooltip (admin-chart-tip), above the hovered column and its value */}
      {shown && (
        <span
          className="admin-chart-tip" role="tooltip"
          style={{ left: pad.left + band * (hover + 0.5), top: y(shown.share) - 28 * unit, bottom: "auto", transform: "translate(-50%, -100%)" }}
        >
          <strong>{formatShare(shown.share)} changed</strong>
          <span>{formatNumber(shown.changes)} of {formatNumber(shown.records)} records</span>
          <span>{formatDateTime(shown.when)}</span>
          {shown.decision?.interval_after != null && (
            <span>
              Next interval: {shown.decision.interval_before === shown.decision.interval_after
                ? shown.decision.interval_after
                : `${shown.decision.interval_before ?? "—"} → ${shown.decision.interval_after}`} days
            </span>
          )}
        </span>
      )}
    </div>
  );
}
