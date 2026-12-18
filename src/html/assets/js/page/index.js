/* global SiteRMAuth, fetchConfig, $, showAjaxWarning, escapeHtml */

SiteRMAuth.setupAjaxAuth();
var configdata = fetchConfig();
var sitename = configdata ? configdata["general"]["sitename"] : null;
var topoRequest = null;
var topoTimer = null;
var topoGraph = null;
var topoReady = false;

// Fill the switch/server filters; runs synchronously so multiselect.js sees the options on window load.
function loadFilters() {
  $.ajax({
    url: "/api/" + sitename + "/topo/gettopology",
    dataType: "json",
    async: false,
    error: function (xhr, status, error) {
      showAjaxWarning(
        "Failed to load topology",
        escapeHtml(`HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`),
      );
      console.error("AJAX error:", status, xhr.responseText);
    },
    success: function (json) {
      Object.keys(json)
        .sort()
        .forEach(function (name) {
          var devtype = (json[name]["DeviceInfo"] || {})["type"];
          $("#filter" + devtype).append(
            $("<option>", {
              value: name,
              text: name,
            }),
          );
        });
    },
  });
}

// Fill the active path filter from active L2 connections; ?path=<connection id> preselects one.
function loadPaths() {
  var wanted = new URLSearchParams(window.location.search).get("path");
  $.ajax({
    url: "/api/" + sitename + "/topo/paths",
    dataType: "json",
    async: false,
    error: function (xhr, status, error) {
      showAjaxWarning(
        "Failed to load active paths",
        escapeHtml(`HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`),
      );
      console.error("AJAX error:", status, xhr.responseText);
    },
    success: function (paths) {
      paths.forEach(function (path) {
        var vlans = path["vlans"].length
          ? "VLAN " + path["vlans"].join(", ")
          : "no VLAN";
        $("#filterpath").append(
          $("<option>", {
            value: path["id"],
            text:
              vlans +
              " (" +
              (path["state"] || "unknown") +
              "): " +
              path["devices"].join(", "),
            title: path["id"],
          }),
        );
      });
      var found = paths.some(function (path) {
        return path["id"] === wanted;
      });
      if (wanted && found) {
        $("#filterpath").val(wanted);
      } else if (wanted) {
        showAjaxWarning("Active path not found", escapeHtml(wanted));
      }
    },
  });
}

// Fetch the graph with the page's JWT and hand it to the viewer in the sandboxed iframe (no same-origin access to the JWT).
function loadTopology() {
  if (topoRequest) {
    topoRequest.abort();
  }
  var params = {
    switch: $("#filterswitch").val() || [],
    server: $("#filterserver").val() || [],
  };
  if ($("#filterpath").val()) {
    params.path = $("#filterpath").val();
  }
  $("#topo-status").text("Loading topology...");
  topoRequest = $.ajax({
    url: "/api/" + sitename + "/topo/graph",
    data: params,
    traditional: true,
    dataType: "json",
    error: function (xhr, status, error) {
      if (status === "abort") {
        return;
      }
      $("#topo-status").text("");
      showAjaxWarning(
        "Failed to load topology",
        escapeHtml(`HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`),
      );
      console.error("AJAX error:", status, xhr.responseText);
    },
    success: function (graph) {
      $("#topo-status").text("");
      topoGraph = graph;
      sendTopology();
    },
  });
}

function sendTopology() {
  var frame = document.getElementById("topo");
  if (topoGraph && topoReady) {
    frame.contentWindow.postMessage(
      {
        topology: topoGraph,
      },
      "*",
    );
  }
}

// The viewer announces itself once loaded; it may finish before or after the graph arrives.
window.addEventListener("message", function (event) {
  if (
    event.source === document.getElementById("topo").contentWindow &&
    event.data &&
    event.data.topologyReady
  ) {
    topoReady = true;
    sendTopology();
  }
});

// Start loading only after the readiness listener is installed.
if (sitename) {
  document.getElementById("topo").src = "topology/embed.html";
}

function scheduleTopologyLoad() {
  clearTimeout(topoTimer);
  topoTimer = setTimeout(loadTopology, 400);
}
window.scheduleTopologyLoad = scheduleTopologyLoad;

if (sitename) {
  loadFilters();
  loadPaths();
  $(document).ready(loadTopology);
}
