// Martin serves the tiles; the API serves study details and CSV export. Filters run client-side as
// MapLibre filter expressions over the tile properties (source, access, taxa, scientific_name, t_start, t_end).
const TILES = window.ANIMALCENTRAL_TILES || `http://${location.hostname || "localhost"}:3000`;
const COLOR = ["match", ["get", "source"], "movebank", "#c2410c", "atn", "#0369a1", "obis_otn", "#15803d",
               "team", "#be185d", "#6b7280"];
const NO_END = 4102444800; // 2100-01-01, for studies with no end date
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const map = new maplibregl.Map({
  container: "map",
  style: {
    version: 8,
    sources: { osm: { type: "raster", tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"], tileSize: 256,
                      maxzoom: 19, attribution: "© OpenStreetMap contributors" } },
    layers: [{ id: "osm", type: "raster", source: "osm" }],
  },
  center: [-74, 36],
  zoom: 4,
});
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");

function filters() {
  const sources = [...document.querySelectorAll("input[name=source]:checked")].map((i) => i.value);
  const startYear = parseInt($("start").value, 10);
  const endYear = parseInt($("end").value, 10);
  return {
    sources, species: $("species").value, access: $("access").value, startYear, endYear,
    start: Number.isFinite(startYear) ? Date.UTC(startYear, 0, 1) / 1000 : null,
    end: Number.isFinite(endYear) ? Date.UTC(endYear + 1, 0, 1) / 1000 : null,
  };
}

// Tracks, detections and density carry a source but no access, so the access filter picks sources for them: points
// only exist for downloadable public studies and for your own tags (source "team", the only private studies).
function pointSources(f) {
  if (f.access === "metadata_only") return [];
  if (f.access === "private") return f.sources.filter((s) => s === "team");
  if (f.access === "public_download") return f.sources.filter((s) => s !== "team");
  return f.sources;
}

// Species matching is exact and case-sensitive on the map; the dropdown only offers names as stored.
// kind "study": taxa is a "|"-joined string; kind "track": scientific_name is one name.
function expression(kind, f) {
  const all = ["all", ["in", ["get", "source"], ["literal", kind === "track" ? pointSources(f) : f.sources]]];
  if (f.species) {
    all.push(kind === "study"
      ? ["in", `|${f.species}|`, ["concat", "|", ["coalesce", ["get", "taxa"], ""], "|"]]
      : ["==", ["coalesce", ["get", "scientific_name"], ""], f.species]);
  }
  if (kind === "study" && f.access) all.push(["==", ["get", "access"], f.access]);
  if (f.start !== null) all.push([">=", ["coalesce", ["get", "t_end"], NO_END], f.start]);
  if (f.end !== null) all.push(["<", ["coalesce", ["get", "t_start"], 0], f.end]);
  return all;
}

const geom = (...types) => ["match", ["geometry-type"], types, true, false];
const OUTLINED = geom("Polygon", "LineString"); // polygons get an outline; degenerate extents are lines
const DOWNLOAD = ["in", ["get", "access"], ["literal", ["public_download", "private"]]]; // studies with points
const LAYERS = [
  ["study-fill", "study", geom("Polygon")],
  ["study-outline-download", "study", ["all", OUTLINED, DOWNLOAD]],
  ["study-outline-meta", "study", ["all", OUTLINED, ["!", DOWNLOAD]]],
  ["study-point", "study", geom("Point")],
  // Density cells carry the same source / scientific_name / t_start / t_end as tracks. Your own tags are never part
  // of the heat: a team's few tracks don't overdraw and are what it cares about, so they are always drawn as lines.
  ["density", "track", ["!=", ["get", "source"], "team"]],
  ["tracks", "track", ["!=", ["get", "source"], "team"]],
  ["team-tracks", "track", ["==", ["get", "source"], "team"]],
  ["detections", "track", null],
];

// Zoomed out, 16M fixes drawn as lines paint the coast solid, so a density heatmap stands in for the tracks: tracks
// fade in from zoom 9 to 10.5 as the heatmap fades out. Unticking the box brings back tracks at every zoom.
const TRACK_OPACITY = ["interpolate", ["linear"], ["zoom"], 3, 0.35, 6, 0.5, 9, 0.75];
const TRACK_OPACITY_WITH_DENSITY = ["interpolate", ["linear"], ["zoom"], 9, 0, 10.5, 0.6, 11.5, 0.75];

