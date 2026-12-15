// round / reveal / results — they RENDER, they do not SEND.
//
// That split is the boundary of this pass, and it is drawn where the protocol allows it: everything
// below is a field the server already puts on the wire, so rendering it verifies the wire rather
// than inventing a screen. The price input is a marked stub in the page; nothing here fakes a
// response, because a fake response is how a client passes while the server is wrong.
//
// The map lives here too, and it is the only part of the client that talks to a third party
// (tiles). See TILE_URL below for what that costs.

import { $, BOARD_EMPTY, boardUnavailable, countdown, czk, facts } from "./ui.js";

// One constant to swap, because this line is a licence decision and not a preference: the OSM
// Foundation's tile-usage policy rules its public tile server out for production and heavy traffic,
// so this is fine for `uvicorn --reload` on a laptop and wrong for a deployed game. For anything
// real, point it at a keyed provider (MapTiler, Carto, Mapbox) or self-hosted tiles — the URL
// template and the attribution string change together, and Leaflet's attribution control stays on.
const TILE_URL = "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png";
const TILE_ATTRIBUTION = "© <a href=\"https://www.openstreetmap.org/copyright\">OpenStreetMap</a> contributors";

// Leaflet is a vendored classic script (src/static/js/leaflet.js), so it arrives as the global `L`.
// Reading it lazily rather than at module load means a blocked or missing leaflet.js degrades the
// map into a sentence instead of throwing and taking the whole page down with it.
const leaflet = () => window.L ?? null;

let map = null;                 // ONE map for the whole game, reused per round
let pin = null;
let pending = null;             // the listing waiting to be plotted, set by renderRound

export function renderRound(data) {
  const listing = data.listing ?? {};
  pending = listing;

  $("listingName").textContent = listing.name ?? "—";
  $("roundNo2").textContent = `${data.round_no}/${data.rounds_total}`;

  facts("listingFacts", [
    ["City", listing.city],
    ["Neighbourhood", listing.neighbourhood],
    ["Property type", listing.property_type],
    ["Room type", listing.room_type],
    ["Capacity", listing.accommodates],
    ["Bedrooms", listing.bedrooms],
    ["Beds", listing.beds],
    ["Bathrooms", listing.bathrooms],
    ["Rating", listing.rating],
    ["Reviews", listing.reviews_count],
    // There is deliberately no "price" row and no row keyed by anything the server did not send.
    // ListingPublic has no price FIELD, and this list is the client's side of that wall (#L127).
  ]);

  setGallery(data.photos ?? [], listing.name ?? "this listing");
  $("guessCount").textContent = "0/?";
}

