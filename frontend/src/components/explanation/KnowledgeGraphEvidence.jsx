import { useEffect, useRef, useState } from "react";
import { List, Minus, Plus, RotateCcw } from "lucide-react";
import {
  LABEL, PICK_MARK, detailElements, graphLegend, makeRoom, spreadOverlaps, toCytoscapeElements,
} from "../../services/graphPresentation";
import "../../styles/explanation.css";
import "../../styles/map.css";

const ZOOM_STEP = 1.25;
const ACCENT = "#ff6129";

function graphStyle(darkMode, fontFamily) {
  const line = darkMode ? "#52525b" : "#d4d4d8";
  return [
    {
      selector: "node",
      style: {
        "background-color": "data(color)",
        shape: "ellipse",
        label: "data(label)",
        color: "data(textColor)",
        "font-family": fontFamily,
        "font-size": LABEL.fontSize,
        "font-weight": 600,
        "line-height": LABEL.lineHeight / LABEL.fontSize,
        "text-valign": "center",
        "text-halign": "center",
        "text-wrap": "wrap",
        width: "data(size)",
        height: "data(size)",
        "border-width": 2,
        "border-color": darkMode ? "#181818" : "#ffffff",
      },
    },
    {
      selector: "edge",
      style: {
        width: 1.5,
        "line-color": line,
        "target-arrow-color": line,
        "target-arrow-shape": "triangle",
        "arrow-scale": 0.8,
        "curve-style": "bezier",
        label: "data(label)",
        "font-size": 10,
        "min-zoomed-font-size": 10,
        color: darkMode ? "#a1a1a1" : "#71717a",
        "text-rotation": "autorotate",
        "text-background-color": darkMode ? "#1f1f1f" : "#ffffff",
        "text-background-opacity": 1,
        "text-background-padding": 2,
      },
    },
    { selector: "node[?matched]", style: { "border-width": 4, "border-color": ACCENT } },
    {
      selector: "node.is-selected",
      style: { "border-width": 3, "border-color": darkMode ? "#fafafa" : "#18181b" },
    },
    {
      selector: "edge.is-linked",
      style: {
        width: 2,
        "line-color": ACCENT,
        "target-arrow-color": ACCENT,
        "min-zoomed-font-size": 0,
        color: darkMode ? "#fafafa" : "#18181b",
        "z-index": 10,
      },
    },
    { selector: ".is-faded", style: { opacity: 0.2 } },
    { selector: "node.is-detail", style: { "z-index": 20 } },
  ];
}

const LAYOUT = {
  name: "fcose",
  randomize: false,
  quality: "proof",
  animate: false,
  fit: false,
  idealEdgeLength: 90,
  edgeElasticity: 0.45,
  nodeRepulsion: 9000,
  nodeSeparation: 60,
  gravity: 0.3,
  numIter: 2500,
};

let fcoseRegistered = false;

const GRAPH_PADDING = 30;
const BUBBLE_MS = 300;
const MIN_ZOOM_FACTOR = 0.25;
const MAX_ZOOM_FACTOR = 4;

// Zooms to fit the given circles.
function showPoints(cy, points) {
  const box = {
    x1: Math.min(...points.map((point) => point.x - point.r)) - GRAPH_PADDING,
    x2: Math.max(...points.map((point) => point.x + point.r)) + GRAPH_PADDING,
    y1: Math.min(...points.map((point) => point.y - point.r)) - GRAPH_PADDING,
    y2: Math.max(...points.map((point) => point.y + point.r)) + GRAPH_PADDING,
  };
  const zoom = Math.max(cy.minZoom(), Math.min(cy.width() / (box.x2 - box.x1), cy.height() / (box.y2 - box.y1), cy.maxZoom()));
  const pan = { x: cy.width() / 2 - (zoom * (box.x1 + box.x2)) / 2, y: cy.height() / 2 - (zoom * (box.y1 + box.y2)) / 2 };
  cy.stop().animate({ zoom, pan }, { duration: BUBBLE_MS });
}