function applyDensity() {
  const on = $("density").checked;
  map.setLayoutProperty("density", "visibility", on ? "visible" : "none");
  // Below zoom 9 the tracks are hidden outright, not just transparent, so they cannot be clicked unseen.
  map.setLayerZoomRange("tracks", on ? 9 : 0, 24);
  map.setPaintProperty("tracks", "line-opacity", on ? TRACK_OPACITY_WITH_DENSITY : TRACK_OPACITY);
}

function apply() {
  const f = filters();
  for (const [id, kind, base] of LAYERS) {
    map.setFilter(id, base ? ["all", base, expression(kind, f)] : expression(kind, f));
  }
  updateExport();
}

const wrapLon = (x) => ((((x + 180) % 360) + 360) % 360) - 180;
const clampLat = (y) => Math.max(-90, Math.min(90, y));

function updateExport() {
  const f = filters();
  const link = $("export");
  // Points only exist for downloadable studies and your own tags, so a metadata-only view has nothing to export.
  const sources = pointSources(f);
  const empty = !sources.length;
  link.classList.toggle("disabled", empty);
  link.setAttribute("aria-disabled", String(empty));
  link.textContent = empty ? "No points to download in this view" : "Download CSV for this view";
  link.title = f.access === "metadata_only" ? "Metadata-only studies have no downloadable points." : "";
  if (empty) { link.removeAttribute("href"); return; }
  const b = map.getBounds();
  // The API wants -180..180; a box wider than the world is the whole world, and a wrapped box with
  // west > east crosses the antimeridian, which the API supports.
  const [west, east] = b.getEast() - b.getWest() >= 360 ? [-180, 180] : [wrapLon(b.getWest()), wrapLon(b.getEast())];
  const bbox = [west, clampLat(b.getSouth()), east, clampLat(b.getNorth())].map((v) => v.toFixed(4)).join(",");
  const params = new URLSearchParams({ bbox });
  sources.forEach((s) => params.append("source", s));
  if (f.species) params.set("species", f.species);
  // Same parsed integers as the map filter; blank or non-numeric input adds no date limit.
  if (Number.isFinite(f.startYear)) params.set("start", `${String(f.startYear).padStart(4, "0")}-01-01`);
  if (Number.isFinite(f.endYear)) params.set("end", `${String(f.endYear).padStart(4, "0")}-12-31`);
  link.href = `/api/export.csv?${params}`;
}

const STUDY_LAYERS = ["study-fill", "study-outline-download", "study-outline-meta", "study-point"];
const FEATURE_LAYERS = ["detections", "team-tracks", "tracks"]; // drawn above footprints, so they win clicks
const HIT = 5; // px of click tolerance either side; thin lines and dots are hard to hit exactly

// Tracks and receivers under the click, plus every footprint there. Footprints are always returned, so a study
// hidden under someone else's dense tracks can still be reached from the popup's "Also here" list.
function hitBox(point) {
  return [[point.x - HIT, point.y - HIT], [point.x + HIT, point.y + HIT]];
}

function hits(point) {
  const box = hitBox(point);
  const query = (layers) => map.queryRenderedFeatures(box, { layers });
  const seen = new Map(); // a footprint can come back once per layer and per tile; keep one per study uid
  for (const f of query(STUDY_LAYERS)) if (!seen.has(f.properties.uid)) seen.set(f.properties.uid, f.properties);
  return { features: query(FEATURE_LAYERS), studies: [...seen.values()] };
}

const fmtDate = (t) => (t === null || t === undefined ? "?" : new Date(t * 1000).toISOString().slice(0, 10));

// One line about the clicked track or receiver detection, shown above its study.
function featureNote(p) {
  const range = `${fmtDate(p.t_start)} to ${fmtDate(p.t_end)}`;
  if (p.n_detections !== undefined) {
    return `Receiver: ${p.n_detections} detections of ${p.scientific_name || "unidentified species"}, ` +
           `${p.n_individuals} animals, ${range}`;
  }
  return `Track: ${p.scientific_name || "unidentified species"}, ${p.sensor_type}, ${p.n_points} points, ${range}`;
}