// Called by room.js AFTER panel("round"), and the order is the whole reason it is a separate
// function: Leaflet measures its container when the map is created, and the round panel is `hidden`
// until that switch. A map created inside a hidden element gets 0×0 and renders as a grey box that
// never recovers on its own — hence invalidateSize() below, which tells Leaflet its box is real now.
export function showMap() {
  const listing = pending ?? {};
  const L = leaflet();
  const hasCoords = listing.latitude !== null && listing.latitude !== undefined
                 && listing.longitude !== null && listing.longitude !== undefined;

  if (!L || !hasCoords) {
    // Two different reasons for the same honest sentence. `latitude` is nullable on ListingPublic and
    // real listings have none; and a vendored script can still fail to load. Neither earns a grey
    // rectangle or a spinner (#L307).
    $("map").hidden = true;
    const fallback = $("mapFallback");
    fallback.hidden = false;
    fallback.textContent = !L
      ? "Map unavailable — Leaflet did not load (its script is served from /static/js/leaflet.js)."
      : "No location for this listing — the server sends no coordinates for it.";
    return;
  }

  $("map").hidden = false;
  $("mapFallback").hidden = true;
  const at = [listing.latitude, listing.longitude];
  $("mapNote").textContent = `Marker is up to ~110 m from the door on purpose — the server rounds ` +
                             `coordinates to three decimals, and a precise pin would let a player ` +
                             `zoom in and read the price off the street.`;

  if (!map) {
    map = L.map("map", {
      zoomControl: true,
      scrollWheelZoom: false,     // scrolling the page must not pan the map, especially on a phone
      maxZoom: 15,                // #L127 again, geometrically: the map is "which side of the river",
                                  // not a locator. Capping the zoom is what makes the rounding stick.
    });
    L.tileLayer(TILE_URL, { attribution: TILE_ATTRIBUTION, maxZoom: 19 }).addTo(map);
  }

  map.setView(at, 13);
  if (pin) {
    pin.setLatLng(at);            // same map, new round — a second L.map() on this div would throw
  } else {
    // circleMarker, not marker: the default marker resolves its icon URLs relative to leaflet.css,
    // which breaks the moment the CSS is served from somewhere without images/ beside it. This is
    // pure SVG, so there is no asset path to get wrong.
    pin = L.circleMarker(at, { radius: 9, color: "#ff6b4a", weight: 2, fillOpacity: 0.55 }).addTo(map);
  }
  // Leaflet writes STRING popup content with `innerHTML`, and this text comes out of the database, so
  // it goes in as an element and `textContent` does the escaping. The one HTML sink in this client.
  const label = document.createElement("div");
  label.textContent = listing.neighbourhood || listing.name || "this listing";
  pin.bindPopup(label);

  map.invalidateSize();
}

// ---- the gallery -------------------------------------------------------------------
//
// `round_started.photos` is a list of {image_url, display_order} and nothing else — that exact key
// set is asserted in test_no_price_leak.py — so there is no caption, no dimensions and no id to
// work with. display_order is the column that says which image is the cover, which is why the list
// is sorted by it here rather than displayed in the order the SQL rows happened to arrive in
// (test_draw_listings.py has a test for that order surviving a reconnect; this is its far end).

let gallery = [];
let shown = 0;
let subject = "this listing";

const wrap = (index, count) => (index + count) % count;   // the strip wraps; a round card is short

function setGallery(photos, name) {      // not exported: only renderRound has the data to feed it
  gallery = [...photos].sort((a, b) => a.display_order - b.display_order);
  shown = 0;
  subject = name;
  showPhoto();
}

function showPhoto() {
  const box = $("photoBox"), img = $("photoImg"), fallback = $("photoFallback");

  if (!gallery.length) {
    // Common, not exceptional: the draw is a LEFT JOIN and the live DB has photoless listings
    // (test_draw_listings.py keeps that branch alive on purpose), so "no photos" is a real state.
    box.hidden = true;
    fallback.hidden = false;
    fallback.textContent = "no photos for this listing";
    return;
  }

  box.hidden = false;
  fallback.hidden = true;
  const photo = gallery[shown];

  // Assigned, not added, so a new round cannot accumulate handlers. A URL that does not resolve is
  // said out loud: the dev DB's bucket is not necessarily reachable from whoever is playing, and a
  // broken-image glyph reads like the game is broken rather than like one file is missing.
  img.onerror = () => {
    img.hidden = true;
    fallback.hidden = false;
    fallback.textContent = `Photo ${shown + 1} of ${gallery.length} did not load — the URL arrived ` +
                           `on the wire, the bucket did not.`;
  };
  img.onload = () => { img.hidden = false; };
  img.src = photo.image_url;
  img.alt = `${subject} — photo ${shown + 1} of ${gallery.length}`;

  $("photoCount").textContent = `${shown + 1} / ${gallery.length}`;
  const many = gallery.length > 1;
  $("photoPrev").hidden = $("photoNext").hidden = !many;   // no buttons that do nothing

  const next = gallery[wrap(shown + 1, gallery.length)];
  if (next) new Image().src = next.image_url;              // the next tap should not have to wait
}

