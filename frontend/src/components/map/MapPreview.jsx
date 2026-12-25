import { useEffect, useMemo, useReducer, useRef, useState } from "react";
import { X } from "lucide-react";
import esriConfig from "@arcgis/core/config.js";
import ArcGISMap from "@arcgis/core/Map.js";
import Basemap from "@arcgis/core/Basemap.js";
import Graphic from "@arcgis/core/Graphic.js";
import Circle from "@arcgis/core/geometry/Circle.js";
import Extent from "@arcgis/core/geometry/Extent.js";
import Point from "@arcgis/core/geometry/Point.js";
import * as differenceOperator from "@arcgis/core/geometry/operators/differenceOperator.js";
import * as labelPointOperator from "@arcgis/core/geometry/operators/labelPointOperator.js";
import * as unionOperator from "@arcgis/core/geometry/operators/unionOperator.js";
import Polygon from "@arcgis/core/geometry/Polygon.js";
import FeatureLayer from "@arcgis/core/layers/FeatureLayer.js";
import GraphicsLayer from "@arcgis/core/layers/GraphicsLayer.js";
import TileLayer from "@arcgis/core/layers/TileLayer.js";
import MapView from "@arcgis/core/views/MapView.js";
import * as reactiveUtils from "@arcgis/core/core/reactiveUtils.js";
import AttributionViewModel from "@arcgis/core/widgets/Attribution/AttributionViewModel.js";
import { basemapSpec } from "../../services/mapBasemaps";
import { AREA_COLOR, CLUSTER_STOPS, MARKED_OUTLINE, RADIUS_COLOR, alternativeLine, radiusColor, areaShadeColor, areaShading, legendEntries, mapOverlays, siteLabel, overlayFacts, overlayGroups, polygonRings } from "../../services/mapOverlays";
import { mapPlaces, marksNamed } from "../../services/mapPlaces";
import { locationError, locationView, zoomView } from "../../services/mapGeometry";
import { markerImage, symbolKey, symbolLegend } from "../../services/mapSymbols";
import { CONTEXT, CONTEXT_LAYERS, contextLegend, contextName, contextRenderer, contextUrl, contextWhere } from "../../services/mapContext";
import { SCENE_MS, tourScenes } from "../../services/cinematicScript";
import { saveVoicePreference, voicePreference } from "../../services/voice";
import { answerSpeech, narrator } from "../../services/narrator";
import { CinematicBar } from "./CinematicBar";
import { applyMapCommand, initialMapState } from "../../services/mapState";
import { InfoCard, MapControls, MapCredits } from "./MapControls";
import { PlaceCard, PlacePanel } from "./MapPlaces";
import "@arcgis/core/assets/esri/themes/light/main.css";
import "../../styles/map.css";

const API_KEY = import.meta.env.VITE_ARCGIS_API_KEY || "";
if (API_KEY) esriConfig.apiKey = API_KEY;

const NEUTRAL_CENTER = [101.6067, 3.1073];
const MARKER_COLOR = "#ff6129";
const SELECTED_COLOR = "#c2410c";
const MAX_FIT_ZOOM = 16;
const CARD_HIDE_DELAY = 250;
const HIT_TEST_MS = 400;
const WGS84 = { wkid: 4326 };
const TOUR_MOVE_MS = 1600;
// One border width for the areas on a map, solid or dashed, with a white edge so it stays clear of coloured roads.
const AREA_LINE_WIDTH = 3;
const AREA_CASING_WIDTH = 6;
// Outside the asked area the map is veiled, so the area is the brightest part of a busy street map.
const MASK_COLORS = { light: [255, 255, 255, 0.55], dark: [24, 24, 24, 0.55] };
// A site map leaves room around its area; other maps fit their content closer.
const SITE_FIT = 1.6;
const FIT = 1.3;

function createBasemap(spec) {
  if (spec.style) return new Basemap({ style: { id: spec.style } });
  return new Basemap({ baseLayers: spec.tiles.map((url) => new TileLayer({ url })), referenceLayers: spec.references.map((url) => new TileLayer({ url })) });
}

function dotSymbol(selected) {
  return { type: "simple-marker", style: "circle", color: selected ? SELECTED_COLOR : MARKER_COLOR, size: selected ? 18 : 13, outline: { color: "white", width: 2 } };
}

