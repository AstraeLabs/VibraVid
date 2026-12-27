(function () {
    "use strict";
    const config = document.currentScript.dataset;
    // [DOWNLOAD] max_quality and the standard steps up to it, from the server (one list for every picker)
    const maxQuality = parseInt(config.maxQuality, 10) || 1080;
    const targets = (config.qualityTargets || "1080p,720p,480p").split(",").filter(Boolean);
    const qualityUrl = config.qualityUrl || "";
    const audioNode = document.getElementById("cn-audio-config");
    const audioConfig = audioNode ? JSON.parse(audioNode.textContent || "{}") : {};
    const configuredLanguages = audioConfig.languages || [];
    const confirmed = new WeakSet();
    let active = false;
    function tr(text) {
        return typeof window.t === "function" ? window.t(text) : text;
    }
    function setField(form, name, value) {
        let input = form.elements.namedItem(name);
        if (!input) {
            input = document.createElement("input");
            input.type = "hidden";
            input.name = name;
            form.appendChild(input);
        }
        input.value = value;
    }
    function matchesLang(available, wanted) {
        return available === wanted || (!wanted.includes("-") && available.split("-")[0] === wanted);
    }
    function availableForChoice(available, choice) {
        if (choice === "auto") return true;
        const wanted = choice === "all" ? configuredLanguages.map(l => l.code.toLowerCase()) : [choice.toLowerCase()];
        return (available || []).some(lang => !wanted.length || wanted.some(code => matchesLang(lang.code.toLowerCase(), code)));
    }
    document.addEventListener("submit", async event => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || event.defaultPrevented ||
            new URL(form.action, location.href).pathname !== config.watchlistUrl) return;
        if (confirmed.has(form)) { confirmed.delete(form); return; }
        const data = new FormData(form);
        let item;
        try { item = JSON.parse(data.get("item_payload")); } catch (_) { return; }
        const rawType = (item.type || "").toLowerCase();
        if (["song", "track", "music", "podcast_episode"].includes(rawType)) return;
        const isMovie = ["film", "movie", "ova"].includes(rawType);
        event.preventDefault();
        if (active) return;
        active = true;
        const allLabel = configuredLanguages.length === 2
            ? configuredLanguages.map(l => tr(l.name)).join(" + ")
            : tr(audioConfig.allLabel || "All configured languages");

        function el(tag, className, text) {
            const node = document.createElement(tag);
            if (className) node.className = className;
            if (text != null) node.textContent = text;
            if (tag === "button") node.type = "button";
            return node;
        }

        const dialog = el("dialog", "cn-audio-dialog");
        dialog.setAttribute("aria-labelledby", "cn-watch-picker-title");

        const heading = el("h2", "", tr("Add to watchlist"));
        heading.id = "cn-watch-picker-title";
        dialog.appendChild(heading);

        const titleEl = el("p", "cn-cap watch-title", item.name);
        dialog.appendChild(titleEl);

        let select = null;
        if (!isMovie) {
            const seasonLabel = el("label", "cn-dialog-field");
            seasonLabel.style.marginTop = "16px";
            seasonLabel.appendChild(el("span", "", tr("What would you like to monitor?")));
            select = el("select", "cn-audio-select watch-season");
            select.setAttribute("aria-label", "Seasons to add");
            select.add(new Option(tr("Entire series, including new seasons"), "all"));
            seasonLabel.appendChild(select);
            dialog.appendChild(seasonLabel);
        }

        const qRow = el("div", "cn-dialog-quality-row");
        qRow.style.marginTop = "16px";
        const qLabel = el("label", "cn-dialog-field");
        qLabel.appendChild(el("span", "", tr("Quality")));
        const quality = el("select", "cn-audio-select watch-quality");
        quality.setAttribute("aria-label", "Desired video quality");
        qLabel.appendChild(quality);
        const checkBtn = el("button", "cn-opt watch-check-q", tr("Check qualities"));
        qRow.append(qLabel, checkBtn);
        dialog.appendChild(qRow);

        const qStatus = el("p", "cn-seek-hint watch-q-status", "");
        qStatus.setAttribute("role", "status");
        dialog.appendChild(qStatus);

        const audioWrap = el("div");
        audioWrap.style.marginTop = "14px";
        const audioHeading = el("span", "cn-dialog-section-label", tr("Audio"));
        audioHeading.style.display = "block";
        audioHeading.style.marginBottom = "8px";
        const audioPills = el("div", "cn-audio-pills watch-audio-pills");
        audioPills.setAttribute("role", "group");
        audioPills.setAttribute("aria-label", "Audio languages to download");
        [
            ["all", allLabel],
            ...configuredLanguages.map(l => [l.code, tr(l.name)]),
            ["auto", tr("Original source")],
        ].forEach(([val, label]) => {
            const btn = el("button", "cn-opt", label);
            btn.dataset.watchAudio = val;
            btn.setAttribute("aria-pressed", String(val === "auto"));
            audioPills.appendChild(btn);
        });
        const audioStatus = el("p", "cn-seek-hint watch-audio-status", "");
        audioStatus.setAttribute("role", "status");
        audioStatus.style.marginTop = "8px";
        audioWrap.append(audioHeading, audioPills, audioStatus);
        dialog.appendChild(audioWrap);

        const autoNote = el("p", "cn-seek-hint", tr("Watchlist runs automatically in the background using the selected quality and audio."));
        autoNote.style.marginTop = "8px";
        autoNote.style.opacity = ".8";
        dialog.appendChild(autoNote);

        let status = null;
        if (!isMovie) {
            status = el("p", "cn-seek-hint watch-status", tr("Loading available seasons..."));
            status.setAttribute("role", "status");
            dialog.appendChild(status);
        }

        const actions = el("div", "cn-audio-dialog-actions");
        const cancelBtn = el("button", "cn-mini watch-cancel", tr("Cancel"));
        const add = el("button", "cn-mini is-mark watch-add", tr("Add"));
        if (!isMovie) add.disabled = true;
        actions.append(cancelBtn, add);
        dialog.appendChild(actions);

        const selectedQuality = data.get("quality") || "";
        let selectedAudio = data.get("audio_language") || audioConfig.selection || "auto";

        function syncAudioPills(available, audioSupported) {
            const availLangs = (available || []).filter(lang => !configuredLanguages.length ||
                configuredLanguages.some(cfg => matchesLang(lang.code.toLowerCase(), cfg.code.toLowerCase())));
            const enabledSingles = configuredLanguages.filter(cfg =>
                availLangs.some(lang => matchesLang(lang.code.toLowerCase(), cfg.code.toLowerCase()))
            );
            if (audioSupported) {
                if (enabledSingles.length === 1 && (selectedAudio === "auto" || selectedAudio === "all")) {
                    selectedAudio = enabledSingles[0].code;
                } else if (enabledSingles.length >= 2 && selectedAudio === "auto") {
                    selectedAudio = "all";
                }
            }
            const showAll = !audioSupported || enabledSingles.length >= 2;
            const hideAuto = audioSupported && enabledSingles.length >= 1;
            audioPills.querySelectorAll("[data-watch-audio]").forEach(btn => {
                const val = btn.dataset.watchAudio;
                if (val === "auto") btn.hidden = !!hideAuto;
                if (val === "all") btn.hidden = !showAll;
                btn.dataset.label ||= btn.textContent;
                const ok = !audioSupported || availableForChoice(availLangs, val);
                btn.disabled = !ok;
                btn.textContent = btn.dataset.label + (!ok ? " (" + tr("not available") + ")" : "");
                btn.setAttribute("aria-pressed", String(selectedAudio === val));
            });
            if (audioSupported) {
                const label = tr(availLangs.some(l => l.source === "catalog") ? "Source audio:" : "Verified audio:");
                audioStatus.textContent = availLangs.length
                    ? label + " " + availLangs.map(l => tr(l.name)).join(", ")
                    : tr("No labelled audio tracks found. Use Automatic or choose tracks manually.");
            }
        }
        syncAudioPills(null, false);
        audioPills.addEventListener("click", e => {
            const btn = e.target.closest("[data-watch-audio]");
            if (!btn || btn.disabled) return;
            selectedAudio = btn.dataset.watchAudio;
            audioPills.querySelectorAll("[data-watch-audio]").forEach(b => {
                b.setAttribute("aria-pressed", String(b.dataset.watchAudio === selectedAudio));
            });
        });

        function populateQualities(available) {
            const current = quality.value || selectedQuality;
            quality.replaceChildren(new Option(tr("Use config"), ""));
            const list = [...new Set([...targets, current, ...(available || [])])]
                .filter(value => /^\d+p$/.test(value) && parseInt(value, 10) <= maxQuality && value !== "360p")
                .sort((a, b) => parseInt(b, 10) - parseInt(a, 10));
            list.forEach(value => {
                const suffix = available === null ? ""
                    : available.includes(value) ? " (" + tr("available") + ")"
                    : " (" + tr("Waiting") + ")";
                quality.add(new Option(value + suffix, value));
            });
            quality.value = list.includes(current) ? current : "";
        }
        populateQualities(null);

        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 30000);

        async function checkQualities() {
            if (!qualityUrl) return;
            checkBtn.disabled = true;
            qStatus.textContent = tr("Checking the provider...");
            try {
                const resp = await fetch(qualityUrl, {
                    method: "POST",
                    signal: controller.signal,
                    headers: {"Content-Type": "application/json", "X-CSRFToken": data.get("csrfmiddlewaretoken")},
                    body: JSON.stringify({
                        source_alias: data.get("source_alias"),
                        item_payload: data.get("item_payload"),
                        season: select && select.value !== "all" ? select.value : undefined,
                        audio_language: selectedAudio,
                    }),
                });
                const result = await resp.json();
                if (!dialog.open) return;
                if (!resp.ok) throw new Error(result.message || tr("Unable to check provider qualities."));
                const avail = Array.isArray(result.qualities) ? result.qualities : [];
                populateQualities(result.supported === false ? null : avail);
                qStatus.textContent = avail.length
                    ? tr("Available:") + " " + avail.join(", ")
                    : tr(result.message || "No qualities reported.");
                syncAudioPills(result.audio_languages || [], !!result.audio_supported);
            } catch (err) {
                if (dialog.open && err.name !== "AbortError") qStatus.textContent = err.message;
            } finally {
                if (dialog.open) checkBtn.disabled = false;
            }
        }

        dialog.addEventListener("close", () => {
            clearTimeout(timeout);
            controller.abort();
            dialog.remove();
            active = false;
            event.submitter?.focus();
        });
        dialog.addEventListener("click", e => { if (e.target === dialog) dialog.close(); });
        dialog.querySelector(".watch-cancel").onclick = () => dialog.close();
        checkBtn.onclick = () => checkQualities();
        if (select) select.addEventListener("change", () => checkQualities());
        add.onclick = () => {
            if (select) setField(form, "auto_season", select.value);
            setField(form, "quality", quality.value);
            setField(form, "audio_language", selectedAudio);
            setField(form, "auto_enabled", "on");
            const pagePicker = document.querySelector("#cn-series-quality .cn-quality-picker select");
            if (pagePicker) {
                if (![...pagePicker.options].some(option => option.value === quality.value)) {
                    pagePicker.add(new Option(quality.value, quality.value));
                }
                pagePicker.value = quality.value;
            }
            confirmed.add(form);
            dialog.close();
            form.requestSubmit();
        };
        document.body.appendChild(dialog);
        dialog.showModal();
        checkQualities();
        if (isMovie) return;
        try {
            let numbers = [...document.querySelectorAll(".cn-stab[data-season]")].map(tab => tab.dataset.season);
            if (!numbers.length) {
                const response = await fetch(config.metadataUrl, {
                    method: "POST", body: data, signal: controller.signal
                });
                if (!response.ok) throw new Error(tr("Unable to load seasons. Close and retry."));
                const metadata = await response.json();
                numbers = Object.keys(metadata.episodesPerSeason || {});
            }
            if (!dialog.open) return;
            [...new Set(numbers)].sort((a, b) => Number(a) - Number(b)).forEach(number => {
                select.add(new Option(tr("Season") + " " + number, number));
            });
            status.textContent = numbers.length
                ? tr("Downloads start when the selected quality is available.")
                : tr("No seasons reported yet. You can monitor the entire series.");
            add.disabled = false;
        } catch (error) {
            if (dialog.open) status.textContent = error.name === "AbortError" ? tr("Loading timed out. Close and retry.") : error.message;
        } finally { clearTimeout(timeout); }
    });
})();
