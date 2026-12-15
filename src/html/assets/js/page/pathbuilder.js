SiteRMAuth.setupAjaxAuth();
var configdata = fetchConfig();
var sitename = configdata ? configdata["general"]["sitename"] : null;

var FINAL_STATES = ["activated", "failed", "expired", "deleted"];
var POLL_MS = 5000;
var TP_KEY = "ietf-network-topology:termination-point";

var net = {nodes: {}, adj: {}};
var pins = [];
var lastDry = null; // {key, doc}
var dryReq = null;
var dryTimer = null;
var dryCount = 0;
var previewReq = null;
var poll = {id: null, timer: null, req: null};

function byId(id) {
    return document.getElementById(id);
}

function el(tag, text, cls) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) {
        node.textContent = text;
    }
    if (cls) {
        node.className = cls;
    }
    return node;
}

function parseProblem(xhr) {
    var doc = null;
    try {
        doc = JSON.parse(xhr.responseText);
    } catch (e) {
        doc = null;
    }
    if (doc && typeof doc === "object") {
        return doc;
    }
    return {title: "HTTP " + xhr.status, detail: xhr.statusText || "Request failed", status: xhr.status};
}

// Field errors ---------------------------------------------------------

function clearErrors() {
    $(".pb-error").each(function() {
        $(this).empty();
    });
    $(".is-invalid").removeClass("is-invalid").removeAttr("aria-invalid");
    $("#pb_maxfit").empty();
}

function setFieldError(errEl, detail) {
    var line = el("div", detail);
    errEl.appendChild(line);
    var target = errEl.getAttribute("data-for");
    if (target && byId(target)) {
        byId(target).classList.add("is-invalid");
        byId(target).setAttribute("aria-invalid", "true");
    }
}

// Longest data-pointer prefix wins, so /connections/0/terminals/0/node lands on the first hop.
function errorElementFor(pointer) {
    var best = null;
    var bestLen = -1;
    $(".pb-error[data-pointer]").each(function() {
        var toks = this.getAttribute("data-pointer").split(" ");
        for (var i = 0; i < toks.length; i++) {
            var tok = toks[i];
            if ((pointer === tok || pointer.indexOf(tok + "/") === 0) && tok.length > bestLen) {
                best = this;
                bestLen = tok.length;
            }
        }
    });
    return best;
}

function showProblem(problem) {
    clearErrors();
    var general = byId("pb_general");
    var head = (problem.title || "Error") + (problem.detail ? ": " + problem.detail : "");
    general.textContent = head;
    (problem.errors || []).forEach(function(err) {
        var target = errorElementFor(String(err.pointer || ""));
        if (target) {
            setFieldError(target, err.detail || problem.detail || "Invalid value");
        } else {
            general.appendChild(el("div", (err.pointer || "") + " " + (err.detail || "")));
        }
    });
    var slug = String(problem.type || "").split("/").pop();
    var max = problem.max_capacity;
    if ((slug === "insufficient-bandwidth" || slug === "above-max-policy-rate") && typeof max === "number") {
        var btn = el("button", "Use " + max + " Mbit/s", "btn btn-outline-primary mt-2");
        btn.type = "button";
        btn.addEventListener("click", function() {
            byId("pb_unit").value = "mbps";
            byId("pb_capacity").value = String(max);
            scheduleDry();
        });
        byId("pb_maxfit").appendChild(btn);
    }
}

// Topology -------------------------------------------------------------

function tpsOf(node) {
    return (net.nodes[node] && net.nodes[node][TP_KEY]) || [];
}

function findTp(node, port) {
    var tps = tpsOf(node);
    for (var i = 0; i < tps.length; i++) {
        if (tps[i]["tp-id"] === port) {
            return tps[i];
        }
    }
    return null;
}