// Places the answer names are dark orange and a little larger; the selected place is the largest.
function placeSymbol(key, selected, named = false) {
  const url = markerImage(key, selected || named ? SELECTED_COLOR : MARKER_COLOR);
  const size = selected ? 30 : named ? 26 : 22;
  return url ? { type: "picture-marker", url, width: size, height: size } : dotSymbol(selected || named);
}

function markerRenderer(places, selected) {
  const keys = [...new Set(places.map(symbolKey))];
  return {
    type: "unique-value",
    valueExpression: `IIf($feature.placeId == ${JSON.stringify(selected ?? "")}, "selected:", IIf($feature.named == "1", "named:", "")) + $feature.symbolKey`,
    defaultSymbol: dotSymbol(false),
    uniqueValueInfos: keys.flatMap((key) => [{ value: key, symbol: placeSymbol(key, false) },
      { value: `named:${key}`, symbol: placeSymbol(key, false, true) }, { value: `selected:${key}`, symbol: placeSymbol(key, true) }]),
  };
}

function markerLayer(places) {
  return new FeatureLayer({
    title: "Restaurants", geometryType: "point", spatialReference: WGS84, objectIdField: "ObjectID", outFields: ["*"], popupEnabled: false,
    fields: [{ name: "ObjectID", type: "oid" }, { name: "placeId", type: "string" }, { name: "symbolKey", type: "string" },
      { name: "named", type: "string" }],
    source: places.map((place, index) => new Graphic({ geometry: { type: "point", longitude: place.longitude, latitude: place.latitude },
      attributes: { ObjectID: index + 1, placeId: place.id, symbolKey: symbolKey(place), named: place.named ? "1" : "0" } })),
    renderer: markerRenderer(places, null),
  });
}

// Other areas the answer suggests are dashed orange outlines; the areas it is about are filled.
function areaSymbol(overlay, overlays) {
  if (overlay.properties?.alternative) return { type: "simple-fill", color: `${AREA_COLOR}14`,
    outline: { color: AREA_COLOR, width: AREA_LINE_WIDTH, style: alternativeLine(overlay, overlays) } };
  const fill = areaShadeColor(overlay, areaShading(overlays)) ?? `${AREA_COLOR}1a`;
  return { type: "simple-fill", color: fill, outline: { color: AREA_COLOR, width: AREA_LINE_WIDTH } };
}

// One polygon from all of a shape's parts, with the shared borders dissolved.
function dissolved(geometry) {
  const parts = geometry.type === "MultiPolygon" ? geometry.coordinates : [geometry.coordinates];
  const polygons = parts.map((rings) => new Polygon({ rings, spatialReference: WGS84 }));
  return polygons.length > 1 ? unionOperator.executeMany(polygons) : polygons[0];
}

// The veil over everything but the site's areas (or all of PJ); null on other maps.
function maskGraphic(overlays, darkMode) {
  const sites = overlays.filter((overlay) => overlay.kind === "area" && (overlay.properties?.named || overlay.properties?.whole))
    .map((overlay) => overlay.properties?.whole ? dissolved(overlay.geometry) : new Polygon({ rings: polygonRings(overlay.geometry), spatialReference: WGS84 }));
  if (!sites.length) return null;
  const world = new Polygon({ rings: [[[-180, -85], [-180, 85], [180, 85], [180, -85], [-180, -85]]], spatialReference: WGS84 });
  const outside = differenceOperator.execute(world, sites.length > 1 ? unionOperator.executeMany(sites) : sites[0]);
  return outside ? new Graphic({ geometry: outside, symbol: { type: "simple-fill", color: MASK_COLORS[darkMode ? "dark" : "light"], outline: { width: 0 } } }) : null;
}

