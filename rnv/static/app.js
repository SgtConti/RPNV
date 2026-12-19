/* RNV – progressive enhancements. Every form also works without JavaScript. */
(function () {
  "use strict";

  // The ?v= of this script, reused for files loaded later (cache busting).
  const assetVersion = (() => {
    try {
      return new URL(document.currentScript.src).searchParams.get("v") || "";
    } catch (error) {
      return "";
    }
  })();

  function debounce(fn, ms) {
    let timer;
    return function (...args) {
      clearTimeout(timer);
      timer = setTimeout(() => fn(...args), ms);
    };
  }

  // Station autocomplete: fills the hidden station id from /api/stations.
  function setupStation(box) {
    const input = box.querySelector("[data-station-name]");
    const hidden = box.querySelector("[data-station-id]");
    const list = box.querySelector(".suggestions");
    if (!input || !hidden || !list) return;
    let items = [];
    let active = -1;
    let controller = null;
    const listId = input.id + "-suggestions";
    list.id = listId;
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", listId);
    input.setAttribute("aria-expanded", "false");

    function close() {
      list.hidden = true;
      list.replaceChildren();
      items = [];
      active = -1;
      input.setAttribute("aria-expanded", "false");
    }

    function choose(index) {
      const item = items[index];
      if (!item) return;
      input.value = item.name;
      hidden.value = item.id;
      hidden.dispatchEvent(new Event("change", { bubbles: true }));
      close();
    }

    function highlight(index) {
      active = index;
      list.querySelectorAll("[role=option]").forEach((li, i) => {
        li.setAttribute("aria-selected", String(i === index));
        if (i === index) li.scrollIntoView({ block: "nearest" });
      });
    }

    function show(results, note) {
      list.replaceChildren();
      items = results;
      active = -1;
      results.forEach((result, i) => {
        const li = document.createElement("li");
        li.textContent = result.name;
        li.setAttribute("role", "option");
        li.addEventListener("pointerdown", (event) => event.preventDefault());
        li.addEventListener("click", () => choose(i));
        list.appendChild(li);
      });
      if (note) {
        const li = document.createElement("li");
        li.className = "suggestion-note";
        li.textContent = note;
        list.appendChild(li);
      }
      list.hidden = !results.length && !note;
      input.setAttribute("aria-expanded", String(!list.hidden));
    }

    const search = debounce(async (query) => {
      if (controller) controller.abort();
      controller = new AbortController();
      try {
        const response = await fetch("/api/stations?q=" + encodeURIComponent(query), {
          signal: controller.signal,
          headers: { Accept: "application/json" },
        });
        const data = await response.json();
        if (input.value.trim() !== query) return;
        const results = data.results || [];
        show(results, data.error || (results.length ? "" : box.dataset.noResults || ""));
      } catch (error) {
        if (error.name !== "AbortError") show([], box.dataset.failed || "");
      }
    }, 300);

    input.addEventListener("input", () => {
      hidden.value = "";
      const query = input.value.trim();
      if (query.length < 2) {
        close();
        return;
      }
      search(query);
    });
    input.addEventListener("keydown", (event) => {
      if (list.hidden || !items.length) return;
      if (event.key === "ArrowDown") {
        event.preventDefault();
        highlight(Math.min(active + 1, items.length - 1));
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        highlight(Math.max(active - 1, 0));
      } else if (event.key === "Enter") {
        event.preventDefault();
        choose(active >= 0 ? active : 0);
      } else if (event.key === "Escape") {
        close();
      }
    });
    input.addEventListener("blur", () => setTimeout(close, 150));
  }

  document.querySelectorAll("[data-station]").forEach(setupStation);

  // Swap departure and destination.
  document.querySelectorAll("[data-swap]").forEach((button) => {
    button.addEventListener("click", () => {
      const form = button.closest("form");
      [["origin_name", "dest_name"], ["origin_id", "dest_id"]].forEach(([a, b]) => {
        const first = form.elements[a];
        const second = form.elements[b];
        [first.value, second.value] = [second.value, first.value];
      });
      form.dispatchEvent(new Event("change"));
    });
  });

  // Route map: Leaflet is loaded only on pages that show one. Tiles come from this site (/tiles/…).
  let leafletPromise = null;
  function loadLeaflet() {
    if (window.L) return Promise.resolve(window.L);
    if (!leafletPromise) {
      leafletPromise = new Promise((resolve, reject) => {
        const base = "/static/vendor/leaflet/";
        const css = document.createElement("link");
        css.rel = "stylesheet";
        css.href = base + "leaflet.css?v=" + assetVersion;
        document.head.appendChild(css);
        const script = document.createElement("script");
        script.src = base + "leaflet.js?v=" + assetVersion;
        script.onload = () => resolve(window.L);
        script.onerror = () => {
          leafletPromise = null;
          reject(new Error("Leaflet failed to load"));
        };
        document.head.appendChild(script);
      });
    }
    return leafletPromise;
  }

  function setupRouteMap(box) {
    const form = box.closest("form");
    const canvas = box.querySelector(".map-canvas");
    const note = box.querySelector("[data-route-note]");
    let config;
    try {
      config = JSON.parse(box.querySelector("[data-route-config]").textContent);
    } catch (error) {
      return;
    }
    if (!form || !canvas || !config) return;
    let map = null;
    let layer = null;
    let controller = null;
    let lastKey = "";

    function params() {
      const value = (name) => (form.elements[name] ? form.elements[name].value : "");
      const mode = form.querySelector("[name=mode]:checked");
      let products = 0;
      form.querySelectorAll("[name=products]:checked").forEach((box) => {
        products |= Number(box.value) || 0;
      });
      return {
        origin: value("origin_id"),
        dest: value("dest_id"),
        mode: mode ? mode.value : "direct",
        max_changes: Number(value("max_changes")) || 1,
        products: products,
      };
    }

    function isSaved(p) {
      const saved = config.saved;
      return Boolean(
        saved && saved.origin === p.origin && saved.dest === p.dest && saved.mode === p.mode &&
          (p.mode !== "changes" || saved.max_changes === p.max_changes) && saved.products === p.products
      );
    }

    function colour(name, fallback) {
      return getComputedStyle(box).getPropertyValue(name).trim() || fallback;
    }

    function label(text) {
      const span = document.createElement("span");
      span.textContent = text;
      return span;
    }

    async function draw(data, p) {
      const L = await loadLeaflet();
      box.hidden = false;
      if (!map) {
        map = L.map(canvas, { scrollWheelZoom: false, zoomSnap: 0.5 });
        map.attributionControl.setPrefix(false);
        const credit = document.createElement("a");
        credit.textContent = config.attribution || "";
        if (config.attributionUrl) {
          credit.href = config.attributionUrl;
          credit.target = "_blank";
          credit.rel = "noopener";
        }
        L.tileLayer(config.tiles, {
          maxZoom: 18,
          minZoom: 5,
          attribution: config.attributionUrl ? credit.outerHTML : credit.textContent.replace(/[<>&]/g, ""),
        }).addTo(map);
        layer = L.layerGroup().addTo(map);
      }
      map.invalidateSize();
      layer.clearLayers();
      const legColours = [colour("--route-1", "#09419c"), colour("--route-2", "#7b0d1e")];
      const casing = colour("--route-casing", "#ffffff");
      const bounds = L.latLngBounds([]);
      let approx = false;
      // Draw alternatives first, so the main route lies on top.
      data.routes.slice().reverse().forEach((route, reversedIndex) => {
        const main = reversedIndex === data.routes.length - 1;
        route.legs.forEach((leg, i) => {
          approx = approx || leg.approx;
          const lineColour = main ? legColours[i % 2] : colour("--route-alt", "#2a7a6f");
          const options = { weight: main ? 5 : 4, opacity: main ? 0.95 : 0.7, dashArray: leg.approx ? "6 8" : null };
          L.polyline(leg.points, { color: casing, weight: options.weight + 3, opacity: 0.8, interactive: false }).addTo(layer);
          const line = L.polyline(leg.points, { ...options, color: lineColour }).addTo(layer);
          line.bindTooltip(label((leg.line ? leg.line + ": " : "") + leg.from + " → " + leg.to), { sticky: true });
          leg.points.forEach((point) => bounds.extend(point));
          [[leg.points[0], leg.from], [leg.points[leg.points.length - 1], leg.to]].forEach(([point, name]) => {
            L.circleMarker(point, {
              radius: main ? 6 : 4,
              color: lineColour,
              weight: 3,
              fillColor: casing,
              fillOpacity: 1,
            })
              .bindTooltip(label(name))
              .addTo(layer);
          });
        });
      });
      if (bounds.isValid()) map.fitBounds(bounds, { padding: [24, 24], maxZoom: 14 });
      let text = data.kind === "observed" ? box.dataset.observed : data.kind === "straight" ? box.dataset.straight
        : p.mode === "changes" ? box.dataset.typical : box.dataset.direct;
      if (approx && data.kind !== "straight") text += " " + box.dataset.approx;
      note.textContent = text || "";
    }

    const update = debounce(async () => {
      const p = params();
      const key = JSON.stringify(p);
      if (key === lastKey) return;
      lastKey = key;
      if (controller) controller.abort();
      if (!p.origin || !p.dest || p.origin === p.dest) {
        box.hidden = true;
        return;
      }
      if (isSaved(p) && config.observed) {
        draw(config.observed, p).catch(() => (box.hidden = true));
        return;
      }
      controller = new AbortController();
      try {
        const query = new URLSearchParams(Object.entries(p).map(([k, v]) => [k, String(v)]));
        const response = await fetch("/api/route?" + query, {
          signal: controller.signal,
          headers: { Accept: "application/json" },
        });
        const data = response.ok ? await response.json() : { routes: [] };
        if (!data.routes || !data.routes.length) {
          box.hidden = true;
          return;
        }
        await draw(data, p);
      } catch (error) {
        if (error.name !== "AbortError") box.hidden = true;
        lastKey = "";
      }
    }, 250);

    form.addEventListener("change", update);
    update();
  }

  document.querySelectorAll("[data-route-map]").forEach(setupRouteMap);

  // Show the return window only when the return journey is enabled.
  document.querySelectorAll("[data-toggle]").forEach((checkbox) => {
    const target = document.getElementById(checkbox.dataset.toggle);
    if (!target) return;
    const update = () => {
      target.hidden = !checkbox.checked;
    };
    checkbox.addEventListener("change", update);
    update();
  });

  // Show only the fields of the selected delivery channel.
  const channelChoices = document.querySelectorAll("[data-channel-choice]");
  if (channelChoices.length) {
    const update = () => {
      const selected = document.querySelector("[data-channel-choice]:checked");
      document.querySelectorAll("[data-channel-fields]").forEach((box) => {
        box.hidden = !selected || box.dataset.channelFields !== selected.value;
      });
    };
    channelChoices.forEach((choice) => choice.addEventListener("change", update));
    update();
  }

  // "Own server" fields for Gotify and ntfy.
  [["[data-gotify-choice]", "[data-gotify-custom]"], ["[data-ntfy-choice]", "[data-ntfy-custom]"]].forEach(
    ([choiceSelector, customSelector]) => {
      const custom = document.querySelector(customSelector);
      const choices = document.querySelectorAll(choiceSelector);
      if (!custom || !choices.length) return;
      const update = () => {
        const selected = document.querySelector(choiceSelector + ":checked");
        custom.hidden = Boolean(selected && selected.value === "default");
      };
      choices.forEach((choice) => choice.addEventListener("change", update));
      update();
    }
  );

  // Random, hard-to-guess ntfy topic.
  document.querySelectorAll("[data-new-topic]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = button.closest(".field").querySelector("input");
      const bytes = new Uint8Array(6);
      crypto.getRandomValues(bytes);
      input.value = "rnv-" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    });
  });

  // Browser notifications (Web Push): the button subscribes this browser and submits the subscription.
  async function setupWebPush(form) {
    const button = form.querySelector("button");
    const note = form.querySelector("[data-webpush-note]");
    const say = (reason) => {
      note.textContent = form.dataset[reason];
      note.hidden = false;
    };
    if (!("serviceWorker" in navigator && "PushManager" in window && "Notification" in window)) {
      // iPads introduce themselves as Macs, but Macs have no touch screen.
      const ios = /iPhone|iPad/.test(navigator.userAgent) || (/Mac/.test(navigator.platform) && navigator.maxTouchPoints > 1);
      button.hidden = true;
      say(ios ? "ios" : "unsupported");
      return;
    }

    const decode = (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
    const key = decode(form.dataset.webpush);
    const usesOurKey = (subscription) => {
      const other = new Uint8Array(subscription.options.applicationServerKey || []);
      return other.length === key.length && other.every((byte, i) => byte === key[i]);
    };

    async function subscribe() {
      await navigator.serviceWorker.register("/sw.js");
      const registration = await navigator.serviceWorker.ready;
      const existing = await registration.pushManager.getSubscription();
      if (existing && usesOurKey(existing)) return existing;
      if (existing) await existing.unsubscribe(); // made for a key that this site no longer has
      return registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      button.disabled = true;
      try {
        // Asked first: Safari only allows the question directly after the click.
        if ((await Notification.requestPermission()) !== "granted") {
          say("blocked");
          return;
        }
        const { endpoint, keys } = (await subscribe()).toJSON();
        form.elements.endpoint.value = endpoint;
        form.elements.p256dh.value = keys.p256dh;
        form.elements.auth.value = keys.auth;
        form.submit(); // does not trigger this handler again
      } catch (error) {
        say("failed");
      } finally {
        button.disabled = false;
      }
    });

    // Point out this browser in the list of connected ones.
    const registration = await navigator.serviceWorker.getRegistration("/");
    const subscription = registration && (await registration.pushManager.getSubscription());
    if (!subscription || !usesOurKey(subscription)) return;
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(subscription.endpoint));
    const hash = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
    const item = document.querySelector(`[data-webpush-browser="${hash}"]`);
    if (!item) return;
    item.querySelector("[data-this-browser]").hidden = false;
    button.hidden = true;
  }

  document.querySelectorAll("[data-webpush]").forEach((form) => {
    setupWebPush(form).catch(() => {}); // the button still works when the list cannot be checked
  });

  // Copy buttons.
  document.querySelectorAll("[data-copy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const source = document.getElementById(button.dataset.copy);
      if (!source) return;
      try {
        await navigator.clipboard.writeText(source.textContent.trim());
        button.textContent = (button.dataset.copied || "Copied") + " ✓";
      } catch (error) {
        const range = document.createRange();
        range.selectNodeContents(source);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
    });
  });

  // Colour theme: switch to the opposite of what is shown now (which may come from the
  // system setting), without reloading the page. The icons follow via CSS.
  const toggle = document.querySelector("[data-theme-toggle]");
  if (toggle) {
    toggle.addEventListener("click", (event) => {
      event.preventDefault();
      const root = document.documentElement;
      const shown = root.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
      const next = shown === "dark" ? "light" : "dark";
      const secure = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = "rnv_theme=" + next + "; Path=/; Max-Age=31536000; SameSite=Lax" + secure;
      root.dataset.theme = next;
    });
  }
})();
