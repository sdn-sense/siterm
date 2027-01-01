SiteRMAuth.setupAjaxAuth();
var configdata = fetchConfig();
var sitename = configdata ? configdata["general"]["sitename"] : null;

var MAX_CLASSES = 16;
var POLL_MS = 5000;
var ADMIN = 4;
var PENDING_STATES = ["submitting", "committed", "activating", "deleting"];
var DELETABLE_STATES = ["committed", "scheduled", "activating", "activated"];
// Classes change in place only once the previous change is active.
var EDITABLE_STATES = ["scheduled", "activated"];
var PERM_LEVELS = {r: 1, read: 1, w: 2, write: 2, rw: 3, readwrite: 3, "read-write": 3, a: 4, admin: 4};
var perm = 0;
var pollTimer = null;
var listReq = null;
// Set while the form edits a booked intent: {id, etag, label}.
var editing = null;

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
    if (xhr.status === 403) {
        return {title: "Forbidden", detail: "Host QoS needs admin permission."};
    }
    try {
        var doc = JSON.parse(xhr.responseText);
        if (doc && typeof doc === "object") {
            return doc;
        }
    } catch (e) {
        // fall through
    }
    return {title: "HTTP " + xhr.status, detail: xhr.statusText || "Request failed", status: xhr.status};
}

function problemText(p) {
    return (p.title || "Error") + (p.detail ? ": " + p.detail : "");
}

function fmtRate(mbps) {
    return mbps >= 1000 && mbps % 100 === 0 ? mbps / 1000 + " Gbit/s" : mbps + " Mbit/s";
}

function utcToRfc3339(value) {
    var ms = Date.parse(value.length === 16 ? value + ":00Z" : value + "Z");
    return Number.isNaN(ms) ? null : new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
}

function showTime(iso) {
    return iso ? iso.replace("T", " ").replace(/:\d\dZ$/, "") : "unlimited";
}

// Field errors ---------------------------------------------------------

function clearErrors() {
    $(".pb-error[data-pointer]").empty();
    byId("hq_general").textContent = "";
    $(".is-invalid").removeClass("is-invalid").removeAttr("aria-invalid");
}

// Longest data-pointer prefix wins, so /classes/1/prefixes/0 lands on the prefixes of class 1.
function errorElementFor(pointer) {
    var best = null;
    var bestLen = -1;
    $(".pb-error[data-pointer]").each(function() {
        var toks = this.getAttribute("data-pointer").split(" ");
        for (var i = 0; i < toks.length; i++) {
            if ((pointer === toks[i] || pointer.indexOf(toks[i] + "/") === 0) && toks[i].length > bestLen) {
                best = this;
                bestLen = toks[i].length;
            }
        }
    });
    return best;
}

function showProblem(problem) {
    clearErrors();
    byId("hq_general").textContent = problemText(problem);
    (problem.errors || []).forEach(function(err) {
        var target = errorElementFor(String(err.pointer || ""));
        if (!target) {
            byId("hq_general").appendChild(el("div", (err.pointer || "") + " " + (err.detail || "")));
            return;
        }
        target.appendChild(el("div", err.detail || problem.detail || "Invalid value"));
        var field = target.getAttribute("data-for");
        if (field && byId(field)) {
            byId(field).classList.add("is-invalid");
            byId(field).setAttribute("aria-invalid", "true");
        }
    });
}

// Classes ----------------------------------------------------------------

function field(row, idx, key, label, input, cols) {
    var id = "hq_c" + idx + "_" + key;
    var group = el("div", null, "form-group " + cols);
    var lab = el("label", label);
    lab.htmlFor = id;
    input.id = id;
    input.className = "form-control";
    input.setAttribute("data-key", key);
    input.setAttribute("aria-describedby", id + "_err");
    input.addEventListener("change", updateJson);
    var err = el("div", null, "pb-error");
    err.id = id + "_err";
    err.setAttribute("data-pointer", "/classes/" + idx + "/" + key);
    err.setAttribute("data-for", id);
    group.appendChild(lab);
    group.appendChild(input);
    group.appendChild(err);
    row.appendChild(group);
}