function loadNetwork() {
    $.ajax({
        url: "/api/" + sitename + "/topo/network",
        dataType: "json",
        error: function(xhr, status, error) {
            byId("pb_load_status").textContent = "Failed to load topology: HTTP " + xhr.status;
            showAjaxWarning("Failed to load topology", escapeHtml(`HTTP ${xhr.status} - ${error} - xhr: ${xhr.responseText}`));
        },
        success: function(json) {
            var networks = (json["ietf-network:networks"] || {})["network"] || [];
            var site = networks[0] || {};
            (site["node"] || []).forEach(function(n) {
                net.nodes[n["node-id"]] = n;
                net.adj[n["node-id"]] = net.adj[n["node-id"]] || {};
            });
            (site["ietf-network-topology:link"] || []).forEach(function(l) {
                var a = (l["source"] || {})["source-node"];
                var b = (l["destination"] || {})["dest-node"];
                if (a in net.adj && b in net.adj) {
                    net.adj[a][b] = true;
                    net.adj[b][a] = true;
                }
            });
            byId("pb_load_status").textContent = Object.keys(net.nodes).length ? "" : "The site topology has no devices.";
            fillNodeSelect("pb_first_node", Object.keys(net.nodes).sort());
            onFirstNode();
        },
    });
}

function fillNodeSelect(id, names) {
    var sel = byId(id);
    var keep = sel.value;
    sel.textContent = "";
    names.forEach(function(name) {
        var opt = el("option", name);
        opt.value = name;
        sel.appendChild(opt);
    });
    if (names.indexOf(keep) >= 0) {
        sel.value = keep;
    }
}

function fillPortSelect(id, node, skipPort) {
    var sel = byId(id);
    var keep = sel.value;
    sel.textContent = "";
    var ids = tpsOf(node).map(function(tp) {
        return tp["tp-id"];
    }).filter(function(p) {
        return p !== skipPort;
    }).sort();
    ids.forEach(function(p) {
        var opt = el("option", p);
        opt.value = p;
        sel.appendChild(opt);
    });
    if (ids.indexOf(keep) >= 0) {
        sel.value = keep;
    }
}

function reachableFrom(start) {
    var seen = {};
    seen[start] = true;
    var queue = [start];
    while (queue.length) {
        var cur = queue.shift();
        Object.keys(net.adj[cur] || {}).forEach(function(nxt) {
            if (!seen[nxt]) {
                seen[nxt] = true;
                queue.push(nxt);
            }
        });
    }
    return Object.keys(seen).filter(function(n) {
        // The first node itself counts only when it is a switch (both ends on one switch).
        return n !== start || (net.nodes[n]["siterm:type"] === "switch" && tpsOf(n).length > 1);
    }).sort();
}

function portHint(tp) {
    if (!tp) {
        return "";
    }
    var bits = [];
    if (tp["siterm:free-vlans"]) {
        bits.push("free VLANs " + tp["siterm:free-vlans"]);
    }
    var bw = tp["siterm:bandwidth"];
    if (bw && bw.available !== undefined) {
        bits.push("available " + bw.available + " of " + bw.capacity + " Mbit/s");
    }
    bits.push("QoS " + (tp["siterm:qos-enforced"] ? "enforced" : "not enforced"));
    if (tp["siterm:link-state"]) {
        bits.push("link " + tp["siterm:link-state"]);
    }
    return bits.join("; ");
}

function poolHint() {
    var seen = {};
    var parts = [];
    [["pb_first_node", "pb_first_port"], ["pb_last_node", "pb_last_port"]].forEach(function(ids) {
        var tp = findTp(byId(ids[0]).value, byId(ids[1]).value);
        ((tp && tp["siterm:ip-pools"]) || []).forEach(function(p) {
            if (!seen[p.prefix]) {
                seen[p.prefix] = true;
                parts.push(p.prefix + " (" + p.free + " free)");
            }
        });
    });
    byId("pb_pool_hint").textContent = parts.length ? "Pools on the chosen ports: " + parts.join(", ") + ". Empty picks one." : "";
}

function onFirstNode() {
    fillPortSelect("pb_first_port", byId("pb_first_node").value);
    fillNodeSelect("pb_last_node", reachableFrom(byId("pb_first_node").value));
    onFirstPort();
}