// A team track also names the animal, the tag and its deployment window, from the API: tiles carry only what the
// filters need. Falls back to the plain track line if the request fails.
async function teamNote(p) {
  try {
    const r = await fetch(`/api/deployments/${encodeURIComponent(p.uid)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    const off = d.deploy_off ? d.deploy_off.slice(0, 10) : "still deployed";
    return `Your tag: ${d.animal} (${d.species || "unidentified species"}), ${d.vendor} tag ${d.tag}, ` +
           `deployed ${(d.deploy_on || "?").slice(0, 10)} to ${off}; ${p.n_points} points drawn`;
  } catch (err) {
    return featureNote(p);
  }
}

const ACCESS = { public_download: "Data downloadable", metadata_only: "Metadata only", private: "Your tags (private)" };

async function studyHtml(uid, note, others) {
  const r = await fetch(`/api/studies/${encodeURIComponent(uid)}`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const s = await r.json();
  const restricted = s.redistributable === false;
  return `<div class="popup"><h3>${esc(s.title)}</h3>
      ${note ? `<p class="note">${esc(note)}</p>` : ""}<dl>
      <dt>Source</dt><dd>${esc(s.source)}</dd>
      <dt>Access</dt><dd>${esc(ACCESS[s.access] || s.access)}</dd>
      <dt>Species</dt><dd>${esc((s.taxa || []).join(", "))}</dd>
      <dt>Dates</dt><dd>${esc((s.time_start || "").slice(0, 10))} to ${esc((s.time_end || "").slice(0, 10))}</dd>
      <dt>Contact</dt><dd>${esc(s.contact)}</dd>
      <dt>License</dt><dd>${esc(s.license)}</dd>
      <dt>Cite</dt><dd>${esc(s.citation)}</dd>
      <dt>Loaded</dt><dd>${s.n_events} points, ${s.n_flagged} flagged</dd></dl>
      ${restricted ? `<p class="warn">License restricts redistribution; excluded from export unless include_restricted.</p>` : ""}
      ${/^https?:\/\//.test(s.url || "") ? `<p><a href="${esc(s.url)}" target="_blank" rel="noopener">Open at source</a></p>` : ""}
      ${s.n_events && !restricted ? `<p><a href="/api/export.csv?study=${encodeURIComponent(uid)}">Download this study's points</a></p>` : ""}
      ${others.length ? `<p class="others">Also here: ${others.map((o) =>
        `<a href="#" data-uid="${esc(o.uid)}">${esc(o.title)}</a>`).join(", ")}</p>` : ""}</div>`;
}

let popup = null;
let latest = 0; // bumped on every render, so only the newest request may fill the popup

// Fill a popup with one study. Other studies under the click become links that swap into the same popup,
// and the study being replaced becomes a link in turn. The note (the clicked track or receiver) belongs to
// noteUid's study and is shown only while that study is in the popup. The note may be a promise (teamNote).
async function render(p, uid, note, others, noteUid = uid) {
  const ticket = ++latest;
  try {
    const html = await studyHtml(uid, uid === noteUid ? await note : "", others);
    // A newer click or "Also here" link started another fetch while this one ran; let that one win.
    if (popup !== p || ticket !== latest) return;
    p.setHTML(html);
    const title = p.getElement().querySelector("h3").textContent;
    p.getElement().querySelectorAll("a[data-uid]").forEach((a) => a.addEventListener("click", (ev) => {
      ev.preventDefault();
      const next = a.dataset.uid;
      render(p, next, note, others.filter((o) => o.uid !== next).concat([{ uid, title }]), noteUid);
    }));
  } catch (err) {
    if (popup === p && ticket === latest) p.setHTML(`<div class="popup">Could not load study details (${esc(err.message)}).</div>`);
  }
}

function showStudy(uid, lngLat, note = "", others = []) {
  popup?.remove();
  popup = new maplibregl.Popup({ maxWidth: "340px" }).setLngLat(lngLat).setHTML("Loading...").addTo(map);
  return render(popup, uid, note, others);
}

// One click handler for every layer: tracks and receivers first, otherwise all footprints under the cursor.
map.on("click", (e) => {
  const { features, studies } = hits(e.point);
  if (features.length) {
    const p = features[0].properties;
    const others = studies.filter((o) => o.uid !== p.study_uid).map((o) => ({ uid: o.uid, title: o.title }));
    showStudy(p.study_uid, e.lngLat, p.source === "team" ? teamNote(p) : featureNote(p), others);
  } else if (studies.length) {
    showStudy(studies[0].uid, e.lngLat, "", studies.slice(1).map((o) => ({ uid: o.uid, title: o.title })));
  }
});
map.on("mousemove", (e) => {
  if (!map.getLayer("detections")) return;
  // Cheaper than hits(): stop at the first layer group that has something under the cursor.
  const box = hitBox(e.point);
  const any = (layers) => map.queryRenderedFeatures(box, { layers }).length > 0;
  map.getCanvas().style.cursor = any(FEATURE_LAYERS) || any(STUDY_LAYERS) ? "pointer" : "";
});

map.on("load", async () => {
  map.addSource("studies", { type: "vector", url: `${TILES}/study_footprints` });
  map.addSource("tracks", { type: "vector", url: `${TILES}/tracks` });
  map.addSource("detections", { type: "vector", url: `${TILES}/receiver_detections` });
  const fp = { source: "studies", "source-layer": "study_footprints" };
  // The fill is invisible: dozens of overlapping receiver-array boxes stack even a 5% tint into solid colour.
  // It stays as a layer because it is what makes the inside of a footprint clickable; the outlines carry the look.
  map.addLayer({ id: "study-fill", type: "fill", ...fp, paint: { "fill-color": COLOR, "fill-opacity": 0 } });
  map.addLayer({ id: "study-outline-download", type: "line", ...fp, paint: { "line-color": COLOR, "line-width": 1.2 } });
  map.addLayer({ id: "study-outline-meta", type: "line", ...fp, paint: { "line-color": COLOR, "line-width": 1, "line-dasharray": [3, 3] } });
  map.addLayer({ id: "study-point", type: "circle", ...fp, paint: { "circle-color": COLOR, "circle-radius": 5,
    "circle-stroke-color": "#ffffff", "circle-stroke-width": 1.5,
    "circle-opacity": ["case", DOWNLOAD, 0.9, 0.35] } });
  map.addSource("density", { type: "vector", url: `${TILES}/event_density` });
  map.addLayer({ id: "density", type: "heatmap", source: "density", "source-layer": "event_density", maxzoom: 11,
    paint: {
      // A cell can hold one fix or a million: weigh by log so one busy colony does not wash out everything else.
      // Cells are split by source, species and year (so the filters work), and each piece adds its own weight:
      // places with many species-years read hotter than one huge single-species colony. Accepted for now.
      // Tuned on the 18.7M-fix pilot load so hotspots (Delmarva, the NC capes, Florida) stand out unsaturated.
      "heatmap-weight": ["interpolate", ["linear"], ["ln", ["+", 1, ["get", "n"]]], 0, 0, 14, 1],
      // Finer cells hold fewer fixes each, so intensity rises with zoom to keep the heat equally strong.
      "heatmap-intensity": ["interpolate", ["linear"], ["zoom"], 0, 0.12, 4, 0.25, 6, 0.6, 8, 1.3, 10, 2.2],
      "heatmap-radius": ["interpolate", ["linear"], ["zoom"], 0, 4, 3, 8, 5, 12, 7, 16, 10, 24],
      "heatmap-opacity": ["interpolate", ["linear"], ["zoom"], 9, 0.85, 10.5, 0],
      // Purples, so the heat never reads as a source colour (orange, blue, green).
      "heatmap-color": ["interpolate", ["linear"], ["heatmap-density"],
        0, "rgba(252,251,253,0)", 0.15, "#dadaeb", 0.35, "#bcbddc", 0.55, "#9e9ac8", 0.75, "#756bb1", 1, "#54278f"],
    } });
  map.addLayer({ id: "tracks", type: "line", source: "tracks", "source-layer": "tracks",
    // Thin and see-through when zoomed out, where thousands of tracks overlap; full weight from zoom 9.
    paint: { "line-color": COLOR,
             "line-width": ["interpolate", ["linear"], ["zoom"], 3, 0.4, 6, 0.7, 9, 1.2],
             "line-opacity": TRACK_OPACITY } });
  // Your own tags: drawn at every zoom, wider and solid, on top of the public tracks.
  map.addLayer({ id: "team-tracks", type: "line", source: "tracks", "source-layer": "tracks",
    paint: { "line-color": COLOR,
             "line-width": ["interpolate", ["linear"], ["zoom"], 3, 1.4, 9, 2.4],
             "line-opacity": 0.9 } });
  map.addLayer({ id: "detections", type: "circle", source: "detections", "source-layer": "receiver_detections",
    paint: { "circle-color": COLOR, "circle-opacity": 0.8,
             "circle-radius": ["interpolate", ["linear"], ["get", "n_detections"], 1, 2, 1000, 7] } });
  document.querySelectorAll("#panel select, #panel input:not(#density)").forEach((el) => el.addEventListener("change", apply));
  $("density").addEventListener("change", applyDensity);
  applyDensity();
  map.on("moveend", updateExport);
  apply();
  try {
    const species = await (await fetch("/api/species")).json();
    for (const name of species) $("species").add(new Option(name, name));
  } catch (err) {
    console.error("could not load species list", err);
  }
});
