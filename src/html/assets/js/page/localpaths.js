SiteRMAuth.setupAjaxAuth();
var configdata = fetchConfig();
var sitename = configdata ? configdata["general"]["sitename"] : null;

var PAGE_SIZE = 100;
var STARTED_STATES = ["activating", "activated"];
var EDITABLE_STATES = ["committed", "scheduled", "activating", "activated"];
var DELETABLE_STATES = EDITABLE_STATES;
var perm = 0;
var offset = 0;
var openEditor = null;
var listReq = null;

var PERM_LEVELS = {r: 1, read: 1, w: 2, write: 2, rw: 3, readwrite: 3, "read-write": 3, a: 4, admin: 4};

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

// Times are shown and entered in UTC.
function pad(n) {
    return n < 10 ? "0" + n : String(n);
}

function toInput(iso) {
    var d = new Date(iso);
    return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + "T" + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes());
}

function fromInput(value) {
    var ms = Date.parse(value + ":00Z");
    return Number.isNaN(ms) ? null : new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
}

function showTime(iso) {
    return iso ? toInput(iso).replace("T", " ") : "unlimited";
}

function loadPerm() {
    return SiteRMAuth.whoami().then(function(info) {
        var raw = info && info.tokeninfo ? info.tokeninfo.perm : 0;
        perm = typeof raw === "number" ? raw : (PERM_LEVELS[String(raw).toLowerCase()] || 0);
    });
}

function isHostQoS(rec) {
    return (rec.intent || {}).kind === "hostqos";
}

function summarize(rec) {
    if (isHostQoS(rec)) {
        var classes = (rec.intent.classes || []).map(function(cls) {
            return cls.name + " " + cls.commit + (cls.max ? "-" + cls.max : "") + " " + (cls.unit === "gbps" ? "Gbit/s" : "Mbit/s");
        });
        return {terms: "Host QoS on " + (rec.intent.host || "the whole site"), vlan: "", bw: classes.join(", ")};
    }
    var conn =((rec.resolved || {}).connections || (rec.intent || {}).connections || [])[0] || {};
    var terms = (conn.terminals || []).map(function(t) {
        return t.uri || (t.node + " " + t.port);
    }).join(" to ");
    var vlan = conn.vlan_tag;
    if (vlan === undefined) {
        var ts = conn.terminals || [];
        vlan = ts.length && ts[0].vlan_tag !== undefined ? ts[0].vlan_tag : "";
    }
    var bw = conn.bandwidth || {};
    var bwText = bw.qos_class || "";
    if (bw.capacity) {
        bwText += " " + bw.capacity + " " + (bw.unit === "gbps" ? "Gbit/s" : "Mbit/s");
    }
    return {terms: terms, vlan: vlan, bw: bwText};
}

function loadList() {
    if (listReq) {
        listReq.abort();
    }
    byId("lp_status").textContent = "Loading...";
    byId("lp_general").textContent = "";
    var params = {limit: PAGE_SIZE, offset: offset};
    if (byId("lp_state").value) {
        params.state = byId("lp_state").value;
    }
    listReq = $.ajax({
        url: "/api/" + sitename + "/intents",
        data: params,
        dataType: "json",
        error: function(xhr, status) {
            if (status === "abort") {
                return;
            }
            byId("lp_status").textContent = "";
            byId("lp_general").textContent = problemText(parseProblem(xhr));
        },
        success: function(json) {
            var rows = json.intents || [];
            byId("lp_status").textContent = rows.length ? "" : "No local paths. Create one in the path builder.";
            renderRows(rows);
            renderPager(rows.length);
        },
    });
}

function renderPager(count) {
    var pager = byId("lp_pager");
    pager.textContent = "";
    var prev = el("button", "Previous", "btn btn-outline-secondary");
    prev.type = "button";
    prev.disabled = offset === 0;
    prev.addEventListener("click", function() {
        offset = Math.max(0, offset - PAGE_SIZE);
        loadList();
    });
    var next = el("button", "Next", "btn btn-outline-secondary");
    next.type = "button";
    next.disabled = count < PAGE_SIZE;
    next.addEventListener("click", function() {
        offset += PAGE_SIZE;
        loadList();
    });
    pager.appendChild(prev);
    pager.appendChild(next);
}