function onFirstPort() {
    byId("pb_first_hint").textContent = portHint(findTp(byId("pb_first_node").value, byId("pb_first_port").value));
    var sameNode = byId("pb_last_node").value === byId("pb_first_node").value;
    fillPortSelect("pb_last_port", byId("pb_last_node").value, sameNode ? byId("pb_first_port").value : null);
    onLastPort();
}

function onLastNode() {
    onFirstPort();
}

function onLastPort() {
    byId("pb_last_hint").textContent = portHint(findTp(byId("pb_last_node").value, byId("pb_last_port").value));
    byId("pb_ip_0_label").textContent = "Assign an IP on this VLAN to " + byId("pb_first_node").value + " " + byId("pb_first_port").value + "?";
    byId("pb_ip_1_label").textContent = "Assign an IP on this VLAN to " + byId("pb_last_node").value + " " + byId("pb_last_port").value + "?";
    poolHint();
    pins = [];
    resetResult();
    onChange();
}

// Intent body ----------------------------------------------------------

function utcToRfc3339(value) {
    var ms = Date.parse(value.length === 16 ? value + ":00Z" : value + "Z");
    return Number.isNaN(ms) ? null : new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
}

function vlanValue() {
    var raw = byId("pb_vlan").value.trim();
    if (raw === "") {
        return "any";
    }
    return /^\d+$/.test(raw) ? Number(raw) : raw;
}

function buildIntent() {
    var first = {node: byId("pb_first_node").value, port: byId("pb_first_port").value};
    var last = {node: byId("pb_last_node").value, port: byId("pb_last_port").value};
    var vlan = vlanValue();
    var terms = [first, last].map(function(t, i) {
        var term = {node: t.node, port: t.port, vlan_tag: vlan};
        if (byId("pb_ip_" + i).checked) {
            var addr = byId("pb_addr_" + i).value.trim();
            term.assign_ip = addr === "" ? true : addr;
        }
        return term;
    });
    var bw = {qos_class: byId("pb_class").value};
    if (bw.qos_class !== "bestEffort") {
        bw.capacity = Number(byId("pb_capacity").value);
        bw.unit = byId("pb_unit").value;
    }
    var conn = {
        name: (first.node + "-" + last.node).replace(/[^A-Za-z0-9_.:\/-]/g, "_").slice(0, 64),
        bandwidth: bw,
        terminals: terms,
    };
    var pool = byId("pb_pool").value.trim();
    if (pool) {
        conn.ip_address_pool = {prefix: pool};
    }
    if (pins.length) {
        conn.hops = pins.map(function(h) {
            return {node: h.node, port: h.port};
        });
    }
    var schedule = {end: null};
    if (!byId("pb_start_now").checked && byId("pb_start").value) {
        schedule.start = utcToRfc3339(byId("pb_start").value);
    }
    if (!byId("pb_end_none").checked && byId("pb_end").value) {
        schedule.end = utcToRfc3339(byId("pb_end").value);
    }
    var body = {};
    var alias = byId("pb_alias").value.trim();
    if (alias) {
        body.alias = alias;
    }
    body.connections = [conn];
    body.schedule = schedule;
    return body;
}

function bodyKey() {
    var body = buildIntent();
    delete body.alias; // alias does not change the resolved path
    return JSON.stringify(body);
}

function localCheck() {
    var problems = [];
    if (!byId("pb_first_port").value || !byId("pb_last_port").value) {
        return [["pb_dry_status", "Choose the first and last hop."]];
    }
    if (byId("pb_class").value !== "bestEffort" && !(Number(byId("pb_capacity").value) > 0)) {
        problems.push(["pb_capacity_err", "Enter a capacity for this class."]);
    }
    var s = byId("pb_start").value;
    var e = byId("pb_end").value;
    if (!byId("pb_start_now").checked && !s) {
        problems.push(["pb_start_err", "Enter a start time in UTC."]);
    }
    if (!byId("pb_end_none").checked) {
        if (!e) {
            problems.push(["pb_end_err", "Enter an end time in UTC, or tick No end."]);
        } else if (Date.parse(utcToRfc3339(e)) <= Date.now()) {
            problems.push(["pb_end_err", "The end must be in the future."]);
        } else if (!byId("pb_start_now").checked && s && utcToRfc3339(e) <= utcToRfc3339(s)) {
            problems.push(["pb_end_err", "The end must be after the start."]);
        }
    }
    return problems;
}

