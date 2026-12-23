// Martin serves the tiles; the API serves study details and CSV export. Filters run client-side as
// MapLibre filter expressions over the tile properties (source, access, taxa, scientific_name, t_start, t_end).
const TILES = window.ANIMALCENTRAL_TILES || `http://${location.hostname || "localhost"}:3000`;
const COLOR = ["match", ["get", "source"], "movebank", "#c2410c", "atn", "#0369a1", "obis_otn", "#15803d",
               "team", "#be185d", "#6b7280"];
const NO_END = 4102444800; // 2100-01-01, for studies with no end date
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// Alerts come from the API (/api/alerts, /api/alert-areas), not the tiles: there are few, and they change each cycle.
// Fire detections and smoke plumes are tiles too (fire_detections, smoke_plumes), read straight from their tables.
const SEVERITY = { critical: "#dc2626", warning: "#d97706", info: "#2563eb" };
const RECENT_CLOSED = 20; // closed alerts drawn faintly: the most recently closed ones
const ALERTS_EVERY_MS = 5 * 60 * 1000; // watch runs a cycle every 15 min by default
let alertRows = []; // newest first
const areaLabels = []; // HTML markers: the base style has no glyphs for symbol labels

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
  applyAlerts(f);
  applyEnvironment(f);
  updateExport();
}

// Fire detections (t: the satellite pass) and smoke plumes (t_start..t_end, the imagery they were drawn from), seen
// in the chosen last days and within the year filters.
function applyEnvironment(f) {
  const days = Number($("fire_days").value);
  const since = days ? Date.now() / 1000 - days * 86400 : null;
  const fire = ["all"];
  const smoke = ["all"];
  for (const from of [since, f.start].filter((v) => v !== null)) {
    fire.push([">=", ["get", "t"], from]);
    smoke.push([">=", ["get", "t_end"], from]);
  }
  if (f.end !== null) {
    fire.push(["<", ["get", "t"], f.end]);
    smoke.push(["<", ["get", "t_start"], f.end]);
  }
  map.setFilter("fire", fire);
  map.setFilter("smoke", smoke);
  for (const id of ["fire", "smoke"]) map.setLayoutProperty(id, "visibility", $("fire").checked ? "visible" : "none");
}

