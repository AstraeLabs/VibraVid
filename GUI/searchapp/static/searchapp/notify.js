// Bell of the finished downloads (searchapp/_notify_bell.html): badge, list, and "seen" shared by every device through the server.
(function () {
    "use strict";
    const POLL_MS = 20000;
    const MINUTE = 60;
    const HOUR = 3600;
    const DAY = 86400;
    const MAX_BADGE = 9;
    const TITLE_COUNT = /^\(\d+\+?\) /;
    const MEDIA_EXT = /\.(mkv|mp4|m4v|m4a|avi|ts|m2ts|webm|mov|mp3|aac|flac|ogg|srt|vtt|ass)$/i;

    const root = document.getElementById("cn-bell");
    if (!root) return;
    const button = document.getElementById("cn-bell-btn");
    const badge = document.getElementById("cn-bell-badge");
    const panel = document.getElementById("cn-bell-panel");
    const list = document.getElementById("cn-bell-list");
    const empty = document.getElementById("cn-bell-empty");
    const clearBtn = document.getElementById("cn-bell-clear");
    const titleize = window.CN && window.CN.titleize ? window.CN.titleize : text => String(text || "");
    let items = [];
    let unseen = 0;
    let timer = null;
    let loading = null; // the poll on its way: opening the panel meanwhile waits for it

    function ago(endTime) {
        const seconds = Math.max(0, Date.now() / 1000 - endTime);
        if (seconds < MINUTE) return "just now";
        if (seconds < HOUR) return Math.floor(seconds / MINUTE) + " min ago";
        if (seconds < DAY) return Math.floor(seconds / HOUR) + " h ago";
        return Math.floor(seconds / DAY) + " d ago";
    }

    function name(item) {
        const base = titleize(String(item.title || "").replace(MEDIA_EXT, ""));
        const season = parseInt(item.season, 10);
        const episode = parseInt(item.episode, 10);
        if (season > 0 && episode > 0 && !/S\d+\s*E\d+/i.test(base)) return base + " S" + season + " E" + episode;
        if (season > 0 && !/S\d+/i.test(base)) return base + " S" + season;
        return base;
    }

    function span(className, text, ownContent) {
        const node = document.createElement("span");
        node.className = className;
        node.textContent = text;
        if (ownContent) node.setAttribute("data-no-tr", "");  // titles, sites and errors come from the services
        return node;
    }

    function row(item) {
        const ok = item.status === "completed";
        const skipped = item.status === "skipped";  // the file was already there: neither a success nor a failure
        const node = document.createElement("li");
        node.className = "cn-bell-item" + (ok ? " is-ok" : skipped ? " is-skip" : " is-fail") + (item.seen ? "" : " is-new");
        node.appendChild(span("cn-bell-mark", ok ? "✓" : skipped ? "–" : "✗", true)).setAttribute("aria-hidden", "true");

        const body = document.createElement("div");
        body.className = "cn-bell-body";
        body.appendChild(span("cn-bell-title", name(item), true));
        const meta = document.createElement("div");
        meta.className = "cn-bell-meta";
        const state = skipped ? "Not downloaded" : item.jellyfin ? (ok ? "Added to Jellyfin" : "Not added to Jellyfin") : (ok ? "Downloaded" : "Download failed");
        meta.appendChild(span("cn-bell-state", state, false));
        if (item.site) meta.appendChild(span("cn-bell-site", item.site, true));
        meta.appendChild(span("cn-bell-when", ago(item.end_time), false));
        body.appendChild(meta);
        if (!ok && item.error) body.appendChild(span("cn-bell-error", item.error, false));  // VibraVid's own reasons are in the catalog
        node.appendChild(body);
        return node;
    }

    function render() {
        const label = unseen > MAX_BADGE ? MAX_BADGE + "+" : String(unseen);
        badge.hidden = unseen === 0;
        badge.textContent = unseen ? label : "";
        button.classList.toggle("has-new", unseen > 0);
        const plain = document.title.replace(TITLE_COUNT, "");
        document.title = unseen ? "(" + label + ") " + plain : plain;

        list.replaceChildren(...items.map(row));
        empty.hidden = items.length > 0;
        if (clearBtn) clearBtn.hidden = items.length === 0;
    }

    function load() {
        if (loading) return loading;
        loading = fetch(root.dataset.listUrl, { headers: { "X-Requested-With": "XMLHttpRequest" }, credentials: "same-origin" })
            .then(response => (response.ok ? response.json() : null))
            .then(data => {
                if (!data) return;
                items = Array.isArray(data.items) ? data.items : [];
                unseen = Number(data.unseen) || 0;
                render();
            })
            .catch(() => { /* GUI restarting or offline: the next poll tries again */ })
            .finally(() => { loading = null; });
        return loading;
    }

    function markSeen() {
        if (!unseen || !items.length) return;
        const until = items[0].end_time;
        fetch(root.dataset.seenUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-CSRFToken": root.dataset.csrf, "X-Requested-With": "XMLHttpRequest" },
            body: JSON.stringify({ until: until }),
        })
            .then(response => (response.ok ? response.json() : null))
            .then(data => {
                if (!data) return;
                unseen = Number(data.unseen) || 0;
                render();
            })
            .catch(() => {});
    }

    function clearAll() {
        if (!clearBtn || !root.dataset.clearUrl) return;
        clearBtn.disabled = true;
        fetch(root.dataset.clearUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-CSRFToken": root.dataset.csrf, "X-Requested-With": "XMLHttpRequest" },
            body: "{}",
        })
            .then(response => (response.ok ? response.json() : null))
            .then(data => {
                if (!data) return;
                items = Array.isArray(data.items) ? data.items : [];
                unseen = Number(data.unseen) || 0;
                render();
            })
            .catch(() => {})
            .finally(() => { clearBtn.disabled = false; });
    }

    function setOpen(open) {
        panel.hidden = !open;
        button.setAttribute("aria-expanded", String(open));
        // The new rows stay highlighted while the panel is open; closing it asks again, and the server says they were seen.
        if (open) load().then(markSeen);
        else load();
    }

    function schedule() {
        clearInterval(timer);
        timer = document.hidden ? null : setInterval(load, POLL_MS);
    }

    button.addEventListener("click", event => {
        event.stopPropagation();
        setOpen(panel.hidden);
    });
    if (clearBtn) {
        clearBtn.addEventListener("click", event => {
            event.stopPropagation();
            clearAll();
        });
    }
    document.addEventListener("click", event => {
        if (!panel.hidden && !root.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || panel.hidden) return;
        const hadFocus = root.contains(document.activeElement);
        setOpen(false);
        if (hadFocus) button.focus();
    });
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) load();
        schedule();
    });

    load();
    schedule();
})();