// Dry run --------------------------------------------------------------

function resetResult() {
    lastDry = null;
    byId("pb_paths").textContent = "";
    byId("pb_submit").disabled = true;
    byId("pb_frame").removeAttribute("srcdoc");
    byId("pb_preview_status").textContent = "The diagram appears after a dry run.";
}

function onChange() {
    byId("pb_json").textContent = JSON.stringify(buildIntent(), null, 2);
    byId("pb_submit").disabled = !(lastDry && lastDry.key === bodyKey());
    var ready = !!(byId("pb_first_port").value && byId("pb_last_port").value);
    byId("pb_dry").disabled = !ready;
}

function scheduleDry() {
    onChange();
    clearTimeout(dryTimer);
    dryTimer = setTimeout(runDry, 400);
}

function runDry() {
    clearErrors();
    byId("pb_general").textContent = "";
    var problems = localCheck();
    if (problems.length) {
        problems.forEach(function(p) {
            var target = byId(p[0]);
            if (p[0] === "pb_dry_status") {
                target.textContent = p[1];
            } else {
                setFieldError(target, p[1]);
            }
        });
        return;
    }
    if (dryReq) {
        dryReq.abort();
    }
    var mine = ++dryCount;
    var key = bodyKey();
    byId("pb_dry_status").textContent = "Running dry run...";
    byId("pb_submit").disabled = true;
    dryReq = $.ajax({
        url: "/api/" + sitename + "/intents?dry_run=true",
        type: "POST",
        contentType: "application/json",
        data: JSON.stringify(buildIntent()),
        dataType: "json",
        error: function(xhr, status) {
            if (status === "abort" || mine !== dryCount) {
                return;
            }
            byId("pb_dry_status").textContent = "Dry run failed.";
            byId("pb_paths").textContent = "";
            lastDry = null;
            showProblem(parseProblem(xhr));
        },
        success: function(doc) {
            if (mine !== dryCount) {
                return;
            }
            lastDry = {key: key, doc: doc};
            byId("pb_dry_status").textContent = "Dry run finished.";
            renderDry(doc);
            previewDiagram(doc);
            onChange();
        },
    });
}

function hopLabel(h) {
    if (typeof h === "string") {
        return h;
    }
    return h.node + (h.port ? " " + h.port : "");
}

function asHop(h) {
    return typeof h === "string" ? {node: h} : {node: h.node, port: h.port};
}

function isPinned(h) {
    return pins.some(function(p) {
        return p.node === h.node && p.port === h.port;
    });
}

function hopsList(path, pinnable) {
    var wrap = el("div");
    path.forEach(function(h, i) {
        var middle = i > 0 && i < path.length - 1;
        if (pinnable && middle) {
            var hop = asHop(h);
            var b = el("button", hopLabel(h), "btn btn-sm btn-outline-secondary pb-hop");
            b.type = "button";
            b.setAttribute("aria-pressed", isPinned(hop) ? "true" : "false");
            b.title = "Pin this hop";
            b.addEventListener("click", function() {
                if (isPinned(hop)) {
                    pins = pins.filter(function(p) {
                        return !(p.node === hop.node && p.port === hop.port);
                    });
                } else {
                    pins.push(hop);
                }
                renderPins();
                scheduleDry();
            });
            wrap.appendChild(b);
        } else {
            wrap.appendChild(el("span", hopLabel(h), "pb-hop"));
        }
    });
    return wrap;
}

