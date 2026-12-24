import { PlaceCardBody } from "../map/MapPlaces";
import "../../styles/map.css";

function AnswerPlaces({ places, onOpenPlace }) {
  if (!places.length) return null;
  return (
    <ul className="answer-places" aria-label="Places in this answer">
      {places.map((place) => (
        <li key={place.id} className="map-place-card is-inline">
          <PlaceCardBody place={place} actions={false} onOpen={() => onOpenPlace?.(place.id)} />
        </li>
      ))}
    </ul>
  );
}

export default AnswerPlaces;