function areaGraphics(overlays, darkMode = false) {
  const shapes = [];
  const names = [];
  const casing = darkMode ? MARKED_OUTLINE : "white";
  for (const overlay of overlays.filter((item) => item.kind === "area")) {
    const { alternative, rank, whole } = overlay.properties ?? {};
    // A question about all of PJ shows PJ as one faint region under the named areas, without a label.
    if (whole) {
      const region = dissolved(overlay.geometry);
      const attributes = { overlayId: overlay.id, whole: true };
      shapes.push(new Graphic({ geometry: region, attributes, symbol: { type: "simple-fill", color: [0, 0, 0, 0], outline: { color: casing, width: AREA_CASING_WIDTH - 2 } } }),
        new Graphic({ geometry: region, attributes, symbol: { type: "simple-fill", color: `${AREA_COLOR}0d`, outline: { color: AREA_COLOR, width: AREA_LINE_WIDTH - 1 } } }));
      continue;
    }
    const polygon = { type: "polygon", rings: polygonRings(overlay.geometry), spatialReference: WGS84 };
    const shape = new Graphic({ geometry: polygon, attributes: { overlayId: overlay.id, aside: Boolean(alternative) }, symbol: areaSymbol(overlay, overlays) });
    shapes.push(new Graphic({ geometry: polygon, attributes: shape.attributes,
      symbol: { type: "simple-fill", color: [0, 0, 0, 0], outline: { color: casing, width: AREA_CASING_WIDTH } } }), shape);
    // The asked area (no rank) is named first, then areas by rank, then the others.
    const text = siteLabel(overlay, overlays);
    names.push(new Graphic({ geometry: labelPointOperator.execute(shape.geometry),
      attributes: { overlayId: overlay.id, priority: Number.isInteger(rank) ? rank : alternative ? 100 : 0, text },
      symbol: { type: "text", text, color: AREA_COLOR, haloColor: "white", haloSize: 1.5, font: { size: alternative ? 9 : 11, weight: alternative ? "normal" : "bold" } } }));
  }
  return { shapes, names };
}

// Area names sit above the markers. Where two would overlap, the higher-priority one stays and the other hides until
// zooming in gives it room. Sizes are estimates for the 11px bold label font.
const LABEL_CHAR_PX = 6.6;
const LABEL_HEIGHT_PX = 16;

function declutterNames(view, names) {
  const kept = [];
  for (const name of [...names].sort((a, b) => a.attributes.priority - b.attributes.priority)) {
    const point = view.toScreen(name.geometry);
    if (!point) continue;
    const half = (name.attributes.text.length * LABEL_CHAR_PX) / 2 + 4;
    const y = point.y - ((name.symbol?.yoffset ?? 0) * 4) / 3;
    const box = { left: point.x - half, right: point.x + half, top: y - LABEL_HEIGHT_PX / 2, bottom: y + LABEL_HEIGHT_PX / 2 };
    const clash = kept.some((other) => box.left < other.right && other.left < box.right && box.top < other.bottom && other.top < box.bottom);
    name.visible = !clash;
    if (!clash) kept.push(box);
  }
}

function contextLayer(layer) {
  return new FeatureLayer({ url: contextUrl(layer), title: layer.title, definitionExpression: contextWhere(layer), renderer: contextRenderer(layer),
    opacity: layer.opacity, minScale: layer.minScale ?? 0, copyright: CONTEXT.copyright, outFields: [CONTEXT.field, CONTEXT.name_field], popupEnabled: false, visible: false });
}

// Each search centre is named on the map, above its pin, like an area.
function radiusGraphics(overlays) {
  const shapes = [];
  const names = [];
  for (const overlay of overlays.filter((item) => item.kind === "radius")) {
    const [longitude, latitude] = overlay.geometry.coordinates;
    const center = { type: "point", longitude, latitude };
    const color = radiusColor(overlay, overlays);
    const radius = overlay.properties?.radius_m;
    if (radius > 0) shapes.push(new Graphic({ geometry: new Circle({ center, radius, radiusUnit: "meters", geodesic: true }), attributes: { overlayId: overlay.id },
      symbol: { type: "simple-fill", color: `${color}14`, outline: { color, width: 1.5, style: "dash" } } }));
    shapes.push(new Graphic({ geometry: center, attributes: { overlayId: overlay.id }, symbol: { type: "simple-marker", color, size: 12, outline: { color: "white", width: 2 } } }));
    names.push(new Graphic({ geometry: center, attributes: { overlayId: overlay.id, priority: -1, text: overlay.label },
      symbol: { type: "text", text: overlay.label, color, haloColor: "white", haloSize: 1.5, yoffset: 12, font: { size: 11, weight: "bold" } } }));
  }
  return { shapes, names };
}