function renderRows(rows) {
    var body = byId("lp_rows");
    body.textContent = "";
    openEditor = null;
    rows.forEach(function(rec) {
        var s = summarize(rec);
        var tr = document.createElement("tr");
        tr.appendChild(el("td", rec.alias || rec.id));
        tr.appendChild(el("td", s.terms));
        tr.appendChild(el("td", s.vlan, "pb-num"));
        tr.appendChild(el("td", s.bw));
        var st = el("td", rec.state);
        if (rec.error) {
            st.appendChild(el("div", rec.error, "pb-error small"));
        }
        tr.appendChild(st);
        var sched = rec.schedule || {};
        tr.appendChild(el("td", showTime(sched.start)));
        tr.appendChild(el("td", showTime(sched.end)));
        tr.appendChild(el("td", rec.author));
        var actions = el("td");
        var view = el("a", isHostQoS(rec) ? "Host QoS" : "Diagram");
        view.href = isHostQoS(rec) ? "/hostqos.html" : "/api/" + encodeURIComponent(sitename) + "/intents/" + encodeURIComponent(rec.id) + "/archify";
        if (!isHostQoS(rec)) {
            view.target = "_blank";
            view.rel = "noopener";
        }
        actions.appendChild(view);
        addActionButtons(actions, tr, rec);
        tr.appendChild(actions);
        body.appendChild(tr);
    });
}

function actionButton(label, cls, handler) {
    var b = el("button", label, "btn btn-sm " + cls + " ml-2");
    b.type = "button";
    b.addEventListener("click", handler);
    return b;
}

function addActionButtons(actions, tr, rec) {
    // Host QoS changes need admin; path intents need write.
    var change = isHostQoS(rec) ? 4 : 2;
    if (perm >= 4 && EDITABLE_STATES.indexOf(rec.state) >= 0) {
        actions.appendChild(actionButton("Edit times", "btn-outline-secondary", function() {
            toggleEditor(tr, rec);
        }));
    }
    if (isHostQoS(rec) && perm >= 4 && ["scheduled", "activated"].indexOf(rec.state) >= 0) {
        actions.appendChild(actionButton("Edit classes", "btn-outline-secondary", function() {
            window.location.href = "/hostqos.html?edit=" + encodeURIComponent(rec.id);
        }));
    }
    if (perm >= change && DELETABLE_STATES.indexOf(rec.state) >= 0) {
        actions.appendChild(actionButton("Delete", "btn-outline-danger", function() {
            deleteIntent(rec, tr);
        }));
    }
    if (perm >= change && rec.state === "expired") {
        actions.appendChild(actionButton("Submit again", "btn-outline-secondary", function() {
            submitAgain(rec, tr);
        }));
    }
}

function rowMessage(tr, text, isError) {
    var box = tr.querySelector(".lp-msg");
    if (!box) {
        box = el("div");
        box.className = "lp-msg";
        tr.lastChild.appendChild(box);
    }
    box.textContent = text;
    box.classList.toggle("pb-error", !!isError);
}

function deleteIntent(rec, tr) {
    var question = isHostQoS(rec)
        ? "Delete host QoS " + (rec.alias || rec.id) + "? The hosts remove its classes."
        : "Delete path " + (rec.alias || rec.id) + "? This removes the VLAN from the devices.";
    if (!window.confirm(question)) {
        return;
    }
    $.ajax({
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(rec.id),
        type: "DELETE",
        dataType: "json",
        error: function(xhr) {
            rowMessage(tr, problemText(parseProblem(xhr)), true);
        },
        success: function() {
            loadList();
        },
    });
}

function submitAgain(rec, tr) {
    var body = JSON.parse(JSON.stringify(rec.intent || {}));
    delete body.schedule;
    $.ajax({
        url: "/api/" + sitename + "/intents",
        type: "POST",
        contentType: "application/json",
        headers: {"Idempotency-Key": crypto.randomUUID()},
        data: JSON.stringify(body),
        dataType: "json",
        error: function(xhr) {
            rowMessage(tr, problemText(parseProblem(xhr)), true);
        },
        success: function() {
            loadList();
        },
    });
}

// Edit times (admin) ---------------------------------------------------