function textInput(value) {
    var input = el("input");
    input.type = "text";
    input.autocomplete = "off";
    input.value = value || "";
    return input;
}

function numberInput(value) {
    var input = el("input");
    input.type = "number";
    input.inputMode = "numeric";
    input.min = "1";
    input.step = "1";
    input.value = value === undefined || value === null ? "" : value;
    return input;
}

function unitSelect(value) {
    var select = el("select");
    [["gbps", "Gbit/s"], ["mbps", "Mbit/s"]].forEach(function(opt) {
        var option = el("option", opt[1]);
        option.value = opt[0];
        select.appendChild(option);
    });
    select.value = value || "gbps";
    return select;
}

function readClasses() {
    return $("#hq_classes .hq-class").map(function() {
        var out = {};
        $(this).find("[data-key]").each(function() {
            out[this.getAttribute("data-key")] = this.value.trim();
        });
        return out;
    }).get();
}

function renderClasses(classes) {
    var box = byId("hq_classes");
    box.textContent = "";
    classes.forEach(function(cls, idx) {
        var row = el("div", null, "form-row hq-class mb-2");
        field(row, idx, "name", "Name", textInput(cls.name), "col-12 col-md-2");
        field(row, idx, "prefixes", "Prefixes", textInput(cls.prefixes), "col-12 col-md-4");
        field(row, idx, "commit", "Commit", numberInput(cls.commit), "col-6 col-md-2");
        field(row, idx, "max", "Max (empty: commit)", numberInput(cls.max), "col-6 col-md-2");
        field(row, idx, "unit", "Unit", unitSelect(cls.unit), "col-6 col-md-1");
        var actions = el("div", null, "form-group col-6 col-md-1 d-flex align-items-end");
        var remove = el("button", "Remove", "btn btn-outline-secondary");
        remove.type = "button";
        remove.disabled = classes.length === 1;
        remove.setAttribute("aria-label", "Remove class " + (idx + 1));
        remove.addEventListener("click", function() {
            var current = readClasses();
            current.splice(idx, 1);
            renderClasses(current);
        });
        actions.appendChild(remove);
        row.appendChild(actions);
        var rowErr = el("div", null, "pb-error col-12");
        rowErr.setAttribute("data-pointer", "/classes/" + idx);
        row.appendChild(rowErr);
        box.appendChild(row);
    });
    byId("hq_add").disabled = classes.length >= MAX_CLASSES;
    updateJson();
}

// Request body -----------------------------------------------------------

function buildIntent() {
    var body = {kind: "hostqos"};
    var alias = byId("hq_alias").value.trim();
    if (alias) {
        body.alias = alias;
    }
    body.host = byId("hq_host").value || null;
    body.classes = readClasses().map(function(cls) {
        var out = {name: cls.name, prefixes: cls.prefixes.split(/[\s,]+/).filter(Boolean), commit: Number(cls.commit), unit: cls.unit};
        if (cls.max !== "") {
            out.max = Number(cls.max);
        }
        return out;
    });
    var schedule = {end: null};
    if (!byId("hq_start_now").checked && byId("hq_start").value) {
        schedule.start = utcToRfc3339(byId("hq_start").value);
    }
    if (!byId("hq_end_none").checked && byId("hq_end").value) {
        schedule.end = utcToRfc3339(byId("hq_end").value);
    }
    body.schedule = schedule;
    return body;
}

function requestBody() {
    return editing ? {classes: buildIntent().classes} : buildIntent();
}

function updateJson() {
    byId("hq_json").textContent = JSON.stringify(requestBody(), null, 2);
    byId("hq_preview").textContent = "";
}