function hotspotLayer(overlays) {
  const chosen = overlays.filter((overlay) => overlay.kind === "clusters");
  const points = chosen.flatMap((overlay) => overlay.geometry.coordinates);
  if (!points.length) return null;
  return new FeatureLayer({
    title: chosen[0].label, geometryType: "point", spatialReference: WGS84, objectIdField: "ObjectID",
    fields: [{ name: "ObjectID", type: "oid" }], popupEnabled: false,
    source: points.map(([longitude, latitude], index) => new Graphic({ geometry: { type: "point", longitude, latitude }, attributes: { ObjectID: index + 1 } })),
    renderer: { type: "heatmap", radius: 24, maxDensity: 0.01, minDensity: 0, colorStops: CLUSTER_STOPS },
  });
}

function graphicsExtent(graphics) {
  return graphics.map((graphic) => graphic.geometry).filter(Boolean)
    .map((geometry) => geometry.extent ?? new Extent({ xmin: geometry.x, ymin: geometry.y, xmax: geometry.x, ymax: geometry.y, spatialReference: geometry.spatialReference }))
    .reduce((all, next) => (all ? all.union(next) : next), null);
}

// A site map zooms to the areas the answer names; the other areas it suggests may sit at the edges or off screen.
async function fitToContent(view, layers, motion = { animate: false }) {
  const shown = layers.areas.graphics.toArray();
  const site = shown.filter((graphic) => !graphic.attributes?.aside);
  const onSite = site.length < shown.length && site.length > 0 || Boolean(layers.mask.graphics.length);
  const extent = onSite && site.length
    ? graphicsExtent(site)
    : graphicsExtent([...layers.markers.source.toArray(), ...shown, ...layers.radius.graphics.toArray()]);
  if (!extent) return;
  const whole = shown.some((graphic) => graphic.attributes?.whole);
  await view.goTo(extent.width || extent.height ? extent.expand(onSite && !whole ? SITE_FIT : FIT) : { target: extent.center, zoom: MAX_FIT_ZOOM }, motion).catch(() => {});
  if (view.zoom > MAX_FIT_ZOOM) view.zoom = MAX_FIT_ZOOM;
}

// Where the map goes for a tour scene; null means the whole answer.
function sceneTarget(layers, focus) {
  const shapes = (layer, id) => layer.graphics.toArray().filter((graphic) => graphic.geometry?.type === "polygon"
    && (id ? graphic.attributes?.overlayId === id : !graphic.attributes?.aside));
  const around = (graphics, factor) => {
    const extent = graphicsExtent(graphics);
    return extent ? extent.expand(factor) : null;
  };
  switch (focus.type) {
    case "areas": return around(shapes(layers.areas), 1.3);
    case "area": return around(shapes(layers.areas, focus.id), 1.6);
    case "radius": {
      const circle = around(shapes(layers.radius, focus.id), 1.25);
      const centre = layers.radius.graphics.toArray().find((graphic) => graphic.geometry?.type === "point");
      return circle ?? (centre ? { target: centre.geometry, zoom: 15 } : null);
    }
    case "place": {
      const marker = layers.markers.source.find((graphic) => graphic.attributes.placeId === focus.id);
      return marker ? { target: marker.geometry, zoom: 16 } : null;
    }
    default: return null;
  }
}

function prefersStillMotion() {
  return Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
}

// A hit test that has not answered within HIT_TEST_MS counts as a miss, so a slow frame never freezes the hover.
async function hitAt(view, layer, event, key) {
  const late = new Promise((resolve) => setTimeout(() => resolve(null), HIT_TEST_MS));
  const hit = await Promise.race([view.hitTest(event, { include: [].concat(layer) }).catch(() => null), late]);
  return hit?.results.find((result) => result.graphic?.attributes?.[key])?.graphic ?? null;
}