function toggleEditor(tr, rec) {
    if (openEditor) {
        var wasSame = openEditor.rec === rec;
        openEditor.row.remove();
        openEditor = null;
        if (wasSame) {
            return;
        }
    }
    var row = document.createElement("tr");
    var cell = el("td");
    cell.colSpan = 9;
    var sched = rec.schedule || {};
    var started = STARTED_STATES.indexOf(rec.state) >= 0;
    var etag = null;

    var startGroup = el("div", null, "form-group");
    startGroup.appendChild(el("label", "Start (UTC)"));
    var start = el("input", null, "form-control");
    start.type = "datetime-local";
    start.id = "lp_start_" + rec.id;
    startGroup.firstChild.htmlFor = start.id;
    start.value = sched.start ? toInput(sched.start) : "";
    start.disabled = started;
    var startErr = el("div", null, "pb-error");
    startErr.id = start.id + "_err";
    start.setAttribute("aria-describedby", startErr.id);
    startGroup.appendChild(start);
    if (started) {
        startGroup.appendChild(el("div", "The path has started, so the start cannot change.", "pb-muted small"));
    }
    startGroup.appendChild(startErr);

    var endGroup = el("div", null, "form-group");
    endGroup.appendChild(el("label", "End (UTC)"));
    var end = el("input", null, "form-control");
    end.type = "datetime-local";
    end.id = "lp_end_" + rec.id;
    endGroup.firstChild.htmlFor = end.id;
    end.value = sched.end ? toInput(sched.end) : "";
    var noEnd = el("input", null, "form-check-input");
    noEnd.type = "checkbox";
    noEnd.id = "lp_noend_" + rec.id;
    noEnd.checked = !sched.end;
    end.disabled = noEnd.checked;
    noEnd.addEventListener("change", function() {
        end.disabled = noEnd.checked;
    });
    var noEndWrap = el("div", null, "form-check");
    var noEndLabel = el("label", "No end", "form-check-label");
    noEndLabel.htmlFor = noEnd.id;
    noEndWrap.appendChild(noEnd);
    noEndWrap.appendChild(noEndLabel);
    var endErr = el("div", null, "pb-error");
    endErr.id = end.id + "_err";
    end.setAttribute("aria-describedby", endErr.id);
    endGroup.appendChild(noEndWrap);
    endGroup.appendChild(end);
    endGroup.appendChild(endErr);

    var general = el("div", null, "pb-error");
    general.setAttribute("role", "alert");
    var save = el("button", "Save times", "btn btn-primary");
    save.type = "button";
    var cancel = el("button", "Cancel", "btn btn-outline-secondary ml-2");
    cancel.type = "button";
    cancel.addEventListener("click", function() {
        row.remove();
        openEditor = null;
    });

    function fieldError(input, errBox, detail) {
        errBox.textContent = detail;
        input.classList.add("is-invalid");
        input.setAttribute("aria-invalid", "true");
    }

    function showProblem(p) {
        startErr.textContent = "";
        endErr.textContent = "";
        general.textContent = "";
        start.classList.remove("is-invalid");
        end.classList.remove("is-invalid");
        var placed = false;
        (p.errors || []).forEach(function(e) {
            if (e.pointer === "/schedule/start") {
                fieldError(start, startErr, e.detail || p.detail);
                placed = true;
            } else if (e.pointer === "/schedule/end") {
                fieldError(end, endErr, e.detail || p.detail);
                placed = true;
            }
        });
        if (!placed) {
            // 409 and 412 without a pointer: put the message next to the end field.
            fieldError(end, endErr, problemText(p));
        }
    }

    function patch() {
        var schedule = {};
        if (!started) {
            var s = fromInput(start.value);
            if (!s) {
                showProblem({detail: "Enter a start time in UTC.", errors: [{pointer: "/schedule/start", detail: "Enter a start time in UTC."}]});
                return;
            }
            schedule.start = s;
        }
        if (noEnd.checked) {
            schedule.end = null;
        } else {
            var e = fromInput(end.value);
            if (!e) {
                showProblem({detail: "Enter an end time in UTC, or tick No end.", errors: [{pointer: "/schedule/end", detail: "Enter an end time in UTC, or tick No end."}]});
                return;
            }
            schedule.end = e;
        }
        save.disabled = true;
        $.ajax({
            url: "/api/" + sitename + "/intents/" + encodeURIComponent(rec.id),
            type: "PATCH",
            contentType: "application/merge-patch+json",
            headers: {"If-Match": etag},
            data: JSON.stringify({schedule: schedule}),
            dataType: "json",
            error: function(xhr) {
                save.disabled = false;
                showProblem(parseProblem(xhr));
            },
            success: function() {
                loadList();
            },
        });
    }

    save.disabled = true;
    save.addEventListener("click", patch);
    cell.appendChild(startGroup);
    cell.appendChild(endGroup);
    cell.appendChild(general);
    cell.appendChild(save);
    cell.appendChild(cancel);
    row.appendChild(cell);
    tr.after(row);
    openEditor = {row: row, rec: rec};

    // The ETag comes from the single-resource GET so the PATCH matches the current version.
    $.ajax({
        url: "/api/" + sitename + "/intents/" + encodeURIComponent(rec.id),
        dataType: "json",
        error: function(xhr) {
            showProblem({detail: problemText(parseProblem(xhr))});
        },
        success: function(json, status, xhr) {
            etag = xhr.getResponseHeader("ETag");
            if (!etag) {
                showProblem({detail: "The server sent no ETag, so the times cannot be changed."});
                return;
            }
            save.disabled = false;
        },
    });
}

if (sitename) {
    $(document).ready(function() {
        byId("lp_refresh").addEventListener("click", loadList);
        byId("lp_state").addEventListener("change", function() {
            offset = 0;
            loadList();
        });
        loadPerm().then(loadList);
    });
}