function renderPins() {
    byId("pb_pins").textContent = pins.length ? "Pinned hops: " + pins.map(hopLabel).join(", ") : "No pinned hops.";
    byId("pb_unpin").hidden = !pins.length;
}

function pathItem(title, path, vlanText, avail, fits, chosen, onUse) {
    var li = el("li", null, "pb-path" + (fits ? "" : " pb-nofit"));
    li.appendChild(el("strong", title));
    li.appendChild(hopsList(path, chosen));
    var facts = vlanText + "; available bandwidth " + (avail === null || avail === undefined ? "unknown" : avail + " Mbit/s");
    if (!fits) {
        facts += "; does not fit the requested bandwidth";
    }
    li.appendChild(el("div", facts, "small"));
    if (onUse) {
        var b = el("button", "Use this path", "btn btn-sm btn-outline-secondary mt-2");
        b.type = "button";
        b.disabled = !fits;
        b.addEventListener("click", onUse);
        li.appendChild(b);
    }
    return li;
}

function renderDry(doc) {
    var list = byId("pb_paths");
    list.textContent = "";
    var conn = (doc.connections || [])[0];
    if (!conn) {
        return;
    }
    var chosen = conn.path || [];
    list.appendChild(pathItem("Selected path", chosen, "VLAN " + conn.vlan_tag, (conn.bandwidth || {}).path_available, true, true, null));
    (conn.alternatives || []).slice(0, 2).forEach(function(alt, i) {
        var path = alt.path || [];
        list.appendChild(pathItem("Alternative " + (i + 1), path, "free VLANs " + (alt.free_vlans || "none"), alt.path_available, alt.fits !== false, false, function() {
            pins = path.slice(1, -1).map(asHop);
            renderPins();
            scheduleDry();
        }));
    });
    (conn.warnings || []).forEach(function(w) {
        var li = el("li", "Warning: " + w, "pb-path small");
        list.appendChild(li);
    });
    var vb = el("button", "Use VLAN " + conn.vlan_tag, "btn btn-sm btn-outline-secondary mb-2");
    vb.type = "button";
    vb.addEventListener("click", function() {
        byId("pb_vlan").value = String(conn.vlan_tag);
        scheduleDry();
    });
    list.appendChild(el("li", null, "pb-path")).appendChild(vb);
    (conn.terminals || []).forEach(function(t, i) {
        var hint = byId("pb_addr_" + i + "_hint");
        var addr = byId("pb_addr_" + i);
        if (t.ip) {
            hint.textContent = "Offered address: " + t.ip;
            addr.placeholder = t.ip;
        } else {
            hint.textContent = "";
            addr.placeholder = "";
        }
    });
}

function previewDiagram(doc) {
    var conn = (doc.connections || [])[0];
    if (!conn || !conn.path) {
        return;
    }
    if (previewReq) {
        previewReq.abort();
    }
    byId("pb_preview_status").textContent = "Rendering diagram...";
    previewReq = $.ajax({
        url: "/api/" + sitename + "/topo/archify/preview",
        type: "POST",
        contentType: "application/json",
        data: JSON.stringify({
            path: conn.path.map(function(h) {
                return {node: h.node, port: h.port};
            }),
            vlan_tag: conn.vlan_tag,
            view: byId("pb_view").value,
        }),
        dataType: "text",
        error: function(xhr, status) {
            if (status === "abort") {
                return;
            }
            byId("pb_preview_status").textContent = "Diagram failed: HTTP " + xhr.status + " " + parseProblem(xhr).detail;
        },
        success: function(html) {
            byId("pb_preview_status").textContent = "";
            byId("pb_frame").srcdoc = html;
        },
    });
}

// Submit and follow ----------------------------------------------------

