(function () {
  "use strict";
  const page = document.body;
  const frame = document.getElementById("topology-frame");
  const status = document.getElementById("topology-status");
  let graph = null;

  function showGraph() {
    if (!graph || !frame.contentWindow) {
      return;
    }
    frame.contentWindow.postMessage({ topology: graph }, "*");
    status.textContent = "";
  }

  window.addEventListener("message", function (event) {
    if (
      event.source === frame.contentWindow &&
      event.data &&
      event.data.topologyReady
    ) {
      showGraph();
    }
  });
  frame.addEventListener("load", showGraph);

  if (page.dataset.graph) {
    graph = JSON.parse(page.dataset.graph);
    showGraph();
    return;
  }

  const token = localStorage.getItem("siterm_access_token");
  const options = {
    method: page.dataset.method,
    credentials: "same-origin",
    headers: {},
  };
  if (token) {
    options.headers.Authorization = "Bearer " + token;
  }
  if (page.dataset.body) {
    options.headers["Content-Type"] = "application/json";
    options.body = page.dataset.body;
  }
  fetch(page.dataset.url, options)
    .then(function (response) {
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      return response.json();
    })
    .then(function (result) {
      graph = result;
      showGraph();
    })
    .catch(function (error) {
      status.textContent = "Topology unavailable: " + error.message;
    });
})();