function renderPreview(doc) {
    var box = byId("hq_preview");
    box.textContent = "";
    (doc.classes || []).forEach(function(cls) {
        box.appendChild(el("h3", cls.name + ": commit " + fmtRate(cls.commit) + ", max " + fmtRate(cls.max), "h6 mt-3"));
        var table = el("table", null, "table table-sm");
        var head = el("tr");
        [["Host", ""], ["NIC", ""], ["Commit", "pb-num"], ["Max", "pb-num"], ["Prefixes", ""]].forEach(function(col) {
            var th = el("th", col[0], col[1]);
            th.scope = "col";
            head.appendChild(th);
        });
        var thead = el("thead");
        thead.appendChild(head);
        table.appendChild(thead);
        var tbody = el("tbody");
        (cls.placement || []).forEach(function(p) {
            var tr = el("tr");
            tr.appendChild(el("td", p.node));
            tr.appendChild(el("td", p.port));
            tr.appendChild(el("td", fmtRate(p.commit), "pb-num"));
            tr.appendChild(el("td", fmtRate(p.max), "pb-num"));
            tr.appendChild(el("td", (p.prefixes || []).join(", ")));
            tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        box.appendChild(table);
    });
}

function send(dryRun) {
    clearErrors();
    var hint = byId("hq_submit_hint");
    hint.textContent = dryRun ? "Checking placement..." : editing ? "Saving..." : "Submitting...";
    var query = dryRun ? "?dry_run=true" : "";
    var req = editing ? {
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(editing.id) + query,
        type: "PATCH",
        contentType: "application/merge-patch+json",
        headers: {"If-Match": editing.etag},
    } : {
        url: "/api/" + sitename + "/intents" + query,
        type: "POST",
        contentType: "application/json",
        headers: dryRun ? {} : {"Idempotency-Key": crypto.randomUUID()},
    };
    $.ajax($.extend(req, {
        data: JSON.stringify(requestBody()),
        dataType: "json",
        error: function(xhr) {
            hint.textContent = dryRun ? "Preview failed." : editing ? "Save failed." : "Submit failed.";
            showProblem(parseProblem(xhr));
        },
        success: function(doc) {
            if (dryRun) {
                hint.textContent = "Placement on the hosts that carry the ranges now.";
                renderPreview(doc);
                return;
            }
            if (editing) {
                stopEdit();
                hint.textContent = "Saved. The hosts apply the new rates on their next run, without removing the classes.";
            } else {
                hint.textContent = "Submitted. State: " + doc.state + ".";
            }
            loadList();
        },
    }));
}

// Edit a booked intent -------------------------------------------------

function setEditMode(on) {
    ["hq_host", "hq_alias", "hq_start_now", "hq_end_none"].forEach(function(id) {
        byId(id).disabled = on;
    });
    byId("hq_start").disabled = on || byId("hq_start_now").checked;
    byId("hq_end").disabled = on || byId("hq_end_none").checked;
    byId("hq_submit").textContent = on ? "Save changes" : "Submit";
    byId("hq_cancel").hidden = !on;
    byId("hq_edit_status").textContent = on
        ? "Editing the classes of " + editing.label + ". Scope and alias stay as booked; change start and end on the Local paths page."
        : "";
}

function stopEdit() {
    editing = null;
    setEditMode(false);
    clearErrors();
    byId("hq_preview").textContent = "";
    byId("hq_alias").value = "";
    renderClasses([{}]);
}

function startEdit(id) {
    clearErrors();
    byId("hq_edit_status").textContent = "Loading the booked classes...";
    // The ETag comes from the single-resource GET so the PATCH matches the current version.
    $.ajax({
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(id),
        dataType: "json",
        error: function(xhr) {
            byId("hq_edit_status").textContent = "";
            showProblem(parseProblem(xhr));
        },
        success: function(rec, status, xhr) {
            var intent = rec.intent || {};
            var etag = xhr.getResponseHeader("ETag");
            if (intent.kind !== "hostqos" || !etag || EDITABLE_STATES.indexOf(rec.state) < 0) {
                byId("hq_edit_status").textContent = "";
                showProblem({title: "Cannot edit", detail: "Only a scheduled or activated host QoS booking can be edited (state: " + rec.state + ")."});
                return;
            }
            editing = {id: rec.id, etag: etag, label: rec.alias || rec.id};
            byId("hq_host").value = intent.host || "";
            byId("hq_alias").value = rec.alias || "";
            renderClasses((intent.classes || []).map(function(cls) {
                return {name: cls.name, prefixes: (cls.prefixes || []).join(", "), commit: cls.commit, max: cls.max, unit: cls.unit || "mbps"};
            }));
            setEditMode(true);
            byId("hq_preview").textContent = "";
            byId("hq_classes").scrollIntoView();
        },
    });
}

// Booked host QoS -------------------------------------------------------

function hostStates(rec, active) {
    var lines = [];
    (rec.connection_ids || []).forEach(function(uri) {
        var entry = active[uri] || {};
        Object.keys(entry).forEach(function(scope) {
            if (scope === "_params") {
                return;
            }
            var params = ((entry[scope] || {}).qos || {})._params || {};
            var name = uri.split("+").pop();
            var states = params.hoststates || {};
            Object.keys(states).sort().forEach(function(host) {
                Object.keys(states[host]).sort().forEach(function(intf) {
                    lines.push(name + " on " + host + " " + intf + ": " + states[host][intf]);
                });
            });
            if (!Object.keys(states).length) {
                lines.push(name + ": no host reported yet");
            }
        });
    });
    return lines;
}

function deleteIntent(rec, button) {
    if (!window.confirm("Delete host QoS " + (rec.alias || rec.id) + "? The hosts remove its classes.")) {
        return;
    }
    button.disabled = true;
    $.ajax({
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(rec.id),
        type: "DELETE",
        dataType: "json",
        error: function(xhr) {
            button.disabled = false;
            byId("hq_list_err").textContent = problemText(parseProblem(xhr));
        },
        success: function() {
            loadList();
        },
    });
}

function renderRows(rows, active) {
    var tbody = byId("hq_rows");
    tbody.textContent = "";
    rows.forEach(function(rec) {
        var intent = rec.intent || {};
        var tr = el("tr");
        tr.appendChild(el("td", rec.alias || rec.id));
        tr.appendChild(el("td", intent.host || "Whole site"));
        var classes = el("td");
        (intent.classes || []).forEach(function(cls) {
            var unit = cls.unit || "mbps";
            var commit = unit === "gbps" ? cls.commit * 1000 : cls.commit;
            var max = cls.max == null ? commit : unit === "gbps" ? cls.max * 1000 : cls.max;
            classes.appendChild(el("div", cls.name + " " + (cls.prefixes || []).join(", ") + ": " + fmtRate(commit) + " to " + fmtRate(max)));
        });
        tr.appendChild(classes);
        var state = el("td", rec.state);
        if (rec.error) {
            state.appendChild(el("div", rec.error, "pb-error"));
        }
        tr.appendChild(state);
        var hosts = el("td");
        hostStates(rec, active).forEach(function(line) {
            hosts.appendChild(el("div", line));
        });
        tr.appendChild(hosts);
        tr.appendChild(el("td", showTime((rec.schedule || {}).start)));
        tr.appendChild(el("td", showTime((rec.schedule || {}).end)));
        var actions = el("td");
        if (perm >= ADMIN && EDITABLE_STATES.indexOf(rec.state) >= 0) {
            var edit = el("button", "Edit", "btn btn-outline-secondary mr-2");
            edit.type = "button";
            edit.addEventListener("click", function() {
                startEdit(rec.id);
            });
            actions.appendChild(edit);
        }
        if (perm >= ADMIN && DELETABLE_STATES.indexOf(rec.state) >= 0) {
            var btn = el("button", "Delete", "btn btn-outline-danger");
            btn.type = "button";
            btn.addEventListener("click", function() {
                deleteIntent(rec, btn);
            });
            actions.appendChild(btn);
        }
        tr.appendChild(actions);
        tbody.appendChild(tr);
    });
}

function loadList() {
    clearTimeout(pollTimer);
    if (listReq) {
        listReq.abort();
    }
    byId("hq_list_status").textContent = "Loading...";
    byId("hq_list_err").textContent = "";
    var intents = $.ajax({url: "/api/" + sitename + "/intents", data: {limit: 500}, dataType: "json"});
    var active = $.ajax({url: "/api/" + sitename + "/frontend/activedeltas", dataType: "json"});
    listReq = intents;
    $.when(intents, active).then(
        function(intentsRes, activeRes) {
            var rows = (intentsRes[0].intents || []).filter(function(rec) {
                return (rec.intent || {}).kind === "hostqos";
            });
            var output = (activeRes[0] || {}).output || {};
            byId("hq_list_status").textContent = rows.length ? "" : "No host QoS booked yet.";
            renderRows(rows, output.hostqos || {});
            if (rows.some(function(rec) { return PENDING_STATES.indexOf(rec.state) >= 0; }) && !document.hidden) {
                pollTimer = setTimeout(loadList, POLL_MS);
            }
        },
        function(xhr, status) {
            if (status === "abort") {
                return;
            }
            byId("hq_list_status").textContent = "";
            byId("hq_list_err").textContent = problemText(parseProblem(xhr));
        }
    );
}

// Setup ------------------------------------------------------------------

function loadHosts() {
    $.ajax({
        url: "/api/" + sitename + "/topo/network",
        dataType: "json",
        error: function(xhr) {
            byId("hq_load_status").textContent = "Failed to load hosts: HTTP " + xhr.status + ". Whole site scope still works.";
        },
        success: function(json) {
            var networks = (json["ietf-network:networks"] || {})["network"] || [];
            var nodes = ((networks[0] || {})["node"] || []).filter(function(n) {
                return n["siterm:type"] === "server";
            });
            nodes.map(function(n) { return n["node-id"]; }).sort().forEach(function(name) {
                var option = el("option", name);
                option.value = name;
                byId("hq_host").appendChild(option);
            });
            byId("hq_load_status").textContent = "";
        },
    });
}

function applyPerm(info) {
    var raw = info && info.tokeninfo ? info.tokeninfo.perm : 0;
    perm = typeof raw === "number" ? raw : (PERM_LEVELS[String(raw).toLowerCase()] || 0);
    var admin = perm >= ADMIN;
    byId("hq_dry").disabled = !admin;
    byId("hq_submit").disabled = !admin;
    byId("hq_perm").textContent = admin ? "" : "Host QoS needs admin permission. You can see what is booked, not change it.";
    loadList();
    var editId = new URLSearchParams(window.location.search).get("edit");
    if (admin && editId) {
        startEdit(editId);
    }
}

function loadPerm() {
    SiteRMAuth.whoami().then(applyPerm, function() {
        applyPerm(null);
    });
}

function wire() {
    byId("hq_add").addEventListener("click", function() {
        var current = readClasses();
        current.push({});
        renderClasses(current);
    });
    ["hq_host", "hq_alias", "hq_start", "hq_end"].forEach(function(id) {
        byId(id).addEventListener("change", updateJson);
    });
    byId("hq_start_now").addEventListener("change", function() {
        byId("hq_start").disabled = this.checked;
        updateJson();
    });
    byId("hq_end_none").addEventListener("change", function() {
        byId("hq_end").disabled = this.checked;
        updateJson();
    });
    byId("hq_dry").addEventListener("click", function() {
        send(true);
    });
    byId("hq_submit").addEventListener("click", function() {
        send(false);
    });
    byId("hq_cancel").addEventListener("click", stopEdit);
    byId("hq_refresh").addEventListener("click", loadList);
    document.addEventListener("visibilitychange", function() {
        if (!document.hidden) {
            loadList();
        }
    });
}

if (sitename) {
    $(document).ready(function() {
        wire();
        renderClasses([{}]);
        loadHosts();
        loadPerm();
    });
}