function MapPreview({ mapData, darkMode = false, playRequest = 0, script = null, focusedPlace = null }) {
  const container = useRef(null);
  const viewRef = useRef(null);
  const layersRef = useRef(null);
  const hideTimer = useRef(null);
  const [state, dispatch] = useReducer(applyMapCommand, mapData, initialMapState);
  const [failure, setFailure] = useState(null);
  const [hover, setHover] = useState(null);
  const [tip, setTip] = useState(null);
  const [info, setInfo] = useState(null);
  const [credits, setCredits] = useState("");
  const [locating, setLocating] = useState(false);
  const [locateError, setLocateError] = useState(null);
  const places = useMemo(() => mapPlaces(mapData), [mapData]);
  const overlays = useMemo(() => mapOverlays(mapData), [mapData]);
  const groups = useMemo(() => overlayGroups(mapData), [mapData]);
  const scenes = useMemo(() => tourScenes(mapData, script), [mapData, script]);
  const handledPlay = useRef(playRequest);
  const [voiceOn, setVoiceOn] = useState(voicePreference);
  const voiceWorks = narrator.isSupported();
  const contextOn = CONTEXT_LAYERS.filter((layer) => state.visible[layer.id] === true).map((layer) => layer.id).join(",");
  const legend = useMemo(() => {
    const markers = symbolLegend(places).map(({ key, label }) => ({
      id: `places:${key}`, color: MARKER_COLOR, icon: markerImage(key, MARKER_COLOR), label }));
    const context = CONTEXT_LAYERS.filter((layer) => contextOn.split(",").includes(layer.id)).flatMap(contextLegend);
    const named = marksNamed(places) ? [{ id: "places:named", color: SELECTED_COLOR, label: "Named in the answer" }] : [];
    return [...markers, ...named, ...legendEntries(mapData), ...context];
  }, [places, mapData, contextOn]);
  // A failure belongs to the result it happened on; the next result gets a fresh try.
  const error = failure?.places === places ? failure.message : null;
  const hovered = hover && places.find((place) => place.id === hover.id);
  const scene = state.tour ? scenes[state.tour.scene] : null;
  const tourPlace = scene?.focus.type === "place" ? scene.focus.id : null;
  // The tour opens each place's details tab; "back" hides it for that place only.
  const [hiddenTourPlace, setHiddenTourPlace] = useState(null);
  const tourPanel = Boolean(tourPlace) && hiddenTourPlace !== tourPlace;
  // Market maps list the concept's competitors.
  const title = mapData?.tour === "market" ? "Main competitors" : "Places on this map";

  useEffect(() => dispatch({ type: "load", mapData }), [mapData]);

  const handledFocus = useRef(null);
  useEffect(() => {
    if (!focusedPlace || focusedPlace.count === handledFocus.current) return;
    handledFocus.current = focusedPlace.count;
    setHover(null);
    setInfo(null);
    dispatch({ type: "select_place", id: focusedPlace.id });
  }, [focusedPlace]);

  useEffect(() => {
    let view = null;
    let attribution = null;
    const keepCard = () => clearTimeout(hideTimer.current);
    const dropCard = () => {
      clearTimeout(hideTimer.current);
      hideTimer.current = setTimeout(() => setHover(null), CARD_HIDE_DELAY);
    };
    try {
      const areas = areaGraphics(overlays);
      const centres = radiusGraphics(overlays);
      const names = [...centres.names, ...areas.names];
      const context = CONTEXT_LAYERS.filter((layer) => groups.some((group) => group.id === layer.id))
        .map((layer) => [layer.id, contextLayer(layer)]);
      const layers = {
        mask: new GraphicsLayer({ title: "Around the area", graphics: [maskGraphic(overlays, false)].filter(Boolean) }),
        areas: new GraphicsLayer({ title: "Area boundaries", graphics: areas.shapes }),
        areaNames: new GraphicsLayer({ title: "Area names", graphics: areas.names }),
        radiusNames: new GraphicsLayer({ title: "Search centre names", graphics: centres.names }),
        ...Object.fromEntries(context),
        radius: new GraphicsLayer({ title: "Search radius", graphics: centres.shapes }),
        clusters: hotspotLayer(overlays),
        markers: markerLayer(places),
        you: new GraphicsLayer({ title: "Your location" }),
      };
      const map = new ArcGISMap({ layers: [layers.clusters, ...context.map(([, layer]) => layer), layers.mask, layers.areas, layers.radius, layers.markers, layers.areaNames, layers.radiusNames, layers.you].filter(Boolean) });
      // Web Mercator is set up front because the basemap arrives in a later effect, and the view would otherwise
      // take its projection from the WGS84 overlays and leave the basemap tiles blank.
      view = new MapView({ container: container.current, map, center: NEUTRAL_CENTER, zoom: 13, spatialReference: { wkid: 3857 },
        constraints: { snapToZoom: false, minZoom: 10 }, popupEnabled: false, ui: { components: [] } });
      attribution = new AttributionViewModel({ view });
      reactiveUtils.watch(() => attribution.items.toArray().map((item) => item.text).filter(Boolean).join(", "),
        (text) => setCredits([...new Set(text.split(/\s*,\s*/).filter(Boolean))].join(", ")), { initial: true });
      reactiveUtils.watch(() => view.ready && view.stationary, (still) => still && declutterNames(view, names), { initial: true });

      // Hovering a dot shows its card; the card stays while the pointer moves onto it. Only the latest pointer
      // position is checked, once per frame, so a quick move never leaves an old card behind.
      let latest = null;
      let busy = false;
      const checkHover = async () => {
        while (latest) {
          const event = latest;
          latest = null;
          const graphic = await hitAt(view, layers.markers, event, "placeId");
          const shown = context.filter(([, layer]) => layer.visible);
          const feature = !graphic && shown.length ? await hitAt(view, shown.map(([, layer]) => layer), event, CONTEXT.field) : null;
          if (latest) continue;
          const source = feature && CONTEXT_LAYERS.find((layer) => layers[layer.id] === feature.layer);
          const name = source && contextName(source, feature.attributes);
          setTip(name ? { text: name, x: event.x, y: event.y } : null);
          if (!graphic) {
            dropCard();
          } else {
            keepCard();
            const point = view.toScreen(graphic.geometry);
            setHover({ id: graphic.attributes.placeId, x: point.x, y: point.y });
          }
        }
        busy = false;
      };
      view.on("pointer-move", (event) => {
        latest = event;
        if (busy) return;
        busy = true;
        requestAnimationFrame(checkHover);
      });
      view.on(["drag", "mouse-wheel"], () => {
        dispatch({ type: "pause_tour" });
        setHover(null);
        setTip(null);
        setInfo(null);
      });
      view.on("pointer-leave", () => {
        dropCard();
        setTip(null);
      });
      view.on("click", async (event) => {
        const place = await hitAt(view, layers.markers, event, "placeId");
        if (place) {
          setHover(null);
          setInfo(null);
          return dispatch({ type: "select_place", id: place.attributes.placeId });
        }
        // The legend names each area, so a card opens only when it has figures to add.
        const shape = await hitAt(view, layers.areas, event, "overlayId");
        const overlay = shape && !shape.attributes.whole && overlays.find((item) => item.id === shape.attributes.overlayId);
        const facts = overlay ? overlayFacts(overlay.properties) : [];
        setInfo(facts.length ? { title: overlay.label, facts, x: event.x, y: event.y } : null);
      });

      viewRef.current = view;
      layersRef.current = layers;
      view.when(() => fitToContent(view, layers), (reason) => {
        console.error("Map view failed to start", reason);
        setFailure({ places, message: "The map couldn't load. Check your internet connection and try again." });
      });
    } catch (reason) {
      console.error("Map overlays could not be drawn", reason);
      queueMicrotask(() => setFailure({ places, message: "The map couldn't draw this result." }));
    }
    return () => {
      clearTimeout(hideTimer.current);
      attribution?.destroy();
      view?.destroy();
      viewRef.current = null;
      layersRef.current = null;
    };
  }, [places, overlays, groups]);

  // Area edges follow the light or dark theme without rebuilding the view.
  useEffect(() => {
    const areas = layersRef.current?.areas;
    if (!areas) return;
    areas.removeAll();
    areas.addMany(areaGraphics(overlays, darkMode).shapes);
  }, [darkMode, places, overlays]);

  // The veil follows the light or dark theme.
  useEffect(() => {
    const mask = layersRef.current?.mask;
    if (!mask) return;
    mask.removeAll();
    const graphic = maskGraphic(overlays, darkMode);
    if (graphic) mask.add(graphic);
  }, [darkMode, overlays, places]);

  useEffect(() => {
    if (viewRef.current) viewRef.current.map.basemap = createBasemap(basemapSpec(state.basemap, darkMode, API_KEY));
  }, [state.basemap, darkMode, places, overlays]);

  // A tour scene shows the shape it talks about even when its layer is off, and the markers appear only once
  // the tour reaches the places.
  useEffect(() => {
    const layers = layersRef.current;
    if (!layers) return;
    const shown = { radius: scene?.focus.type === "radius", areas: ["area", "areas"].includes(scene?.focus.type) };
    for (const group of ["areas", "radius", "clusters"]) {
      if (layers[group]) layers[group].visible = state.visible[group] !== false || Boolean(shown[group]);
    }
    for (const layer of CONTEXT_LAYERS) if (layers[layer.id]) layers[layer.id].visible = state.visible[layer.id] === true;
    layers.areaNames.visible = layers.areas.visible;
    layers.radiusNames.visible = layers.radius.visible;
    layers.markers.visible = !scene || scene.places;
  }, [state.visible, scene, places, overlays]);

  useEffect(() => {
    if (playRequest === handledPlay.current) return;
    handledPlay.current = playRequest;
    setHiddenTourPlace(null);
    setHover(null);
    setInfo(null);
    dispatch({ type: "start_tour", scenes: scenes.length });
  }, [playRequest, scenes]);

  useEffect(() => {
    const view = viewRef.current;
    const layers = layersRef.current;
    if (!scene || !view || !layers) return undefined;
    const controller = new AbortController();
    const motion = prefersStillMotion() ? { animate: false } : { duration: TOUR_MOVE_MS, easing: "in-out-cubic", signal: controller.signal };
    const target = sceneTarget(layers, scene.focus);
    if (target) view.goTo(target, motion).catch(() => {});
    else fitToContent(view, layers, motion);
    return () => controller.abort();
  }, [scene, places, overlays]);

  // Playing the tour pauses an answer being read aloud, even with the tour muted; the answer resumes where it was.
  const tourPlaying = Boolean(state.tour?.playing);
  useEffect(() => {
    if (tourPlaying) answerSpeech.pause();
  }, [tourPlaying]);

  // While playing, each scene is explained aloud and the tour moves on when the voice finishes, after the map
  // has had time to arrive. Muted, or without a browser voice, each scene shows for SCENE_MS.
  const playingScene = state.tour?.playing ? scene : null;
  useEffect(() => {
    if (!playingScene) return undefined;
    let timer = null;
    let cancelled = false;
    const startedAt = Date.now();
    const next = () => {
      if (cancelled) return;
      timer = setTimeout(() => dispatch({ type: "scene_done" }), Math.max(700, TOUR_MOVE_MS + 400 - (Date.now() - startedAt)));
    };
    // An answer read aloud takes the voice, so the tour pauses rather than going on in silence.
    const cutOff = () => dispatch({ type: "pause_tour" });
    if (!(voiceOn && voiceWorks && narrator.speak(playingScene.narration, next, { onStop: cutOff }))) {
      timer = setTimeout(() => dispatch({ type: "scene_done" }), SCENE_MS);
    }
    return () => {
      cancelled = true;
      clearTimeout(timer);
      narrator.stop("tour");
    };
  }, [playingScene, voiceOn, voiceWorks]);

  // The next line is fetched while the current one plays, so there is no gap between steps.
  const tourScene = state.tour?.scene;
  useEffect(() => {
    if (tourScene == null || !voiceOn) return;
    narrator.prepare(scenes[tourScene]?.narration);
    narrator.prepare(scenes[tourScene + 1]?.narration);
  }, [tourScene, voiceOn, scenes]);

  useEffect(() => () => narrator.stop("tour"), []);

  const toggleVoice = () => {
    saveVoicePreference(!voiceOn);
    setVoiceOn(!voiceOn);
  };

  useEffect(() => {
    if (state.fitRequest && viewRef.current && layersRef.current) fitToContent(viewRef.current, layersRef.current);
  }, [state.fitRequest]);

  useEffect(() => {
    if (!state.expanded) return undefined;
    const close = (event) => {
      if (event.key === "Escape") dispatch(state.tour ? { type: "stop_tour" } : state.selected ? { type: "close_place" } : { type: "expand_map", expanded: false });
    };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [state.expanded, state.selected, state.tour]);

  useEffect(() => {
    const view = viewRef.current;
    const layers = layersRef.current;
    if (!view || !layers) return;
    const target = layers.markers.source.find((graphic) => graphic.attributes.placeId === state.selected);
    if (target) view.goTo({ target: target.geometry, zoom: Math.max(view.zoom, 15) }).catch(() => {});
  }, [state.selected, places, overlays]);

  useEffect(() => {
    if (layersRef.current) layersRef.current.markers.renderer = markerRenderer(places, tourPlace ?? state.selected);
  }, [tourPlace, state.selected, places, overlays]);

  const zoom = (step) => zoomView(viewRef.current, step);
  // A quick fix first, since most laptops have no GPS and a precise-only request times out; a precise fix
  // replaces it when available. The faint circle shows the fix's accuracy.
  const locate = () => {
    if (locating) return;
    if (!navigator.geolocation) return setLocateError("Your browser can't share your location.");
    setLocating(true);
    setLocateError(null);
    const show = ({ coords }) => {
      const layers = layersRef.current;
      const view = viewRef.current;
      if (!layers || !view) return;
      const target = locationView(coords, view.zoom);
      const center = new Point({ longitude: target.longitude, latitude: target.latitude });
      layers.you.removeAll();
      if (target.showAccuracy) layers.you.add(new Graphic({ geometry: new Circle({ center, radius: coords.accuracy, radiusUnit: "meters", geodesic: true }),
        symbol: { type: "simple-fill", color: `${RADIUS_COLOR}1f`, outline: { color: `${RADIUS_COLOR}66`, width: 1 } } }));
      layers.you.add(new Graphic({ geometry: center, symbol: { type: "simple-marker", color: RADIUS_COLOR, size: 14, outline: { color: "white", width: 3 } } }));
      view.goTo({ center, zoom: target.zoom }).catch(() => {});
    };
    navigator.geolocation.getCurrentPosition((position) => {
      setLocating(false);
      show(position);
      if (position.coords.accuracy > 50) {
        navigator.geolocation.getCurrentPosition(show, () => {}, { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 });
      }
    }, (reason) => {
      setLocating(false);
      setLocateError(locationError(reason));
    }, { enableHighAccuracy: false, timeout: 30000, maximumAge: 60000 });
  };

  return <div className={`interactive-map${state.expanded ? " is-expanded" : ""}`}>
    <div className="map-stage">
      {error ? <div className="restaurant-map map-error" role="alert">{error}</div>
        : <div ref={container} className="restaurant-map" />}
      {!error && <MapControls state={state} groups={groups} legend={legend} locating={locating} onZoom={zoom} onLocate={locate} dispatch={dispatch} />}
      {hovered && <PlaceCard place={hovered} position={hover}
        onEnter={() => clearTimeout(hideTimer.current)} onLeave={() => setHover(null)}
        onOpen={() => { setHover(null); dispatch({ type: "select_place", id: hovered.id }); }} />}
      {info && <InfoCard info={info} onClose={() => setInfo(null)} />}
      {tip && !hovered && <p className="map-tip" style={{ left: tip.x, top: tip.y }}>{tip.text}</p>}
      {locateError && <p className="map-toast" role="status">{locateError}
        <button type="button" className="map-close" onClick={() => setLocateError(null)} aria-label="Dismiss"><X aria-hidden="true" /></button></p>}
      {!error && <MapCredits credits={credits} />}
      {!error && scene && <CinematicBar scene={scene} index={state.tour.scene} total={state.tour.scenes} playing={state.tour.playing}
        voice={voiceWorks ? voiceOn : null} onVoice={toggleVoice}
        onToggle={() => dispatch({ type: state.tour.playing ? "pause_tour" : "resume_tour" })}
        onReplay={() => dispatch({ type: "start_tour", scenes: scenes.length })}
        onStep={(step) => dispatch({ type: "tour_step", step })} onClose={() => dispatch({ type: "stop_tour" })} />}
    </div>
    {state.expanded && (!state.tour || tourPanel) && places.length > 0 && <PlacePanel places={places}
      selected={state.tour ? tourPlace : state.selected} title={title}
      onSelect={(id) => dispatch({ type: "select_place", id })}
      onBack={() => (state.tour ? setHiddenTourPlace(tourPlace) : dispatch({ type: "close_place" }))}
      onClose={() => dispatch({ type: "expand_map", expanded: false })} />}
    {mapData?.message && <p className="map-note">{mapData.message}</p>}
  </div>;
}

export default MapPreview;