function submitIntent() {
    clearErrors();
    byId("pb_general").textContent = "";
    var btn = byId("pb_submit");
    btn.disabled = true;
    byId("pb_submit_hint").textContent = "Submitting...";
    $.ajax({
        url: "/api/" + sitename + "/intents",
        type: "POST",
        contentType: "application/json",
        headers: {"Idempotency-Key": crypto.randomUUID()},
        data: JSON.stringify(buildIntent()),
        dataType: "json",
        error: function(xhr) {
            byId("pb_submit_hint").textContent = "Submit failed.";
            showProblem(parseProblem(xhr));
        },
        success: function(rec) {
            byId("pb_submit_hint").textContent = "Submitted.";
            lastDry = null; // a new submit needs a fresh dry run
            showStatus(rec);
            pollStart(rec.id);
        },
    });
}

function showStatus(rec) {
    var box = byId("pb_status");
    box.textContent = "";
    box.appendChild(el("div", "State: " + rec.state, "font-weight-bold"));
    if (rec.error) {
        box.appendChild(el("div", "Error: " + rec.error, "pb-error"));
    }
    box.appendChild(el("div", "Intent " + rec.id, "pb-muted small"));
    var link = el("a", "Local paths");
    link.href = "/localpaths.html";
    box.appendChild(link);
}

function pollStop() {
    clearTimeout(poll.timer);
    if (poll.req) {
        poll.req.abort();
    }
    poll.req = null;
}

function pollStart(id) {
    pollStop();
    poll.id = id;
    pollOnce();
}

function pollOnce() {
    if (!poll.id || document.hidden) {
        return;
    }
    poll.req = $.ajax({
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(poll.id),
        dataType: "json",
        error: function(xhr, status) {
            if (status === "abort") {
                return;
            }
            byId("pb_status").textContent = "Could not read the intent state: HTTP " + xhr.status + ". Retrying.";
            poll.timer = setTimeout(pollOnce, POLL_MS);
        },
        success: function(rec) {
            showStatus(rec);
            if (FINAL_STATES.indexOf(rec.state) >= 0) {
                poll.id = null;
                return;
            }
            poll.timer = setTimeout(pollOnce, POLL_MS);
        },
    });
}

document.addEventListener("visibilitychange", function() {
    if (document.hidden) {
        pollStop();
    } else if (poll.id) {
        pollOnce();
    }
});

// Wiring ---------------------------------------------------------------

function toggleCapacity() {
    byId("pb_capacity_row").hidden = byId("pb_class").value === "bestEffort";
}

function wire() {
    byId("pb_first_node").addEventListener("change", onFirstNode);
    byId("pb_first_port").addEventListener("change", onFirstPort);
    byId("pb_last_node").addEventListener("change", onLastNode);
    byId("pb_last_port").addEventListener("change", onLastPort);
    byId("pb_class").addEventListener("change", function() {
        toggleCapacity();
        scheduleDry();
    });
    ["pb_capacity", "pb_unit", "pb_vlan", "pb_pool", "pb_start", "pb_end"].forEach(function(id) {
        byId(id).addEventListener("change", scheduleDry);
    });
    [0, 1].forEach(function(i) {
        byId("pb_ip_" + i).addEventListener("change", function() {
            byId("pb_addr_" + i).disabled = !this.checked;
            scheduleDry();
        });
        byId("pb_addr_" + i).addEventListener("change", scheduleDry);
    });
    byId("pb_start_now").addEventListener("change", function() {
        byId("pb_start").disabled = this.checked;
        scheduleDry();
    });
    byId("pb_end_none").addEventListener("change", function() {
        byId("pb_end").disabled = this.checked;
        scheduleDry();
    });
    byId("pb_alias").addEventListener("input", onChange);
    byId("pb_view").addEventListener("change", function() {
        if (lastDry) {
            previewDiagram(lastDry.doc);
        }
    });
    byId("pb_dry").addEventListener("click", function() {
        clearTimeout(dryTimer);
        runDry();
    });
    byId("pb_unpin").addEventListener("click", function() {
        pins = [];
        renderPins();
        scheduleDry();
    });
    byId("pb_submit").addEventListener("click", submitIntent);
}

if (sitename) {
    $(document).ready(function() {
        wire();
        toggleCapacity();
        loadNetwork();
    });
}