function KnowledgeGraphEvidence({ graphData, darkMode = false }) {
  const containerRef = useRef(null);
  const cyRef = useRef(null);
  const resetRef = useRef(null);
  const fontFamilyRef = useRef("sans-serif");
  const measureRef = useRef(undefined);
  const expandedRef = useRef(null);
  // Positions before opening, to restore on close.
  const homeRef = useRef(null);
  const [status, setStatus] = useState("loading");
  const [selectedId, setSelectedId] = useState(null);
  // The opened restaurant.
  const [expandedId, setExpandedId] = useState(null);
  const [hover, setHover] = useState(null);
  const [legendOpen, setLegendOpen] = useState(false);
  const expand = (id) => {
    expandedRef.current = id;
    setExpandedId(id);
  };
  const toggle = (id, hasDetails) => {
    const open = hasDetails && expandedRef.current !== id;
    expand(open ? id : null);
    setSelectedId(open || !hasDetails ? id : null);
  };

  useEffect(() => {
    let cancelled = false;
    let cy = null;
    // Wait for the web font too, so the text is measured in the font it is drawn in.
    Promise.all([import("cytoscape"), import("cytoscape-fcose"), document.fonts?.ready])
      .then(([{ default: cytoscape }, { default: fcose }]) => {
        if (cancelled || !containerRef.current) return;
        if (!fcoseRegistered) {
          cytoscape.use(fcose);
          fcoseRegistered = true;
        }
        fontFamilyRef.current = getComputedStyle(containerRef.current).fontFamily;
        const context = document.createElement("canvas").getContext("2d");
        context.font = `600 ${LABEL.fontSize}px ${fontFamilyRef.current}`;
        measureRef.current = (text) => context.measureText(text).width;
        cy = cytoscape({
          container: containerRef.current,
          elements: toCytoscapeElements(graphData, measureRef.current),
          style: graphStyle(false, fontFamilyRef.current),
          layout: LAYOUT,
          autounselectify: true,
          boxSelectionEnabled: false,
        });
        const spread = spreadOverlaps(cy.nodes().map((node) => ({ id: node.id(), ...node.position(), r: node.data("size") / 2 })));
        cy.nodes().positions((node) => spread.get(node.id()));
        const layoutPositions = Object.fromEntries(cy.nodes().map((node) => [node.id(), { ...node.position() }]));
        const fitGraph = () => {
          cy.minZoom(0.01);
          cy.maxZoom(10);
          cy.fit(undefined, GRAPH_PADDING);
          const fitted = cy.zoom();
          cy.minZoom(fitted * MIN_ZOOM_FACTOR);
          cy.maxZoom(Math.max(fitted * MAX_ZOOM_FACTOR, 1.5));
        };
        resetRef.current = () => {
          homeRef.current = null;
          expand(null);
          setSelectedId(null);
          cy.remove(".is-detail");
          cy.nodes().stop().positions((node) => ({ ...layoutPositions[node.id()] }));
          fitGraph();
        };
        fitGraph();
        cy.on("tap", "node", (event) => {
          const node = event.target;
          if (node.hasClass("is-detail")) {
            setSelectedId(node.id());
            return;
          }
          toggle(node.id(), node.data("details").length > 0);
        });
        cy.on("mouseover", "node", (event) => {
          const node = event.target;
          const { x, y } = node.renderedPosition();
          containerRef.current.style.cursor = "pointer";
          setHover({ x, y: y - (node.renderedHeight() / 2), name: node.data("name"), type: node.data("typeLabel"),
            pick: node.data("pick"), link: node.data("link"), opens: node.data("details").length > 0, open: expandedRef.current === node.id() });
        });
        cy.on("mouseout", "node", () => {
          containerRef.current.style.cursor = "";
          setHover(null);
        });
        cy.on("viewport", () => setHover(null));
        cy.on("tap", (event) => {
          if (event.target !== cy) return;
          expand(null);
          setSelectedId(null);
        });
        cyRef.current = cy;
        setStatus("ready");
      })
      .catch(() => {
        if (!cancelled) setStatus("error");
      });
    return () => {
      cancelled = true;
      cy?.destroy();
      cyRef.current = null;
      expandedRef.current = null;
      homeRef.current = null;
      setExpandedId(null);
      setSelectedId(null);
      setHover(null);
      resetRef.current = null;
    };
  }, [graphData]);

  useEffect(() => {
    if (status === "ready") cyRef.current?.style(graphStyle(darkMode, fontFamilyRef.current));
  }, [darkMode, status]);

  // Dragging the panel wider or narrower resizes the graph's box, which Cytoscape does not notice by itself.
  useEffect(() => {
    const container = containerRef.current;
    if (status !== "ready" || !container) return undefined;
    const observer = new ResizeObserver(() => cyRef.current?.resize());
    observer.observe(container);
    return () => observer.disconnect();
  }, [status]);

  useEffect(() => {
    const cy = cyRef.current;
    if (status !== "ready" || !cy) return;
    const opened = cy.$(".is-detail").nonempty();
    cy.remove(".is-detail");
    const home = homeRef.current ?? Object.fromEntries(cy.nodes().map((node) => [node.id(), { ...node.position() }]));
    homeRef.current = null;
    const slide = (node, position) => node.stop().animate({ position }, { duration: BUBBLE_MS, easing: "ease-out-cubic" });
    const parent = expandedId ? cy.getElementById(expandedId) : null;
    if (!parent?.nonempty()) {
      cy.nodes().forEach((node) => slide(node, home[node.id()]));
      if (opened) showPoints(cy, cy.nodes().map((node) => ({ ...home[node.id()], r: node.data("size") / 2 })));
      return;
    }
    homeRef.current = home;
    const details = detailElements(parent.data(), home[parent.id()], measureRef.current);
    const detailNodes = details.filter((element) => element.group === "nodes");
    const points = [
      ...cy.nodes().map((node) => ({ id: node.id(), ...home[node.id()], r: node.data("size") / 2 })),
      ...detailNodes.map((element) => ({ id: element.data.id, ...element.position, r: element.data.size / 2 })),
    ];
    const room = makeRoom(points, parent.id(), detailNodes.map((element) => element.data.id));
    cy.nodes().forEach((node) => slide(node, room.get(node.id())));
    cy.add(details.map((element) => (element.group === "nodes" ? { ...element, position: { ...home[parent.id()] } } : element)));
    detailNodes.forEach((element) => slide(cy.getElementById(element.data.id), element.position));
    showPoints(cy, [{ ...home[parent.id()], r: parent.data("size") / 2 },
      ...detailNodes.map((element) => ({ ...element.position, r: element.data.size / 2 }))]);
  }, [expandedId, status]);

  useEffect(() => {
    const cy = cyRef.current;
    if (status !== "ready" || !cy) return;
    cy.elements().removeClass("is-selected is-linked is-faded");
    if (!selectedId) return;
    const node = cy.getElementById(selectedId);
    node.addClass("is-selected");
    node.connectedEdges().addClass("is-linked");
    cy.elements().not(node.closedNeighborhood()).addClass("is-faded");
  }, [selectedId, expandedId, status]);

  const zoomBy = (factor) => {
    const cy = cyRef.current;
    if (cy) cy.zoom({ level: cy.zoom() * factor, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
  };
  const resetView = () => resetRef.current?.();
  const opened = graphData?.nodes?.find((node) => node.id === expandedId)?.details ?? [];
  const legend = graphLegend(graphData, opened);

  return (
    <section className="kg-evidence-section">
      <h3>Knowledge Graph Evidence</h3>

      <div className="kg-graph-box">
        <div className="kg-graph-canvas" ref={containerRef} aria-label="Knowledge graph of this answer" role="img" />
        {status === "loading" && <p className="kg-graph-status">Drawing the graph…</p>}
        {status === "error" && <p className="kg-graph-status">The graph couldn’t be drawn.</p>}
        {status === "ready" && (
          <div className="kg-zoom-controls">
            <button type="button" title="Zoom in" aria-label="Zoom in" onClick={() => zoomBy(ZOOM_STEP)}><Plus /></button>
            <button type="button" title="Zoom out" aria-label="Zoom out" onClick={() => zoomBy(1 / ZOOM_STEP)}><Minus /></button>
            <button type="button" title="Reset view" aria-label="Reset view" onClick={resetView}><RotateCcw /></button>
          </div>
        )}
        {status === "ready" && hover && (
          <div className="kg-hover-tip" style={{ left: hover.x, top: hover.y }} role="tooltip">
            <span className="kg-hover-type">{hover.link ? `${hover.link} · ${hover.type}` : hover.type}</span>
            <strong>{hover.pick ? `${PICK_MARK} ` : ""}{hover.name}</strong>
            {hover.opens && <span className="kg-hover-hint">{hover.open ? "Click to hide its details" : "Click to see its details"}</span>}
          </div>
        )}
        {status === "ready" && (
          <div className="map-controls is-bottom-left">
            <button type="button" className="map-control" title="Legend" aria-label="Legend" aria-pressed={legendOpen}
              onClick={() => setLegendOpen(!legendOpen)}><List aria-hidden="true" /></button>
            {legendOpen && (
              <div className="map-popover is-beside" role="group" aria-label="Legend">
                <p className="map-popover-title">Legend</p>
                {legend.types.map((type) => (
                  <p key={type.label} className="map-legend-row"><i style={{ background: type.color }} />{type.label}</p>
                ))}
                {legend.matched && <p className="map-legend-row"><i className="kg-legend-ring" />Matches your question</p>}
                {legend.picks && <p className="map-legend-row"><b className="kg-legend-star">{PICK_MARK}</b>Recommended</p>}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}

export default KnowledgeGraphEvidence;