// Wired once, at module load. room.html loads this module at the end of <body>, so the nodes exist;
// re-wiring per round would stack handlers on the same buttons.
$("photoPrev").onclick = () => { shown = wrap(shown - 1, gallery.length); showPhoto(); };
$("photoNext").onclick = () => { shown = wrap(shown + 1, gallery.length); showPhoto(); };

document.addEventListener("keydown", (event) => {
  if (document.body.dataset.section !== "round" || gallery.length < 2) return;
  const tag = event.target?.tagName;
  // The guess field is the next pass; arrows belong to the photos, not to a half-typed price.
  if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
  if (event.key === "ArrowLeft") { shown = wrap(shown - 1, gallery.length); showPhoto(); }
  if (event.key === "ArrowRight") { shown = wrap(shown + 1, gallery.length); showPhoto(); }
});

// Swipe, because the wireframes include a phone and a phone has no arrow keys. The vertical delta is
// checked so scrolling past the card does not flip a photo.
let touchFrom = null;
$("photoBox").addEventListener("touchstart", (event) => {
  const t = event.changedTouches[0];
  touchFrom = { x: t.clientX, y: t.clientY };
}, { passive: true });
$("photoBox").addEventListener("touchend", (event) => {
  if (!touchFrom || gallery.length < 2) return;
  const t = event.changedTouches[0];
  const dx = t.clientX - touchFrom.x, dy = t.clientY - touchFrom.y;
  touchFrom = null;
  if (Math.abs(dx) < 40 || Math.abs(dx) < Math.abs(dy)) return;      // a scroll, not a swipe
  shown = wrap(shown + (dx < 0 ? 1 : -1), gallery.length);
  showPhoto();
});

export function guessCount(data) {
  // Two numbers and never a value (#L127): `of` is CONNECTED players, so it can fall when somebody
  // drops, which is the difference between "waiting for 1" and "waiting for a ghost" (trap 6).
  $("guessCount").textContent = `${data.n}/${data.of}`;
}

export function renderReveal(data) {
  $("actualPrice").textContent = czk(data.actual_price);
  // The reveal's own wording, passed in because ui.js does not know which clock it is painting: the
  // sentence in room.html is "Next round ___", so the number arrives with "in" in front of it.
  countdown(data.deadline_ms, $("revealCountdown"),
            { tick: (seconds) => `in ${seconds}`, closed: "opens any moment" });
  $("resultsRows").replaceChildren(...(data.results ?? []).map((row) => {
    const tr = document.createElement("tr");
    for (const cell of [row.display_name, `${czk(row.guess)} CZK`,
                        `${Number(row.error_pct).toFixed(1)} %`, `+${row.points}`]) {
      const td = document.createElement("td");
      td.textContent = cell;
      tr.append(td);
    }
    return tr;
  }));
}

export function renderResults(data) {
  $("standingsRows").replaceChildren(...(data.standings ?? []).map((row) => {
    const li = document.createElement("li");
    li.textContent = `${row.display_name} — ${row.score} pts`;
    return li;
  }));
  // #L255: a lost write is declared, not hidden. Guests see "not saved" because nothing is.
  $("persisted").textContent = data.persisted
    ? "Saved to the global leaderboard."
    : "Not saved — the server reported persisted=false, so these standings exist only on this screen.";
}

// The results-screen half of the leaderboard. `landing.js` renders the same rows as table cells on the
// landing page; the shapes differ because the two templates differ, and the shared sentences come from
// ui.js so they cannot drift. See BOARD_EMPTY there.
const mutedRow = (element, text) => Object.assign(element, { className: "muted", textContent: text });

export function renderLeaderboard(rows) {
  const list = rows.map((row) => {
    const li = document.createElement("li");
    li.textContent = `${row.username} — ${row.global_score} pts`;
    return li;
  });
  $("leaderboardRows").replaceChildren(...(list.length
    ? list : [mutedRow(document.createElement("li"), BOARD_EMPTY)]));
}

export function leaderboardUnavailable(message) {
  $("leaderboardRows").replaceChildren(mutedRow(document.createElement("li"), boardUnavailable(message)));
}