// Alerts belong to your tags: shown while the filters let your tags through.
function applyAlerts(f) {
  const on = pointSources(f).includes("team");
  for (const id of ["alert-areas", "alert-rings"]) {
    if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", on ? "visible" : "none");
  }
  areaLabels.forEach((m) => { m.getElement().style.display = on ? "" : "none"; });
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

const fmtTs = (iso) => (iso ? `${iso.slice(0, 16).replace("T", " ")} UTC` : "");
const fmtEpoch = (t) => fmtTs(new Date(t * 1000).toISOString());

function fireHtml(p) {
  const power = p.frp === null || p.frp === undefined ? "not reported" : `${p.frp} MW`;
  return `<div class="popup"><h3>Fire detected</h3><dl>
      <dt>Seen</dt><dd>${esc(fmtEpoch(p.t))}</dd>
      <dt>Satellite</dt><dd>${esc(p.satellite)}</dd>
      <dt>Confidence</dt><dd>${esc(p.confidence)}</dd>
      <dt>Power</dt><dd>${esc(power)}</dd></dl>
      <p class="note">${esc("NASA FIRMS: a hot spot about 375 m across (VIIRS) or 1 km (MODIS).")}</p></div>`;
}

function smokeHtml(p) {
  return `<div class="popup"><h3>Smoke plume</h3><dl>
      <dt>Density</dt><dd>${esc(p.density)}</dd>
      <dt>Drawn from</dt><dd>${esc(fmtEpoch(p.t_start))} to ${esc(fmtEpoch(p.t_end))}</dd>
      <dt>Satellite</dt><dd>${esc(p.satellite)}</dd></dl>
      <p class="note">${esc("NOAA HMS: smoke anywhere in the air, seen from above; not a ground reading.")}</p></div>`;
}

function showPopup(lngLat, html) {
  popup?.remove();
  popup = new maplibregl.Popup({ maxWidth: "340px" }).setLngLat(lngLat).setHTML(html).addTo(map);
}

// Open alerts, then the most recently closed ones (faint); an alert for a tag that never reported has no position.
function alertFeatures() {
  const closed = alertRows.filter((a) => a.closed_at).sort((a, b) => b.closed_at.localeCompare(a.closed_at));
  const shown = alertRows.filter((a) => !a.closed_at).concat(closed.slice(0, RECENT_CLOSED))
    .filter((a) => a.lon !== null);
  return { type: "FeatureCollection", features: shown.map((a) => ({ type: "Feature",
    geometry: { type: "Point", coordinates: [a.lon, a.lat] },
    properties: { id: a.id, severity: a.severity, closed: a.closed_at !== null } })) };
}

function alertItem(a) {
  const when = a.closed_at ? `${fmtTs(a.opened_at)} to ${fmtTs(a.closed_at)}` : `since ${fmtTs(a.opened_at)}`;
  return `<li><a href="#alert=${esc(a.id)}" data-alert="${esc(a.id)}" class="sev-${esc(a.severity)}">` +
    `<b>${esc(a.animal)}</b> ${esc(a.kind)}: ${esc(a.rule_name)}<span class="when">${esc(when)}</span></a></li>`;
}

function alertHtml(a) {
  const closed = a.closed_at ? `${fmtTs(a.closed_at)} (${a.close_reason})` : "still open";
  const fix = a.fix_ts ? `${fmtTs(a.fix_ts)} at ${a.lat.toFixed(4)}, ${a.lon.toFixed(4)}`
    : "none: the tag never reported";
  return `<div class="popup"><h3>${esc(a.animal)}: ${esc(a.rule_name)}</h3>
      <p class="note">${esc(a.message)}</p><dl>
      <dt>Alert</dt><dd>${esc(a.kind)}, ${esc(a.severity)}</dd>
      <dt>Species</dt><dd>${esc(a.species)}</dd>
      <dt>Tag</dt><dd>${esc(a.vendor)} ${esc(a.tag)}</dd>
      <dt>Opened</dt><dd>${esc(fmtTs(a.opened_at))}</dd>
      <dt>Closed</dt><dd>${esc(closed)}</dd>
      <dt>Fix</dt><dd>${esc(fix)}</dd></dl>
      <p><a href="#animal=${esc(encodeURIComponent(a.deployment_uid))}">Open ${esc(a.animal)}'s page</a></p></div>`;
}

function renderAlerts() {
  const open = alertRows.filter((a) => !a.closed_at);
  const closed = alertRows.filter((a) => a.closed_at);
  $("alerts").hidden = !alertRows.length;
  $("alert_list").innerHTML = open.map(alertItem).join("");
  $("alert_none").hidden = open.length > 0;
  $("closed_count").textContent = `Closed (${closed.length})`;
  $("closed_list").innerHTML = closed.map(alertItem).join("");
  document.querySelectorAll("#alerts a[data-alert]").forEach((link) => link.addEventListener("click", (ev) => {
    ev.preventDefault();
    history.replaceState(null, "", `#alert=${link.dataset.alert}`);
    showAlert(Number(link.dataset.alert), true);
  }));
  map.getSource("alerts")?.setData(alertFeatures());
}

async function loadAlerts() {
  try {
    const r = await fetch("/api/alerts?status=all");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    alertRows = await r.json();
  } catch (err) {
    console.error("could not load alerts", err);
    return;
  }
  renderAlerts();
}

async function loadAlertAreas() {
  try {
    const r = await fetch("/api/alert-areas");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const areas = await r.json();
    map.getSource("alert-areas").setData(areas);
    for (const f of areas.features) {
      const el = document.createElement("div");
      el.className = "area-label";
      el.innerHTML = esc(f.properties.area_name || f.properties.name);
      areaLabels.push(new maplibregl.Marker({ element: el }).setLngLat(f.properties.label).addTo(map));
    }
    applyAlerts(filters());
  } catch (err) {
    console.error("could not load alert areas", err);
  }
}

// `#alert=<id>` (the link in a notification) opens that alert; `#animal=<deployment uid>` opens that animal's page.
function focusHash() {
  const m = location.hash.match(/^#alert=(\d+)$/);
  if (m) showAlert(Number(m[1]), true);
  const a = location.hash.match(/^#animal=(.+)$/);
  if (a && decodeURIComponent(a[1]) !== animal?.uid) openAnimal(decodeURIComponent(a[1]));
}

// --- Your tags and the animal page (/api/tags, /api/fixes) ---------------------------------------------------------
// What ThingsBoard's dashboard showed, on our own map: which tags reported lately, the lowest collar battery, and a
// page per animal with its battery, a replay of its track and its fix history.
const QUIET_MS = 48 * 3600 * 1000; // a tag is reporting with a fix in the last 48 h
const REPLAY_TICKS = 400; // a replay takes about REPLAY_TICKS * REPLAY_MS, whatever the number of fixes
const REPLAY_MS = 40;
const HISTORY_ROWS = 200;
let tagRows = [];
let animal = null; // the open page: { uid, fixes, track, index, timer }
const EMPTY = { type: "FeatureCollection", features: [] };

function ago(iso) {
  if (!iso) return "no fix yet";
  const h = (Date.now() - Date.parse(iso)) / 3600000;
  if (h < 1) return "under 1 h ago";
  return h < 48 ? `${Math.round(h)} h ago` : `${Math.round(h / 24)} d ago`;
}
const isReporting = (t) => Boolean(t.last_fix) && Date.now() - Date.parse(t.last_fix) < QUIET_MS;
const isLow = (t) => t.battery_v !== null && t.battery_alert_v !== null && t.battery_v < t.battery_alert_v;

function tagItem(t) {
  const volts = t.battery_v === null ? "" : ` · ${t.battery_v.toFixed(2)} V`;
  const alerts = t.open_alerts ? ` · ${t.open_alerts} open alert${t.open_alerts > 1 ? "s" : ""}` : "";
  return `<li><a href="#animal=${esc(encodeURIComponent(t.uid))}" data-animal="${esc(t.uid)}">` +
    `<span class="age ${esc(isReporting(t) ? "on" : "off")}">${esc(ago(t.last_fix))}</span>` +
    `<b>${esc(t.animal)}</b> <i>${esc(t.species)}</i><span class="when">${esc(t.vendor)} ${esc(t.tag)}` +
    `<span class="${esc(isLow(t) ? "low" : "")}">${esc(volts)}</span>${esc(alerts)}</span></a></li>`;
}

function tagsSummary() {
  const collars = tagRows.filter((t) => t.battery_v !== null);
  const lowest = collars.reduce((a, b) => (b.battery_v < a.battery_v ? b : a), collars[0]);
  const battery = lowest
    ? `<div class="${esc(isLow(lowest) ? "crit" : "")}"><b>${esc(lowest.battery_v.toFixed(2))} V</b>` +
      `lowest: ${esc(lowest.animal)}</div>`
    : `<div><b>&mdash;</b>no battery data</div>`;
  return `<div><b>${esc(tagRows.length)}</b>tags</div>` +
    `<div><b>${esc(tagRows.filter(isReporting).length)}</b>fix in 48 h</div>${battery}`;
}

function renderTags() {
  $("tags").hidden = !tagRows.length;
  $("tags_summary").innerHTML = tagsSummary();
  $("tag_list").innerHTML = tagRows.map(tagItem).join("");
  document.querySelectorAll("#tag_list a[data-animal]").forEach((link) => link.addEventListener("click", (ev) => {
    ev.preventDefault();
    openAnimal(link.dataset.animal);
  }));
}

async function loadTags() {
  try {
    const r = await fetch("/api/tags");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    tagRows = await r.json();
  } catch (err) {
    console.error("could not load your tags", err);
    return;
  }
  renderTags();
}

// The collar's main battery over the deployment, with the battery alert's threshold as a dashed line.
function batteryChart(fixes, alertV) {
  const pts = fixes.filter((f) => f.battery_v !== null);
  if (pts.length < 2) return "";
  const W = 360, H = 130, L = 30, R = 6, T = 6, B = 18;
  const t0 = Date.parse(pts[0].ts), t1 = Date.parse(pts[pts.length - 1].ts);
  const vs = pts.map((f) => f.battery_v).concat(alertV === null ? [] : [alertV]);
  const lo = Math.min(...vs) - 0.05, hi = Math.max(...vs) + 0.05;
  const x = (ts) => L + (W - L - R) * (Date.parse(ts) - t0) / Math.max(1, t1 - t0);
  const y = (v) => T + (H - T - B) * (hi - v) / (hi - lo);
  const line = pts.map((f) => `${x(f.ts).toFixed(1)},${y(f.battery_v).toFixed(1)}`).join(" ");
  const ticks = [hi - 0.05, (hi + lo) / 2, lo + 0.05].map((v) =>
    `<text x="${esc(L - 3)}" y="${esc(y(v) + 3)}" text-anchor="end">${esc(v.toFixed(2))}</text>`).join("");
  const thr = alertV === null ? "" : `<line class="thr" x1="${esc(L)}" x2="${esc(W - R)}" y1="${esc(y(alertV))}" ` +
    `y2="${esc(y(alertV))}"/><text class="thr" x="${esc(W - R)}" y="${esc(y(alertV) - 3)}" text-anchor="end">` +
    `alert under ${esc(alertV)} V</text>`;
  const dates = `<text x="${esc(L)}" y="${esc(H - 4)}">${esc(pts[0].ts.slice(0, 10))}</text>` +
    `<text x="${esc(W - R)}" y="${esc(H - 4)}" text-anchor="end">${esc(pts[pts.length - 1].ts.slice(0, 10))}</text>`;
  return `<h3>Battery</h3><svg class="chart" viewBox="0 0 ${esc(W)} ${esc(H)}">${ticks}${thr}${dates}` +
    `<polyline points="${esc(line)}"/></svg>`;
}

function historyRows(fixes) {
  return fixes.slice(-HISTORY_ROWS).reverse().map((f) => `<tr class="${esc(f.qc_flags.length ? "flagged" : "")}">` +
    `<td>${esc(fmtTs(f.ts).replace(" UTC", ""))}</td><td>${esc(f.lat.toFixed(3))}, ${esc(f.lon.toFixed(3))}</td>` +
    `<td>${esc(f.loc_quality)}</td><td>${esc(f.battery_v === null ? "" : f.battery_v.toFixed(2))}</td>` +
    `<td>${esc(f.temp_c === null ? "" : f.temp_c.toFixed(1))}</td>` +
    `<td>${esc(f.qc_flags.join(", "))}</td></tr>`).join("");
}

function animalHtml(t, fixes) {
  const flagged = fixes.filter((f) => f.qc_flags.length).length;
  const off = t.deploy_off ? t.deploy_off.slice(0, 10) : "still deployed";
  const status = isReporting(t) ? "Reporting" : "Quiet";
  const where = t.lat === null ? "" : ` at ${t.lat.toFixed(4)}, ${t.lon.toFixed(4)}`;
  const volts = t.battery_v === null ? "not reported by this tag" : `${t.battery_v.toFixed(2)} V`;
  const shown = Math.min(HISTORY_ROWS, fixes.length);
  return `<h2>${esc(t.animal)} <span class="age ${esc(isReporting(t) ? "on" : "off")}">${esc(status)}</span></h2>
    <p class="sub"><i>${esc(t.species)}</i> · ${esc(t.vendor)} ${esc(t.tag)} · last fix ${esc(ago(t.last_fix))}</p><dl>
    <dt>Deployed</dt><dd>${esc((t.deploy_on || "?").slice(0, 10))} to ${esc(off)}</dd>
    <dt>Last fix</dt><dd>${esc(fmtTs(t.last_fix))}${esc(where)}</dd>
    <dt>Fixes</dt><dd>${esc(t.n_fixes)} (${esc(flagged)} QC-flagged, hidden from the track)</dd>
    <dt>Battery</dt><dd class="${esc(isLow(t) ? "low" : "")}">${esc(volts)}</dd>
    <dt>Open alerts</dt><dd>${esc(t.open_alerts)}</dd></dl>
    ${batteryChart(fixes, t.battery_alert_v)}
    <h3>Replay</h3>
    <div class="replay"><button type="button" data-replay="play" aria-label="Play">&#9654;</button>
      <input type="range" data-replay="slider" min="0" max="0" value="0"><span data-replay="at"></span></div>
    <h3>Fix history <span class="sub">(newest ${esc(shown)} of ${esc(fixes.length)})</span></h3>
    <table class="history"><thead><tr><th>UTC</th><th>Position</th><th>Class</th><th>V</th>
      <th title="Air temperature at the fix (Open-Meteo, 2 m)">°C</th><th>QC</th></tr></thead>
    <tbody>${historyRows(fixes)}</tbody></table>`;
}

const replayEl = (name) => $("animal_body").querySelector(`[data-replay="${name}"]`);

// The track up to fix i, and a marker at fix i. The whole track stays drawn faintly underneath.
function showReplay(i) {
  const track = animal.track;
  animal.index = i;
  const done = track.slice(0, i + 1).map((f) => [f.lon, f.lat]);
  map.getSource("animal-trail").setData(done.length > 1
    ? { type: "Feature", geometry: { type: "LineString", coordinates: done } } : EMPTY);
  map.getSource("animal-now").setData({ type: "Feature",
    geometry: { type: "Point", coordinates: done[done.length - 1] } });
  replayEl("slider").value = String(i);
  replayEl("at").textContent = fmtTs(track[i].ts);
}

function stopReplay() {
  if (animal?.timer) clearInterval(animal.timer);
  if (animal) animal.timer = null;
  const button = animal && replayEl("play");
  if (button) button.textContent = "\u25B6";
}

function toggleReplay() {
  if (animal.timer) { stopReplay(); return; }
  const last = animal.track.length - 1;
  if (animal.index >= last) showReplay(0);
  const step = Math.max(1, Math.ceil(last / REPLAY_TICKS));
  replayEl("play").textContent = "\u275A\u275A";
  animal.timer = setInterval(() => {
    showReplay(Math.min(last, animal.index + step));
    if (animal.index >= last) stopReplay();
  }, REPLAY_MS);
}

async function openAnimal(uid) {
  history.replaceState(null, "", `#animal=${encodeURIComponent(uid)}`);
  if (!tagRows.length) await loadTags();
  const t = tagRows.find((r) => r.uid === uid);
  if (!t) return;
  stopReplay();
  $("animal").hidden = false;
  $("animal_body").innerHTML = `<p class="sub">Loading ${esc(t.animal)}...</p>`;
  let fixes;
  try {
    const r = await fetch(`/api/fixes?deployment=${encodeURIComponent(uid)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    fixes = await r.json();
  } catch (err) {
    $("animal_body").innerHTML = `<p class="sub">Could not load ${esc(t.animal)}'s fixes (${esc(err.message)}).</p>`;
    return;
  }
  // The track the map draws for your tags leaves QC-flagged fixes out; so does the replay.
  animal = { uid, fixes, track: fixes.filter((f) => !f.qc_flags.length), index: 0, timer: null };
  $("animal_body").innerHTML = animalHtml(t, fixes);
  const coords = animal.track.map((f) => [f.lon, f.lat]);
  map.getSource("animal-track").setData(coords.length > 1
    ? { type: "Feature", geometry: { type: "LineString", coordinates: coords } } : EMPTY);
  if (!coords.length) return;
  replayEl("slider").max = String(coords.length - 1);
  replayEl("slider").addEventListener("input", (ev) => { stopReplay(); showReplay(Number(ev.target.value)); });
  replayEl("play").addEventListener("click", toggleReplay);
  showReplay(coords.length - 1);
  const bounds = coords.reduce((b, c) => b.extend(c), new maplibregl.LngLatBounds(coords[0], coords[0]));
  map.fitBounds(bounds, { padding: { top: 40, bottom: 40, left: 40, right: 440 }, maxZoom: 10, duration: 800 });
}

function closeAnimal() {
  stopReplay();
  animal = null;
  $("animal").hidden = true;
  for (const id of ["animal-track", "animal-trail", "animal-now"]) map.getSource(id)?.setData(EMPTY);
  history.replaceState(null, "", location.pathname + location.search);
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

function showAlert(id, fly = false) {
  const a = alertRows.find((r) => r.id === id);
  if (!a) return;
  const at = a.lon === null ? map.getCenter() : [a.lon, a.lat];
  if (fly && a.lon !== null) map.flyTo({ center: at, zoom: Math.max(map.getZoom(), 9) });
  popup?.remove();
  popup = new maplibregl.Popup({ maxWidth: "340px" }).setLngLat(at).setHTML(alertHtml(a)).addTo(map);
}

function showStudy(uid, lngLat, note = "", others = []) {
  popup?.remove();
  popup = new maplibregl.Popup({ maxWidth: "340px" }).setLngLat(lngLat).setHTML("Loading...").addTo(map);
  return render(popup, uid, note, others);
}

// One click handler for every layer: tracks and receivers first, otherwise all footprints under the cursor.
map.on("click", (e) => {
  const ring = map.getLayer("alert-rings")
    && map.queryRenderedFeatures(hitBox(e.point), { layers: ["alert-rings"] })[0];
  if (ring) {
    showAlert(ring.properties.id);
    return;
  }
  const fire = map.queryRenderedFeatures(hitBox(e.point), { layers: ["fire"] })[0];
  if (fire) {
    showPopup(e.lngLat, fireHtml(fire.properties));
    return;
  }
  const { features, studies } = hits(e.point);
  if (features.length) {
    const p = features[0].properties;
    const others = studies.filter((o) => o.uid !== p.study_uid).map((o) => ({ uid: o.uid, title: o.title }));
    showStudy(p.study_uid, e.lngLat, p.source === "team" ? teamNote(p) : featureNote(p), others);
  } else if (studies.length) {
    showStudy(studies[0].uid, e.lngLat, "", studies.slice(1).map((o) => ({ uid: o.uid, title: o.title })));
  } else {
    // a plume covers half a state: it answers only a click on nothing else (the densest plume there)
    const plumes = map.queryRenderedFeatures(e.point, { layers: ["smoke"] });
    const rank = { light: 1, medium: 2, heavy: 3 };
    const densest = plumes.sort((a, b) => (rank[b.properties.density] || 0) - (rank[a.properties.density] || 0))[0];
    if (densest) showPopup(e.lngLat, smokeHtml(densest.properties));
  }
});
map.on("mousemove", (e) => {
  if (!map.getLayer("detections")) return;
  // Cheaper than hits(): stop at the first layer group that has something under the cursor.
  const box = hitBox(e.point);
  const any = (layers) => map.queryRenderedFeatures(box, { layers }).length > 0;
  map.getCanvas().style.cursor = any(["alert-rings", "fire", ...FEATURE_LAYERS]) || any(STUDY_LAYERS) ? "pointer" : "";
});

map.on("load", async () => {
  // Smoke first, under everything: grey, darker where denser.
  map.addSource("smoke", { type: "vector", url: `${TILES}/smoke_plumes` });
  map.addLayer({ id: "smoke", type: "fill", source: "smoke", "source-layer": "smoke_plumes",
    paint: { "fill-color": "#4b5563",
             "fill-opacity": ["match", ["get", "density"], "heavy", 0.38, "medium", 0.24, 0.12] } });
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
  // Fire detections above the tracks, sized by fire radiative power (log: 1 MW to over 1,000 MW); low confidence faint.
  map.addSource("fire", { type: "vector", url: `${TILES}/fire_detections` });
  map.addLayer({ id: "fire", type: "circle", source: "fire", "source-layer": "fire_detections",
    paint: { "circle-color": "#f97316", "circle-stroke-color": "#7c2d12", "circle-stroke-width": 0.8,
             "circle-radius": ["interpolate", ["linear"], ["ln", ["+", 1, ["coalesce", ["get", "frp"], 0]]],
                               0, 2.5, 7, 8],
             "circle-opacity": ["case", ["==", ["get", "confidence"], "low"], 0.45, 0.9] } });
  // Alert areas as dashed outlines, alerts as rings on top of everything: red critical, amber warning, blue info.
  map.addSource("alert-areas", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "alert-areas", type: "line", source: "alert-areas",
    paint: { "line-color": "#7c2d12", "line-width": 1.5, "line-dasharray": [4, 3] } });
  map.addSource("alerts", { type: "geojson", data: alertFeatures() });
  map.addLayer({ id: "alert-rings", type: "circle", source: "alerts",
    paint: { "circle-radius": 9, "circle-color": "rgba(0, 0, 0, 0)", "circle-stroke-width": 3,
             "circle-stroke-color": ["match", ["get", "severity"], "critical", SEVERITY.critical,
                                     "warning", SEVERITY.warning, SEVERITY.info],
             "circle-stroke-opacity": ["case", ["get", "closed"], 0.3, 1] } });
  // The open animal page: its whole track faint, the replayed part bold, and a marker at the replayed fix.
  for (const id of ["animal-track", "animal-trail", "animal-now"]) map.addSource(id, { type: "geojson", data: EMPTY });
  map.addLayer({ id: "animal-track", type: "line", source: "animal-track",
    paint: { "line-color": "#be185d", "line-width": 2, "line-opacity": 0.35 } });
  map.addLayer({ id: "animal-trail", type: "line", source: "animal-trail",
    paint: { "line-color": "#831843", "line-width": 3.5 } });
  map.addLayer({ id: "animal-now", type: "circle", source: "animal-now",
    paint: { "circle-radius": 7, "circle-color": "#831843", "circle-stroke-color": "#fff", "circle-stroke-width": 2 } });
  $("animal_close").addEventListener("click", closeAnimal);
  document.querySelectorAll("#panel select, #panel input:not(#density)").forEach((el) => el.addEventListener("change", apply));
  $("density").addEventListener("change", applyDensity);
  applyDensity();
  map.on("moveend", updateExport);
  apply();
  loadAlertAreas();
  Promise.all([loadAlerts(), loadTags()]).then(focusHash);
  window.addEventListener("hashchange", focusHash);
  // The fire filter's "last N days" moves with the clock, and MapLibre keeps the tiles it has: setUrl fetches the fire
  // and smoke tiles again, so new detections appear on an open page.
  setInterval(() => {
    loadAlerts();
    loadTags();
    map.getSource("fire").setUrl(`${TILES}/fire_detections`);
    map.getSource("smoke").setUrl(`${TILES}/smoke_plumes`);
    applyEnvironment(filters());
  }, ALERTS_EVERY_MS);
  try {
    const species = await (await fetch("/api/species")).json();
    for (const name of species) $("species").add(new Option(name, name));
  } catch (err) {
    console.error("could not load species list", err);
  }
});
