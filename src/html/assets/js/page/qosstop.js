SiteRMAuth.setupAjaxAuth();
$(document).ready(function() {
    load_data();
});

// Function to prefill the site dropdown
function prefillSites() {
    var configdata = fetchConfig();
    if (!configdata) {
        return null;
    }
    const dropdown = document.getElementById("f0_sitename");
    const sitename = configdata["general"]["sitename"];
    const opt = document.createElement("option");
    opt.value = sitename;
    opt.textContent = sitename;
    dropdown.appendChild(opt);
    dropdown.value = sitename;
    return sitename;
}

// Function to show the QoS stop currently in effect
function loadState(sitename) {
    $.ajax({
        url: "/api/" + sitename + "/qosstop",
        dataType: "json",
        error: function(xhr, status, error) {
            showAjaxWarning(
                "Failed to load QoS stop state",
                `HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`
            );
            console.error("AJAX error:", status, xhr.responseText);
        },
        success: function(json) {
            const state = document.getElementById("qosstopstate");
            const button = document.getElementById("removebtn");
            if (!json || !json["endtime"]) {
                state.textContent = "No QoS stop in effect. QoS is applied normally.";
                button.disabled = true;
                return;
            }
            const ends = new Date(json["endtime"] * 1000);
            state.textContent =
                "QoS is stopped until " + ends.toISOString() +
                " by " + json["requestedby"] +
                ". Reason: " + json["reason"];
            button.disabled = false;
        },
    });
}

function removeStop() {
    const sitename = document.getElementById("f0_sitename").value;
    $.ajax({
        url: "/api/" + sitename + "/qosstop",
        type: "DELETE",
        success: function(result) {
            newAlert("QoS stop removed: " + JSON.stringify(result), {
                "type": "main"
            });
            loadState(sitename);
        },
        error: function(xhr, status, error) {
            showAjaxWarning(
                "Failed to remove QoS stop",
                `HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`
            );
            console.error("AJAX error:", status, xhr.responseText);
        },
    });
}

function submitForm(formId) {
    const docObj = document.getElementById(formId);
    const params = {};

    for (let i = 0; i < docObj.elements.length; i++) {
        const fieldName = docObj.elements[i].name;
        const fieldValue = docObj.elements[i].value;

        if (fieldName) {
            params[fieldName] = fieldName === "runtime" ? parseInt(fieldValue, 10) : fieldValue;
        }
    }
    const sitename = params["sitename"];
    delete params["sitename"];

    $.ajax({
        url: "/api/" + sitename + "/qosstop",
        type: "POST",
        contentType: "application/json",
        data: JSON.stringify(params),
        success: function(result) {
            params["type"] = "main";
            newAlert("QoS stop recorded: " + JSON.stringify(result), params);
            loadState(sitename);
        },
        error: function(xhr, status, error) {
            showAjaxWarning(
                "Failed to record QoS stop",
                `HTTP ${xhr.status} – ${error} - xhr: ${xhr.responseText}`
            );
            console.error("AJAX error:", status, xhr.responseText);
        },
    });
}

function load_data() {
    const sitename = prefillSites();
    if (sitename) {
        loadState(sitename);
    }
}
