import { lazy, Suspense, useState } from "react";
import { LoaderCircle, GraphStar, MapPinned, PlayCircle, X } from "lucide-react";
import KnowledgeGraphEvidence from "./KnowledgeGraphEvidence";
import KnowledgeGraphSkeleton from "./KnowledgeGraphSkeleton";
import ExplanationMapSkeleton from "./ExplanationMapSkeleton";

// The ArcGIS SDK is large, so it loads only when a map is opened.
const MapPreview = lazy(() => import("../map/MapPreview"));
import { hasMapView } from "../../services/mapPresentation";
import { cinematicScenes, hasCinematic, tourScenes } from "../../services/cinematicScript";
import { fetchTourScript } from "../../api/chatApi";
import { narrator } from "../../services/narrator";
import { voicePreference } from "../../services/voice";
import "../../styles/explanation.css";

// The longest the tour waits for its first spoken line; after that it starts and the line follows when ready.
const FIRST_LINE_WAIT_MS = 12000;
const waitFor = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function AIExplanationPanel({ tabs, chatId = null, messageId = null, mapImage, mapData, graphData, graphPending = false, darkMode = false, focusedPlace = null, onClose }) {
  const showMap = tabs.includes("map");
  const showKnowledge = tabs.includes("knowledge");
  const [selectedTab, setSelectedTab] = useState(tabs[0]);
  const [seenFocus, setSeenFocus] = useState(null);
  if (focusedPlace && focusedPlace.count !== seenFocus) {
    setSeenFocus(focusedPlace.count);
    if (showMap) setSelectedTab("map");
  }
  const activeTab = tabs.includes(selectedTab) ? selectedTab : tabs[0];
  const displayedMapImage = mapImage;
  const [settledMapImage, setSettledMapImage] = useState(null);
  const isMapLoading = Boolean(displayedMapImage) && settledMapImage !== displayedMapImage;
  const interactiveMap = hasMapView(mapData);
  const [playRequest, setPlayRequest] = useState(0);
  const [script, setScript] = useState(null);
  const [preparing, setPreparing] = useState(false);

  // The first Play asks for the tour's words tied to the question; if that fails, the app's own wording plays.
  // The map opens the tour only once its first line can be heard, so the voice starts with it.
  const playTour = async () => {
    if (preparing) return;
    setPreparing(true);
    let words = script;
    if (words === null && chatId != null && messageId != null) {
      const ids = cinematicScenes(mapData).map((scene) => scene.id);
      words = await fetchTourScript(chatId, messageId, ids).catch(() => ({}));
      setScript(words);
    }
    const first = tourScenes(mapData, words)[0]?.narration;
    if (first && voicePreference() && narrator.isSupported()) {
      await Promise.race([narrator.prepare(first), waitFor(FIRST_LINE_WAIT_MS)]);
    }
    setPreparing(false);
    setPlayRequest((count) => count + 1);
  };

  return (
    <aside className="ai-explanation-panel">
      <div className="explanation-header">
        <div className="explanation-tabs" role="tablist" aria-label="Explanation evidence">
          {showMap && <button
            className={`explanation-tab ${activeTab === "map" ? "active" : ""}`}
            type="button"
            role="tab"
            aria-selected={activeTab === "map"}
            onClick={() => setSelectedTab("map")}
          >
            <MapPinned />
            <span>Map</span>
          </button>}

          {showKnowledge && <button
            className={`explanation-tab ${activeTab === "knowledge" ? "active" : ""}`}
            type="button"
            role="tab"
            aria-selected={activeTab === "knowledge"}
            onClick={() => setSelectedTab("knowledge")}
          >
            <GraphStar />
            <span>Knowledge Graph Evidence</span>
          </button>}
        </div>

        <button
          className="close-explanation-btn"
          type="button"
          onClick={onClose}
          title="Close explanation"
        >
          <X />
        </button>
      </div>

      <div className="explanation-content">
        {activeTab === "map" ? (
          <section className="map-evidence-section" role="tabpanel">
            {interactiveMap ? (
              <Suspense fallback={<ExplanationMapSkeleton />}><MapPreview mapData={mapData} darkMode={darkMode} playRequest={playRequest} script={script} focusedPlace={focusedPlace} /></Suspense>
            ) : (
            <div className={`explanation-map-frame${displayedMapImage ? "" : " is-empty"}`}>
              {displayedMapImage && isMapLoading && <ExplanationMapSkeleton />}
              {displayedMapImage ? (
                <img
                  key={displayedMapImage}
                  className={isMapLoading ? "is-loading" : ""}
                  src={displayedMapImage}
                  alt="Map evidence"
                  onLoad={() => setSettledMapImage(displayedMapImage)}
                  onError={() => setSettledMapImage(displayedMapImage)}
                />
              ) : (
                <p>{mapData?.message || "No map is available for this response."}</p>
              )}
            </div>
            )}

            {interactiveMap && hasCinematic(mapData) && <div className="cinematic-action-row">
              <button className="play-cinematic-panel-btn" title="Watch how the answer was found on the map" type="button"
                onClick={playTour} disabled={preparing} aria-busy={preparing || undefined}>
                {preparing ? <LoaderCircle className="is-spinning" /> : <PlayCircle />}
                <span>{preparing ? "Preparing tour…" : "Play Cinematic AI"}</span>
              </button>
            </div>}
          </section>
        ) : (
          <div className="kg-evidence-panel" role="tabpanel">
            {graphPending
              ? <KnowledgeGraphSkeleton />
              : <KnowledgeGraphEvidence graphData={graphData} darkMode={darkMode} />}
          </div>
        )}
      </div>
    </aside>
  );
}

export default AIExplanationPanel;
