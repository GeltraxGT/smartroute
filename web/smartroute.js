"use strict";
/*
 * SmartRoute web demo — simulation only, not a real network stack.
 * Scoring (lower is better), same formula as CONTRACT.md:
 *   cost = latency + 2*queue + 400*loss + 0.5*jitter
 * EWMA alpha = 0.3. Down link cost = infinity.
 * SmartRoute: Dijkstra over scored costs, probes every 2 ticks,
 *             link-state gossip on change (immediate recompute on failure).
 * Static baseline: Dijkstra over base latency only, recomputed every 30 ticks.
 */

var EWMA_ALPHA = 0.3;
var TTL = 64;
var SEED = 42;
var TICK_MS = 450;

function mulberry32(seed) {
  var a = seed >>> 0;
  return function () {
    a |= 0; a = (a + 0x6d2b79f5) | 0;
    var t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function ewma(oldValue, sample, alpha) {
  var a = alpha === undefined ? EWMA_ALPHA : alpha;
  return oldValue + a * (sample - oldValue);
}

/* cost = latency + 2*queue + 400*loss + 0.5*jitter ; down = Infinity */
function linkCost(link) {
  if (!link.up) return Infinity;
  var latency = link.base_latency_ms + link.queue_delay_ms;
  var queue = link.queue_delay_ms;
  var loss = link.loss_rate;
  var jitter = link.jitter_ms;
  return latency + 2.0 * queue + 400 * loss + 0.5 * jitter;
}

function dijkstra(nodes, adjCosts, src) {
  var dist = {}, prev = {}, visited = {};
  nodes.forEach(function (n) { dist[n.id] = Infinity; prev[n.id] = null; });
  dist[src] = 0;
  for (;;) {
    var u = null, best = Infinity;
    nodes.forEach(function (n) {
      if (!visited[n.id] && dist[n.id] < best) { best = dist[n.id]; u = n.id; }
    });
    if (u === null) break;
    visited[u] = true;
    (adjCosts[u] || []).forEach(function (edge) {
      if (!isFinite(edge.cost)) return;
      var alt = dist[u] + edge.cost;
      if (alt < dist[edge.to]) { dist[edge.to] = alt; prev[edge.to] = u; }
    });
  }
  return { dist: dist, prev: prev };
}

function pathFrom(prev, src, dst) {
  if (src === dst) return [src];
  if (prev[dst] === null || prev[dst] === undefined) return null;
  var path = [dst], cur = dst, guard = 0;
  while (cur !== src && guard++ < 1000) {
    cur = prev[cur];
    if (cur === null || cur === undefined) return null;
    path.unshift(cur);
  }
  return cur === src ? path : null;
}

/* ---------------- seeded topology: 7x3 jittered grid, 21 nodes -------- */
function buildTopology(seed) {
  var rand = mulberry32(seed);
  var cols = 7, rows = 3, nodes = [], links = [], seen = {};
  for (var r = 0; r < rows; r++) {
    for (var c = 0; c < cols; c++) {
      var id = r * cols + c;
      nodes.push({
        id: id,
        x: 70 + c * 137 + (rand() - 0.5) * 44,
        y: 95 + r * 185 + (rand() - 0.5) * 56
      });
    }
  }
  function addLink(a, b) {
    var key = Math.min(a, b) + "-" + Math.max(a, b);
    if (a === b || seen[key]) return;
    seen[key] = true;
    var na = nodes[a], nb = nodes[b];
    var d = Math.hypot(na.x - nb.x, na.y - nb.y);
    links.push({
      id: links.length, a: a, b: b,
      base_latency_ms: Math.round(4 + d / 14 + rand() * 6),
      capacity: 3 + Math.floor(rand() * 3),
      queue_delay_ms: 0, loss_rate: 0, jitter_ms: 0,
      up: true, load: 0, ambient: rand() * 0.9, seq: 0
    });
  }
  for (var r2 = 0; r2 < rows; r2++) {
    for (var c2 = 0; c2 < cols; c2++) {
      var id2 = r2 * cols + c2;
      if (c2 + 1 < cols) addLink(id2, id2 + 1);
      if (r2 + 1 < rows) addLink(id2, id2 + cols);
      if (c2 + 1 < cols && r2 + 1 < rows && rand() < 0.45) addLink(id2, id2 + cols + 1);
      if (c2 + 1 < cols && r2 > 0 && rand() < 0.3) addLink(id2, id2 - cols + 1);
    }
  }
  return { nodes: nodes, links: links, src: 7, dst: 13 };
}

/* ---------------- simulation state ------------------------------------- */
var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
var sim = null;

function freshSim(protocol) {
  var topo = buildTopology(SEED);
  return {
    nodes: topo.nodes, links: topo.links, src: topo.src, dst: topo.dst,
    protocol: protocol || "smartroute",
    tick: 0, packets: [], nextPacketId: 1,
    sent: 0, delivered: 0, dropped: 0, droppedLoop: 0,
    latencySum: 0, routeChanges: 0,
    path: null, nextHop: {},
    failureTick: null, convergenceTicks: null, deliveredSinceFailure: 0,
    outcomes: [], paused: false, ready: false,
    lastStaticRecompute: 0
  };
}

function linkBetween(a, b) {
  for (var i = 0; i < sim.links.length; i++) {
    var l = sim.links[i];
    if ((l.a === a && l.b === b) || (l.a === b && l.b === a)) return l;
  }
  return null;
}

function adjacency() {
  var adj = {};
  sim.nodes.forEach(function (n) { adj[n.id] = []; });
  sim.links.forEach(function (l) {
    var cost = sim.protocol === "static"
      ? (l.up ? l.base_latency_ms : Infinity)
      : linkCost(l);
    adj[l.a].push({ to: l.b, cost: cost, link: l });
    adj[l.b].push({ to: l.a, cost: cost, link: l });
  });
  return adj;
}

/* Recompute routes to dst for every node (next-hop table + src path). */
function recomputeRoutes(reason) {
  var adj = adjacency();
  var result = dijkstra(sim.nodes, adj, sim.dst); // dist[x] = cost x -> dst
  var nextHop = {};
  sim.nodes.forEach(function (n) {
    if (n.id === sim.dst) { nextHop[n.id] = null; return; }
    var bestNext = null, bestVal = Infinity;
    (adj[n.id] || []).forEach(function (e) {
      var v = e.cost + result.dist[e.to];
      if (v < bestVal) { bestVal = v; bestNext = e.to; }
    });
    nextHop[n.id] = isFinite(bestVal) ? bestNext : null;
  });
  // Path src -> dst by walking next hops, with loop guard.
  var path = null;
  if (nextHop[sim.src] !== null || sim.src === sim.dst) {
    path = [sim.src];
    var cur = sim.src, guard = 0, seenNodes = {};
    seenNodes[cur] = true;
    while (cur !== sim.dst && guard++ < TTL) {
      cur = nextHop[cur];
      if (cur === null || cur === undefined || seenNodes[cur]) { path = null; break; }
      seenNodes[cur] = true;
      path.push(cur);
    }
    if (cur !== sim.dst) path = null;
  }
  // Hysteresis (SmartRoute only): keep the current path unless the new one
  // is >10% cheaper or the current path is broken — prevents route flapping
  // as queue estimates oscillate. A killed link makes the old cost infinite,
  // so failure rerouting is never delayed by this.
  if (sim.protocol === "smartroute" && sim.path && path &&
      sim.path.join(">") !== path.join(">")) {
    function pathCost(p) {
      var total = 0;
      for (var i = 0; i + 1 < p.length; i++) {
        var edge = (adj[p[i]] || []).filter(function (e) { return e.to === p[i + 1]; })[0];
        if (!edge || !isFinite(edge.cost)) return Infinity;
        total += edge.cost;
      }
      return total;
    }
    if (pathCost(path) >= pathCost(sim.path) * 0.9) {
      path = sim.path;
      for (var j = 0; j + 1 < path.length; j++) nextHop[path[j]] = path[j + 1];
    }
  }
  var oldKey = sim.path ? sim.path.join(">") : "none";
  var newKey = path ? path.join(">") : "none";
  if (sim.path !== null && oldKey !== newKey) sim.routeChanges++;
  sim.path = path;
  sim.nextHop = nextHop;
  if (sim.protocol === "static") sim.lastStaticRecompute = sim.tick;
  return path;
}

function recordOutcome(ok) {
  sim.outcomes.push({ tick: sim.tick, ok: ok });
  sim.outcomes = sim.outcomes.filter(function (o) { return o.tick > sim.tick - 40; });
}
function trailingDelivery(windowTicks) {
  var recent = sim.outcomes.filter(function (o) { return o.tick > sim.tick - windowTicks; });
  if (!recent.length) return null;
  var ok = recent.filter(function (o) { return o.ok; }).length;
  return ok / recent.length;
}

function spawnPackets() {
  for (var i = 0; i < 3; i++) {
    sim.sent++;
    sim.packets.push({
      id: sim.nextPacketId++, node: sim.src, next: null, progress: 0,
      visited: {}, ttl: TTL, latency: 0, stall: 0, bornTick: sim.tick
    });
    sim.packets[sim.packets.length - 1].visited[sim.src] = true;
  }
}

function dropPacket(p, loop) {
  sim.dropped++;
  if (loop) sim.droppedLoop++;
  recordOutcome(false);
  p.dead = true;
}

function advancePackets() {
  sim.links.forEach(function (l) { l.load = 0; });
  sim.packets.forEach(function (p) {
    if (p.dead) return;
    // Arrive at next node if a hop was in flight.
    if (p.next !== null) {
      p.node = p.next; p.next = null; p.progress = 0;
      if (p.node === sim.dst) {
        sim.delivered++;
        sim.latencySum += p.latency;
        if (sim.failureTick !== null && sim.convergenceTicks === null) sim.deliveredSinceFailure++;
        recordOutcome(true);
        p.dead = true;
        return;
      }
      if (p.visited[p.node]) { dropPacket(p, true); return; }
      p.visited[p.node] = true;
    }
    if (--p.ttl < 0) { dropPacket(p, true); return; }
    var nh = sim.nextHop[p.node];
    if (nh === null || nh === undefined) { dropPacket(p, false); return; }
    var link = linkBetween(p.node, nh);
    if (!link || !link.up) {
      // Static baseline keeps sending into the dead link: stall, then drop.
      p.stall++;
      p.stalledAt = p.node;
      if (p.stall >= 2) dropPacket(p, false);
      return;
    }
    p.stall = 0;
    p.next = nh;
    p.progress = 0;
    p.latency += link.base_latency_ms + link.queue_delay_ms;
    link.load++;
  });
  sim.packets = sim.packets.filter(function (p) { return !p.dead; });
}

function updateLinkStats() {
  sim.links.forEach(function (l) {
    if (!l.up) { l.load = 0; return; }
    // Ambient cross-traffic makes some links congested even off-path;
    // a slow hotspot wave moves the pressure around.
    var wave = 0.5 + 0.5 * Math.sin(sim.tick / 9 + l.id * 1.7);
    var offered = l.load + l.ambient * wave * 1.6;
    var utilisation = offered / l.capacity;
    var queueSample = Math.max(0, (utilisation - 0.55)) * 30;
    var prevQueue = l.queue_delay_ms;
    l.queue_delay_ms = ewma(l.queue_delay_ms, queueSample);
    var lossSample = l.queue_delay_ms > 26 ? Math.min(0.25, (l.queue_delay_ms - 26) / 160) : 0;
    l.loss_rate = ewma(l.loss_rate, lossSample);
    l.jitter_ms = ewma(l.jitter_ms, Math.abs(l.queue_delay_ms - prevQueue) * 1.6);
    l.seq++;
  });
}

function checkConvergence() {
  if (sim.failureTick === null || sim.convergenceTicks !== null) return;
  var elapsed = sim.tick - sim.failureTick;
  var ratio = trailingDelivery(10);
  if (elapsed >= 2 && sim.path && sim.deliveredSinceFailure >= 3 &&
      ratio !== null && ratio >= 0.95) {
    sim.convergenceTicks = elapsed;
  }
}

function stepTick() {
  sim.tick++;
  // Routing cadence: SmartRoute probes every 2 ticks; static every 30.
  if (sim.protocol === "smartroute" && sim.tick % 2 === 0) recomputeRoutes("probe");
  if (sim.protocol === "static" && sim.tick - sim.lastStaticRecompute >= 30) {
    recomputeRoutes("static-recompute");
  }
  spawnPackets();
  advancePackets();
  updateLinkStats();
  checkConvergence();
  renderStats();
}

/* ---------------- actions ---------------------------------------------- */
function killLink(a, b) {
  var link = null;
  if (a === undefined || a === null) {
    link = busiestLink();
  } else if (typeof a === "object") {
    link = (a.id !== undefined)
      ? sim.links.filter(function (l) { return l.id === a.id; })[0]
      : linkBetween(a.a, a.b);
  } else if (b !== undefined) {
    link = linkBetween(a, b);
  } else {
    link = sim.links.filter(function (l) { return l.id === a; })[0] || null;
  }
  if (!link || !link.up) return null;
  link.up = false;
  link.load = 0;
  sim.failureTick = sim.tick;
  sim.convergenceTicks = null;
  sim.deliveredSinceFailure = 0;
  // SmartRoute gossips link-state on change and reroutes at once;
  // the static baseline notices nothing until its 30-tick recompute.
  if (sim.protocol === "smartroute") recomputeRoutes("gossip-on-change");
  draw(0);
  renderStats();
  return linkSnapshot(link);
}

function busiestLink() {
  var onPath = {};
  if (sim.path) {
    for (var i = 0; i + 1 < sim.path.length; i++) {
      var l = linkBetween(sim.path[i], sim.path[i + 1]);
      if (l) onPath[l.id] = true;
    }
  }
  var best = null, bestScore = -1;
  sim.links.forEach(function (l) {
    if (!l.up) return;
    var score = (onPath[l.id] ? 1000 : 0) + l.load * 10 + linkCost(l);
    if (score > bestScore) { bestScore = score; best = l; }
  });
  return best;
}

function setProtocol(name) {
  if (name !== "smartroute" && name !== "static") return sim.protocol;
  sim.protocol = name;
  recomputeRoutes("protocol-switch");
  document.getElementById("btn-smart").setAttribute("aria-pressed", String(name === "smartroute"));
  document.getElementById("btn-static").setAttribute("aria-pressed", String(name === "static"));
  draw(0);
  renderStats();
  return sim.protocol;
}

function resetSim() {
  var protocol = sim ? sim.protocol : "smartroute";
  sim = freshSim(protocol);
  sim.ready = true;
  recomputeRoutes("init");
  draw(0);
  renderStats();
}

function linkSnapshot(l) {
  return {
    id: l.id, a: l.a, b: l.b, up: l.up,
    base_latency_ms: l.base_latency_ms,
    queue_delay_ms: +l.queue_delay_ms.toFixed(2),
    loss_rate: +l.loss_rate.toFixed(4),
    jitter_ms: +l.jitter_ms.toFixed(2),
    cost: isFinite(linkCost(l)) ? +linkCost(l).toFixed(2) : null,
    load: l.load
  };
}

function snapshot() {
  return {
    ready: sim.ready,
    tick: sim.tick,
    protocol: sim.protocol,
    src: sim.src, dst: sim.dst,
    nodeCount: sim.nodes.length,
    nodes: sim.nodes.map(function (n) { return { id: n.id, x: n.x, y: n.y }; }),
    links: sim.links.map(linkSnapshot),
    linksDown: sim.links.filter(function (l) { return !l.up; }).length,
    path: sim.path ? sim.path.slice() : null,
    sent: sim.sent, delivered: sim.delivered, dropped: sim.dropped,
    droppedLoop: sim.droppedLoop,
    deliveryRatio: (sim.delivered + sim.dropped)
      ? +(sim.delivered / (sim.delivered + sim.dropped)).toFixed(4) : null,
    trailingDelivery: trailingDelivery(10),
    meanLatencyMs: sim.delivered ? +(sim.latencySum / sim.delivered).toFixed(2) : null,
    convergenceTicks: sim.convergenceTicks,
    failureTick: sim.failureTick,
    routeChanges: sim.routeChanges,
    packetsInFlight: sim.packets.length,
    paused: sim.paused,
    reducedMotion: reducedMotion
  };
}

/* Verification / screenshot hooks. `state` works both as state() and as
 * an object with live properties (state.path, state.tick, ...). */
var stateHook = function () { return snapshot(); };
["ready", "tick", "protocol", "src", "dst", "nodeCount", "links", "linksDown",
 "path", "sent", "delivered", "dropped", "deliveryRatio", "meanLatencyMs",
 "convergenceTicks", "failureTick", "routeChanges", "packetsInFlight",
 "paused", "reducedMotion"].forEach(function (key) {
  Object.defineProperty(stateHook, key, {
    enumerable: true,
    get: function () { return snapshot()[key]; }
  });
});
window.__smartroute = {
  killLink: killLink,
  killBusiestLink: function () { return killLink(); },
  state: stateHook,
  reset: resetSim,
  setProtocol: setProtocol,
  linkCost: linkCost,
  dijkstra: dijkstra
};

/* ---------------- rendering -------------------------------------------- */
var canvas = document.getElementById("map");
var ctx = canvas.getContext("2d");

function costColour(link) {
  if (!link.up) return "#9aa39c";
  var ratio = linkCost(link) / Math.max(1, link.base_latency_ms);
  if (ratio < 1.35) return "#0f766e";
  if (ratio < 2.4) return "#d97706";
  return "#b3261e";
}

function draw(progress) {
  var W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = "#fffdf8";
  ctx.fillRect(0, 0, W, H);

  var pathLinks = {};
  if (sim.path) {
    for (var i = 0; i + 1 < sim.path.length; i++) {
      var pl = linkBetween(sim.path[i], sim.path[i + 1]);
      if (pl) pathLinks[pl.id] = true;
    }
  }

  sim.links.forEach(function (l) {
    var a = sim.nodes[l.a], b = sim.nodes[l.b];
    ctx.beginPath();
    ctx.moveTo(a.x, a.y);
    ctx.lineTo(b.x, b.y);
    if (!l.up) {
      ctx.setLineDash([6, 6]);
      ctx.strokeStyle = "#9aa39c";
      ctx.lineWidth = 2;
    } else if (pathLinks[l.id]) {
      ctx.setLineDash([]);
      ctx.strokeStyle = "#1c2420";
      ctx.lineWidth = 7;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.strokeStyle = costColour(l);
      ctx.lineWidth = 3.5;
    } else {
      ctx.setLineDash([]);
      ctx.strokeStyle = costColour(l);
      ctx.globalAlpha = 0.55;
      ctx.lineWidth = 1.6 + Math.min(2.4, l.load * 0.7);
    }
    ctx.stroke();
    ctx.globalAlpha = 1;
    ctx.setLineDash([]);
    if (!l.up) {
      var mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      ctx.strokeStyle = "#b3261e";
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      ctx.moveTo(mx - 6, my - 6); ctx.lineTo(mx + 6, my + 6);
      ctx.moveTo(mx + 6, my - 6); ctx.lineTo(mx - 6, my + 6);
      ctx.stroke();
    }
  });

  // Packets
  sim.packets.forEach(function (p) {
    var from = sim.nodes[p.node];
    var x = from.x, y = from.y;
    if (p.next !== null && !reducedMotion) {
      var to = sim.nodes[p.next];
      var t = Math.min(1, progress);
      x = from.x + (to.x - from.x) * t;
      y = from.y + (to.y - from.y) * t;
    }
    ctx.beginPath();
    ctx.arc(x, y, 5, 0, Math.PI * 2);
    ctx.fillStyle = p.stall > 0 ? "#b3261e" : "#1c2420";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#fffdf8";
    ctx.stroke();
  });

  // Nodes
  sim.nodes.forEach(function (n) {
    var isSrc = n.id === sim.src, isDst = n.id === sim.dst;
    ctx.beginPath();
    ctx.arc(n.x, n.y, isSrc || isDst ? 15 : 11, 0, Math.PI * 2);
    ctx.fillStyle = isSrc ? "#0f766e" : isDst ? "#d97706" : "#fffdf8";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#1c2420";
    ctx.stroke();
    ctx.fillStyle = isSrc || isDst ? "#ffffff" : "#1c2420";
    ctx.font = "bold 10px ui-sans-serif, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(String(n.id), n.x, n.y);
    if (isSrc || isDst) {
      ctx.fillStyle = "#1c2420";
      ctx.font = "bold 11px ui-sans-serif, system-ui, sans-serif";
      ctx.fillText(isSrc ? "SRC" : "DST", n.x, n.y - 26);
    }
  });
}

function setText(id, value) {
  var el = document.getElementById(id);
  if (el) el.textContent = value;
}
function renderStats() {
  setText("stat-protocol", sim.protocol === "smartroute" ? "SmartRoute" : "Static baseline");
  setText("stat-tick", String(sim.tick));
  setText("stat-path", sim.path ? sim.path.join(" → ") : "no route");
  setText("stat-convergence",
    sim.failureTick === null ? "no failure yet"
    : sim.convergenceTicks !== null ? "converged in " + sim.convergenceTicks + " ticks"
    : "converging… (" + (sim.tick - sim.failureTick) + " ticks since failure)");
  setText("stat-delivery", (sim.delivered + sim.dropped)
    ? Math.round((sim.delivered / (sim.delivered + sim.dropped)) * 100) + "%" : "—");
  setText("stat-latency", sim.delivered
    ? (sim.latencySum / sim.delivered).toFixed(1) + " ms" : "—");
  setText("stat-counts", sim.delivered + " / " + sim.sent);
  setText("stat-dropped", String(sim.dropped));
  setText("stat-routes", String(sim.routeChanges));
  setText("stat-down", String(sim.links.filter(function (l) { return !l.up; }).length));
}

/* ---------------- interaction ------------------------------------------ */
function nearestLink(x, y) {
  var best = null, bestDist = 14; // px hit tolerance in canvas coords
  sim.links.forEach(function (l) {
    if (!l.up) return;
    var a = sim.nodes[l.a], b = sim.nodes[l.b];
    var dx = b.x - a.x, dy = b.y - a.y;
    var len2 = dx * dx + dy * dy || 1;
    var t = Math.max(0, Math.min(1, ((x - a.x) * dx + (y - a.y) * dy) / len2));
    var px = a.x + t * dx, py = a.y + t * dy;
    var d = Math.hypot(x - px, y - py);
    if (d < bestDist) { bestDist = d; best = l; }
  });
  return best;
}

canvas.addEventListener("click", function (ev) {
  var rect = canvas.getBoundingClientRect();
  var x = (ev.clientX - rect.left) * (canvas.width / rect.width);
  var y = (ev.clientY - rect.top) * (canvas.height / rect.height);
  var link = nearestLink(x, y);
  if (link) killLink(link.id);
});

document.getElementById("btn-kill").addEventListener("click", function () { killLink(); });
document.getElementById("btn-reset").addEventListener("click", resetSim);
document.getElementById("btn-smart").addEventListener("click", function () { setProtocol("smartroute"); });
document.getElementById("btn-static").addEventListener("click", function () { setProtocol("static"); });
var pauseBtn = document.getElementById("btn-pause");
function togglePause() {
  sim.paused = !sim.paused;
  pauseBtn.textContent = sim.paused ? "Resume" : "Pause";
  pauseBtn.setAttribute("aria-pressed", String(sim.paused));
}
pauseBtn.addEventListener("click", togglePause);

document.addEventListener("keydown", function (ev) {
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
  var tag = (ev.target && ev.target.tagName) || "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  var key = ev.key.toLowerCase();
  if (key === "k") { killLink(); }
  else if (key === "r") { resetSim(); }
  else if (key === "s") { setProtocol(sim.protocol === "smartroute" ? "static" : "smartroute"); }
  else if (key === " " && ev.target === canvas) { ev.preventDefault(); togglePause(); }
});

/* ---------------- boot: loading state, then start ---------------------- */
sim = freshSim("smartroute");
recomputeRoutes("init");
draw(0);
renderStats();

var lastTickAt = performance.now();
function frame(now) {
  if (!sim.paused) {
    var elapsed = now - lastTickAt;
    if (elapsed >= TICK_MS) {
      lastTickAt = now;
      stepTick();
      draw(0);
    } else {
      draw(elapsed / TICK_MS);
    }
  }
  requestAnimationFrame(frame);
}

window.setTimeout(function () {
  sim.ready = true;
  var loading = document.getElementById("loading");
  if (loading) loading.hidden = true;
  if (reducedMotion) {
    // No continuous animation: step discretely, packets snap node to node.
    window.setInterval(function () {
      if (!sim.paused) { stepTick(); draw(0); }
    }, 900);
  } else {
    lastTickAt = performance.now();
    requestAnimationFrame(frame);
  }
}, 300);
