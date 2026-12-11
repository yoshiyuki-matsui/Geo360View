(function () {
  function gpxInfoLines(info) {
    if (!info) {
      return [];
    }
    const elevation = (point) => Number.isFinite(point.ele) ? `Elevation: ${point.ele} m` : "";
    const lines = [
      info.timestamp ? `Time: ${info.timestamp}` : "",
      Number.isFinite(info.latitude) && Number.isFinite(info.longitude)
        ? `Lat/Lon: ${info.latitude.toFixed(7)}, ${info.longitude.toFixed(7)}` : "",
      elevation(info),
      info.name,
      info.cmt,
      info.desc,
    ].filter(Boolean);
    for (const point of info.waypoints || []) {
      const description = [point.name, point.cmt, point.desc, elevation(point)].filter(Boolean);
      if (description.length) {
        lines.push(`Waypoint: ${description.join(" · ")}`);
      }
    }
    if (Number.isFinite(info.speed_kmh)) {
      lines.push(`Recorded speed: ${info.speed_kmh} km/h`);
    }
    for (const event of info.events || []) {
      if (event.kind === "observation") {
        lines.push(`Observation: ${event.code}`);
      } else if (event.kind === "acceleration") {
        const threshold = Number.isFinite(event.threshold_g) ? ` (threshold ${event.threshold_g} g)` : "";
        lines.push(`Acceleration exceedance ${event.axis.toUpperCase()}: ${event.peak_g} g${threshold}`);
      }
    }
    return lines;
  }

  function referenceSummary(reference) {
    if (!reference || typeof reference !== "object") {
      return "";
    }
    const parts = [];
    if (reference.label) {
      parts.push(`Reference: ${reference.label}`);
    }
    const distance = Number(reference.distance_m);
    if (Number.isFinite(distance)) {
      parts.push(`distance: ${distance.toFixed(1)} m`);
    }
    return parts.join("  ");
  }

  function drawSnapshotFooter(ctx, width, height, current, reference, gpxInfo) {
    const baseLines = [
      `video: ${current.video || ""}`,
      `frame_index: ${current.frame_index}`,
      referenceSummary(reference)
    ].filter(Boolean);
    const gpxLines = gpxInfoLines(gpxInfo);
    const lineHeight = 20;
    const available = Math.max(0, Math.floor((height - 26) / lineHeight) - baseLines.length);
    const lines = baseLines.concat(gpxLines.length > available && available > 1
      ? gpxLines.slice(0, available - 1).concat(`+${gpxLines.length - available + 1} GPX fields`)
      : gpxLines.slice(0, available));
    ctx.save();
    ctx.font = "14px Arial, sans-serif";
    ctx.textBaseline = "top";
    const boxHeight = lines.length * lineHeight + 14;
    ctx.fillStyle = "rgba(0, 0, 0, 0.64)";
    ctx.fillRect(12, height - boxHeight - 12, Math.min(width - 24, 620), boxHeight);
    ctx.fillStyle = "#f7f7f7";
    lines.forEach((line, index) => {
      ctx.fillText(line, 22, height - boxHeight - 2 + index * lineHeight, Math.max(1, Math.min(width - 44, 600)));
    });
    ctx.restore();
  }

  window.createGpxInfoOverlay = function (initialInfo) {
    const toggle = document.getElementById("gpxInfoToggleButton");
    const panel = document.getElementById("gpxInfoOverlay");
    const list = document.getElementById("gpxInfoLines");
    let info = initialInfo;
    let visible = true;
    let revision = 0;
    const preferenceKey = "geo360view-gpx-info";
    try {
      visible = window.sessionStorage.getItem(preferenceKey) !== "off";
    } catch {
      // The toggle still works when browser storage is unavailable.
    }

    function render() {
      if (!toggle || !panel || !list) {
        return;
      }
      const lines = gpxInfoLines(info);
      toggle.setAttribute("aria-pressed", String(visible));
      toggle.disabled = !lines.length;
      panel.hidden = !visible || !lines.length;
      const items = document.createDocumentFragment();
      for (const line of lines) {
        const item = document.createElement("li");
        item.textContent = line;
        items.appendChild(item);
      }
      list.replaceChildren(items);
    }

    if (toggle) {
      toggle.addEventListener("click", () => {
        visible = !visible;
        try {
          window.sessionStorage.setItem(preferenceKey, visible ? "on" : "off");
        } catch {
          // Keep the in-memory preference for this page.
        }
        render();
      });
    }
    render();

    return {
      setInfo(value) {
        info = value || null;
        revision += 1;
        render();
      },
      get revision() {
        return revision;
      },
      snapshotInfo() {
        return visible ? info : null;
      },
      drawSnapshotFooter,
    };
  };
}());
