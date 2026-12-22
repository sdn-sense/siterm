SiteRMAuth.setupAjaxAuth();

var qosSite = null;
var qosHosts = []; // GET /qos "hosts"
var qosKnown = []; // hostnames from GET /hosts
var qosBase = 0; // policy version the editor was loaded from (sent as baseversion)
var qosTimer = null;
var QOS_POLL_MS = 10000;

$(document).ready(function() {
    load_data();
});

// Server data is only ever put into the DOM with textContent / value.
function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) {
        e.textContent = String(text);
    }
    if (cls) {
        e.className = cls;
    }
    return e;
}

function showMsg(text, cls) {
    const box = document.getElementById("qosmsg");
    box.className = "col-md-12 alert " + cls;
    box.textContent = text;
}

function clearMsg() {
    const box = document.getElementById("qosmsg");
    box.className = "col-md-12 d-none";
    box.textContent = "";
}

// Turn an error response into a readable string (FastAPI "detail" may be a string or structured).
function errText(xhr) {
    let detail = xhr.responseText || "";
    try {
        const body = JSON.parse(xhr.responseText);
        if (body && body.detail !== undefined) {
            detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
        }
    } catch (e) {
        // keep the raw text
    }
    return detail;
}

function showError(prefix, xhr) {
    if (xhr.status === 403) {
        showMsg("Forbidden: host QoS is restricted to site administrators.", "alert-danger");
    } else if (xhr.status === 409) {
        showMsg("The policy was changed by someone else. Press Reload to get the latest version, then apply again.", "alert-warning");
    } else if (xhr.status === 400) {
        showMsg("Validation failed: " + errText(xhr), "alert-danger");
    } else {
        showMsg(prefix + ": HTTP " + xhr.status + " " + errText(xhr), "alert-danger");
    }
    console.error("AJAX error:", xhr.status, xhr.responseText);
}

function formatBytes(n) {
    if (typeof n !== "number" || !isFinite(n)) {
        return String(n === undefined || n === null ? "-" : n);
    }
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) {
        n /= 1024;
        i++;
    }
    return n.toFixed(i === 0 ? 0 : 2) + " " + units[i];
}

// tc -j reports rate/ceil in bytes per second.
function formatRate(bytesPerSec) {
    if (typeof bytesPerSec !== "number" || !isFinite(bytesPerSec)) {
        return String(bytesPerSec === undefined || bytesPerSec === null ? "-" : bytesPerSec);
    }
    const bits = bytesPerSec * 8;
    if (bits >= 1e9) {
        return (bits / 1e9).toFixed(2) + " Gbit";
    }
    if (bits >= 1e6) {
        return (bits / 1e6).toFixed(2) + " Mbit";
    }
    return (bits / 1e3).toFixed(2) + " Kbit";
}

function formatTime(ts) {
    return ts ? new Date(ts * 1000).toISOString() : "-";
}

function selectedHost() {
    return document.getElementById("f0_hostname").value;
}

function findHost(hostname) {
    return qosHosts.find(function(h) {
        return h["hostname"] === hostname;
    });
}

// "All hosts" starts with an empty editor so one host's policy is never pushed to the others by accident;
// the base version is the max over all hosts.
function editorHost(hostname) {
    return hostname === "*" ? null : findHost(hostname);
}

function baseVersionFor(hostname) {
    const list = hostname === "*" ? qosHosts : qosHosts.filter(function(h) {
        return h["hostname"] === hostname;
    });
    return list.reduce(function(m, h) {
        return Math.max(m, h["version"] || 0);
    }, 0);
}

function reloadEditor() {
    const hostname = selectedHost();
    const h = editorHost(hostname);
    document.getElementById("f0_config").value = h ? h["config"] || "" : "";
    qosBase = baseVersionFor(hostname);
    renderApplied();
}

function hostChanged() {
    reloadEditor();
}

function renderTable() {
    const body = document.getElementById("qosbody");
    body.replaceChildren();
    const names = qosKnown.slice();
    qosHosts.forEach(function(h) {
        if (names.indexOf(h["hostname"]) < 0) {
            names.push(h["hostname"]);
        }
    });
    names.sort();
    names.forEach(function(name) {
        const h = findHost(name);
        const st = h ? h["status"] : null;
        const tr = el("tr");
        tr.appendChild(el("td", name));
        if (!h) {
            tr.appendChild(el("td", "-"));
            tr.appendChild(el("td", "0"));
            tr.appendChild(el("td", "no policy"));
            tr.appendChild(el("td", "-"));
            tr.appendChild(el("td", "-"));
            tr.appendChild(el("td", ""));
            body.appendChild(tr);
            return;
        }
        tr.appendChild(el("td", h["enabled"] ? "enabled" : "disabled"));
        tr.appendChild(el("td", h["version"]));
        const state = st ? st["state"] : "pending";
        const stateCls = {
            applied: "text-success",
            failed: "text-danger font-weight-bold",
            pending: "text-warning",
            disabled: "text-muted",
        } [state] || "";
        let stateText = state;
        if (st && st["version"] !== h["version"]) {
            stateText += " (reported for v" + st["version"] + ")";
        }
        tr.appendChild(el("td", stateText, stateCls));
        tr.appendChild(el("td", st ? formatTime(st["updatedate"]) : "-"));
        let committed = "-";
        if (st && st["state"] === "applied" && st["applied"] && st["applied"]["committed"]) {
            const c = st["applied"]["committed"];
            committed = Object.keys(c).map(function(d) {
                return d + ": " + c[d];
            }).join(", ") || "-";
        }
        tr.appendChild(el("td", committed));
        tr.appendChild(el("td", st && st["error"] ? st["error"] : "", "text-danger"));
        body.appendChild(tr);
    });
}

function renderApplied() {
    const panel = document.getElementById("appliedpanel");
    panel.replaceChildren();
    const hostname = selectedHost();
    const h = hostname === "*" ? qosHosts.find(function(x) {
        return x["status"] && x["status"]["applied"];
    }) : findHost(hostname);
    const st = h ? h["status"] : null;
    const applied = st ? st["applied"] : null;
    if (!applied) {
        panel.textContent = "Nothing applied on " + (h ? h["hostname"] : "this host") + " yet.";
        return;
    }
    panel.appendChild(el("h5", "Host " + h["hostname"] + " (policy version " + st["version"] + ", " + st["state"] + ")", "h5"));
    panel.appendChild(el("h6", "Admin section as written", "h6"));
    panel.appendChild(el("pre", applied["admin"] || "(none)", "border p-2"));
    const tc = applied["tc"] || {};
    Object.keys(tc).forEach(function(dev) {
        panel.appendChild(el("h6", "tc classes on " + dev, "h6"));
        const wrap = el("div", null, "table-responsive");
        const table = el("table", null, "table table-sm table-bordered");
        const head = el("tr");
        ["Class", "Parent", "Rate", "Ceil", "Bytes sent", "Packets"].forEach(function(t) {
            head.appendChild(el("th", t));
        });
        table.appendChild(el("thead")).appendChild(head);
        const tbody = el("tbody");
        (Array.isArray(tc[dev]) ? tc[dev] : []).forEach(function(c) {
            const stats = c["stats"] || {};
            const tr = el("tr");
            tr.appendChild(el("td", c["handle"]));
            tr.appendChild(el("td", c["parent"] === undefined ? "root" : c["parent"]));
            tr.appendChild(el("td", formatRate(c["rate"])));
            tr.appendChild(el("td", formatRate(c["ceil"])));
            tr.appendChild(el("td", formatBytes(stats["bytes"])));
            tr.appendChild(el("td", stats["packets"] === undefined ? "-" : stats["packets"]));
            tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        panel.appendChild(wrap);
    });
}

function schedulePoll() {
    const pending = qosHosts.some(function(h) {
        return h["status"] && h["status"]["state"] === "pending";
    });
    if (pending && !qosTimer) {
        qosTimer = setInterval(function() {
            loadQoS(false);
        }, QOS_POLL_MS);
    } else if (!pending && qosTimer) {
        clearInterval(qosTimer);
        qosTimer = null;
    }
}

// resetEditor is false on polls so the admin's unsaved text is never overwritten.
function loadQoS(resetEditor) {
    $.ajax({
        url: "/api/" + qosSite + "/qos",
        dataType: "json",
        error: function(xhr) {
            showError("Failed to load QoS state", xhr);
            // Keep polling through transient errors (SiteFE restart); stop only when access is gone.
            if (qosTimer && (xhr.status === 401 || xhr.status === 403)) {
                clearInterval(qosTimer);
                qosTimer = null;
            }
        },
        success: function(json) {
            qosHosts = (json && json["hosts"]) || [];
            renderTable();
            if (resetEditor) {
                reloadEditor();
            } else {
                renderApplied();
            }
            schedulePoll();
        },
    });
}

function loadHosts() {
    $.ajax({
        url: "/api/" + qosSite + "/hosts?limit=100",
        dataType: "json",
        error: function(xhr) {
            showError("Failed to load hosts", xhr);
        },
        complete: function() {
            loadQoS(true);
        },
        success: function(json) {
            const dropdown = document.getElementById("f0_hostname");
            // /hosts returns at most 100 hosts; larger sites reach the rest through "All hosts".
            (json || []).sort(function(a, b) {
                return a["hostname"] < b["hostname"] ? -1 : 1;
            }).forEach(function(h) {
                qosKnown.push(h["hostname"]);
                const opt = document.createElement("option");
                opt.value = h["hostname"];
                opt.textContent = h["hostname"];
                dropdown.appendChild(opt);
            });
        },
    });
}

function targets() {
    const hostname = selectedHost();
    return hostname === "*" ? ["*"] : [hostname];
}

function afterWrite(result, what) {
    showMsg(what + " submitted. Agents report back on their next run.", "alert-success");
    loadQoS(true);
}

function applyPolicy() {
    clearMsg();
    const hostname = selectedHost();
    const payload = {
        hostnames: targets(),
        config: document.getElementById("f0_config").value,
        baseversion: qosBase,
    };
    if (hostname !== "*" && !confirm("Apply this policy to " + hostname + "?")) {
        return;
    }
    if (hostname === "*" && !confirm("Apply this policy to ALL hosts? Their current policies are replaced by the text in the editor.")) {
        return;
    }
    $.ajax({
        url: "/api/" + qosSite + "/qos",
        type: "PUT",
        contentType: "application/json",
        data: JSON.stringify(payload),
        success: function(result) {
            afterWrite(result, "Policy");
        },
        error: function(xhr) {
            showError("Failed to apply policy", xhr);
        },
    });
}

function setState(enabled) {
    clearMsg();
    const hostname = selectedHost();
    if (!confirm((enabled ? "Enable" : "Disable") + " QoS on " + (hostname === "*" ? "ALL hosts" : hostname) + "?")) {
        return;
    }
    $.ajax({
        url: "/api/" + qosSite + "/qos/state",
        type: "PUT",
        contentType: "application/json",
        data: JSON.stringify({
            hostnames: targets(),
            enabled: enabled
        }),
        success: function(result) {
            afterWrite(result, enabled ? "Enable" : "Disable");
        },
        error: function(xhr) {
            showError("Failed to change QoS state", xhr);
        },
    });
}

function load_data() {
    const configdata = fetchConfig();
    if (!configdata) {
        return;
    }
    qosSite = configdata["general"]["sitename"];
    loadHosts();
}
