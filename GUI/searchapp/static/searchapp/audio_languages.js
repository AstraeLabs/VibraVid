(function () {
    "use strict";
    const scriptConfig = document.currentScript?.dataset || {};
    const qualityScriptConfig = document.querySelector("script[data-max-quality]")?.dataset || {};
    const qualityUrl = scriptConfig.qualityUrl || qualityScriptConfig.qualityUrl || "";
    const maxQuality = parseInt(qualityScriptConfig.maxQuality, 10) || 1080;
    const qualityTargets = (qualityScriptConfig.qualityTargets || "1080p,720p,480p").split(",").filter(Boolean);

    const node = document.getElementById("cn-audio-config");
    if (!node) return;
    const config = JSON.parse(node.textContent || "{}");
    const languages = config.languages || [];
    const allowed = new Set(["auto", "all", ...languages.map(language => language.code)]);
    const dialog = document.getElementById("cn-movie-audio-dialog");
    const confirmed = new WeakSet();
    let movieForm = null;
    let movieSubmitter = null;
    let currentTracks = [];
    let currentTracksSupported = false;
    let dialogGeneration = 0;
    let selected = config.selection || "auto";
    if (!allowed.has(selected)) selected = "auto";

    function tr(text) {
        return typeof window.t === "function" ? window.t(text) : text;
    }
    function codes(value) {
        return String(value || "").toLowerCase().split(/[,|\s/]+/).filter(Boolean);
    }
    function langSelect(picker) {
        return picker?.querySelector(".cn-audio-lang-select") || picker?.querySelector("select");
    }
    function qualitySelect(picker) {
        return picker?.querySelector(".cn-dialog-quality-select");
    }
    function readableLanguage(value) {
        const raw = String(value || "").trim();
        if (!raw || raw.toLowerCase() === "und") return tr("Unknown");
        const iso = raw.toLowerCase().split(/[-_]/)[0];
        const names = {
            it: "Italian", ita: "Italian", en: "English", eng: "English",
            fr: "French", fra: "French", fre: "French", de: "German", deu: "German",
            ger: "German", es: "Spanish", spa: "Spanish", pt: "Portuguese",
            por: "Portuguese", ja: "Japanese", jpn: "Japanese",
        };
        return tr(names[iso] || raw);
    }
    function readableCodec(value) {
        const raw = String(value || "").trim();
        if (!raw) return "";
        const low = raw.toLowerCase();
        if (low.startsWith("avc1") || low.startsWith("avc3") || low === "h264" || low === "h.264") return "H.264";
        if (low.startsWith("hev1") || low.startsWith("hvc1") || low === "hevc" || low === "h265" || low === "h.265") return "H.265 (HEVC)";
        if (low.startsWith("dvh1") || low.startsWith("dvhe")) return "Dolby Vision";
        if (low.startsWith("av01") || low === "av1") return "AV1";
        if (low.startsWith("vp09") || low === "vp9") return "VP9";
        if (low.startsWith("vp08") || low === "vp8") return "VP8";
        if (low === "mp4a.40.34" || low === "mp3") return "MP3";
        if (low.startsWith("mp4a") || low === "aac") return "AAC";
        if (low.startsWith("ec+3") || low.includes("joc")) return "Dolby Atmos";
        if (low === "ec-3" || low === "eac3" || low === "ec3") return "Dolby Digital Plus";
        if (low === "ac-3" || low === "ac3") return "Dolby Digital";
        if (low === "ac-4" || low === "ac4") return "Dolby AC-4";
        if (low === "opus") return "Opus";
        if (low === "flac") return "FLAC";
        if (low === "vorbis") return "Vorbis";
        if (low.startsWith("dts")) return "DTS";
        if (low === "wvtt" || low === "vtt" || low === "webvtt") return "WebVTT";
        if (low.startsWith("stpp") || low === "ttml") return "TTML";
        if (low === "tx3g") return "MP4 Text";
        if (low === "srt" || low === "subrip") return "SRT";
        if (low === "ass" || low === "ssa") return "ASS";
        return raw;
    }
    function readableChannels(value) {
        const n = Number(value);
        if (!n) return value ? String(value) + "ch" : "";
        if (n === 1) return "Mono";
        if (n === 2) return "Stereo (2.0)";
        if (n === 6) return "5.1";
        if (n === 8) return "7.1";
        return n + "ch";
    }
    function populateDialogQualities(picker, available) {
        const qSel = qualitySelect(picker);
        if (!qSel) return;
        const prev = qSel.value;
        qSel.replaceChildren(new Option(tr("Use config"), ""));
        const list = [...new Set([...qualityTargets, prev, ...(available || [])])]
            .filter(q => /^\d+p$/.test(q) && parseInt(q, 10) <= maxQuality && q !== "360p")
            .sort((a, b) => parseInt(b, 10) - parseInt(a, 10));
        list.forEach(q => {
            const isAvail = available === null ? true : available.includes(q);
            const suffix = available === null ? "" : isAvail ? " (" + tr("available") + ")" : " (" + tr("not available") + ")";
            const opt = new Option(q + suffix, q);
            if (available !== null && !isAvail) opt.disabled = true;
            qSel.add(opt);
        });
        qSel.value = [...qSel.options].some(o => o.value === prev && !o.disabled) ? prev : "";
    }
    function describeAudio(select) {
        const description = select.closest(".cn-audio-picker")?.querySelector(".cn-audio-description");
        if (!description) return;
        description.textContent = select.value === "auto"
            ? tr("Uses your config preferences (or the movie's default audio).")
            : select.value === "all"
                ? tr(languages.length
                    ? "Downloads all available tracks from your configured languages."
                    : "Downloads all available audio tracks.")
                : tr("Downloads only the selected language (stops if missing).");
    }
    function syncPills(picker) {
        if (!picker) return;
        const select = langSelect(picker);
        const pillsBox = picker.querySelector(".cn-audio-pills");
        if (!pillsBox) return;
        const availCount = Number(picker.dataset.availableLangCount || 0);
        const allOpt = [...select.options].find(o => o.value === "all");
        const hasVerifiedAudio = !select.disabled && picker.dataset.audioSupported === "1";
        const showAll = !hasVerifiedAudio || availCount >= 2;
        const hideAuto = hasVerifiedAudio && availCount >= 1;
        pillsBox.querySelectorAll("[data-dialog-audio]").forEach(btn => {
            const opt = [...select.options].find(o => o.value === btn.dataset.dialogAudio);
            if (btn.dataset.dialogAudio === "auto") btn.hidden = !!hideAuto;
            if (btn.dataset.dialogAudio === "all") btn.hidden = !showAll;
            btn.disabled = select.disabled || !opt || opt.disabled;
            btn.setAttribute("aria-pressed", String(select.value === btn.dataset.dialogAudio));
            if (opt) {
                if (btn.dataset.dialogAudio === "all" && !opt.disabled && languages.length === 2) {
                    btn.textContent = languages.map(l => tr(l.name)).join(" + ");
                } else {
                    btn.textContent = opt.textContent;
                }
            }
        });
    }
    function syncSelectionState(picker) {
        if (!picker || !dialog) return;
        const select = langSelect(picker);
        const qSel = qualitySelect(picker);
        const status = picker.querySelector(".cn-audio-result");
        const manualOn = !!picker.querySelector(".cn-dialog-manual-toggle")?.checked;
        if (qSel) qSel.disabled = manualOn || select.disabled;
        const unavailable = !manualOn && !!select.selectedOptions[0]?.disabled;
        dialog.querySelector("[data-audio-download]").disabled = unavailable;
        syncPills(picker);
        if (unavailable) {
            status.classList.add("is-error");
            status.textContent = tr("Selected language is not available for this movie. Choose an available language or Automatic.");
        } else if (picker.dataset.audioSummary) {
            status.classList.remove("is-error");
            status.textContent = picker.dataset.audioSummary;
        }
    }
    function renderDialogTracks(picker) {
        const box = picker.querySelector(".cn-dialog-tracks-box");
        const toggle = picker.querySelector(".cn-dialog-manual-toggle");
        if (!box || !toggle) return;
        box.hidden = !toggle.checked;
        if (!toggle.checked) return;
        box.replaceChildren();
        if (!currentTracksSupported || !currentTracks.length) {
            const p = document.createElement("p");
            p.className = "cn-manual-track-note";
            p.textContent = tr("This provider loads tracks when the download starts; you will choose them on the Download page.");
            box.appendChild(p);
            return;
        }
        const buckets = { video: [], audio: [], subtitle: [], other: [] };
        currentTracks.forEach(track => {
            const kind = String(track.type || "").toLowerCase();
            if (Object.prototype.hasOwnProperty.call(buckets, kind)) buckets[kind].push(track);
            else buckets.other.push(track);
        });
        const anyPreselected = currentTracks.some(t => t.selected);
        const groupsWrap = document.createElement("div");
        groupsWrap.className = "cn-manual-groups";
        [["video", "Video"], ["audio", "Audio"], ["subtitle", "Subtitles"], ["other", "Other"]].forEach(([kind, titleText]) => {
            const items = buckets[kind];
            if (!items.length) return;
            const group = document.createElement("div");
            group.className = "cn-manual-group";
            const title = document.createElement("h3");
            title.className = "cn-manual-group-title";
            title.textContent = tr(titleText);
            group.appendChild(title);
            const list = document.createElement("div");
            list.className = "cn-manual-tracks-list";
            let videoChecked = false;
            items.forEach((track, idx) => {
                const row = document.createElement("label");
                row.className = "cn-manual-track-row";
                const cb = document.createElement("input");
                if (kind === "video") {
                    cb.type = "radio";
                    cb.name = "cn-dialog-video";
                    const shouldCheck = anyPreselected ? (!!track.selected && !videoChecked) : idx === 0;
                    cb.checked = shouldCheck;
                    if (shouldCheck) videoChecked = true;
                } else {
                    cb.type = "checkbox";
                    cb.checked = anyPreselected ? !!track.selected : (kind === "audio");
                }
                cb.value = String(track.index);
                const resolution = track.height ? track.height + "p" : track.resolution;
                const bitrate = track.bitrate ? (track.bitrate / 1000000).toFixed(2) + " Mbps" : "";
                const codec = readableCodec(track.codecs);
                const flags = [
                    track.forced ? tr("Forced") : "",
                    track.cc ? "CC" : "",
                    track.sdh ? "SDH" : "",
                    track.hi ? "HI" : "",
                    track.ad ? tr("Audio description") : "",
                ].filter(Boolean);
                let parts;
                if (kind === "video") parts = [resolution || tr("Video"), codec, track.video_range, bitrate];
                else if (kind === "audio") parts = [readableLanguage(track.language), codec, readableChannels(track.channels), bitrate, ...flags];
                else if (kind === "subtitle") parts = [readableLanguage(track.language), ...flags, codec];
                else parts = [String(track.type || "").toUpperCase(), resolution, readableLanguage(track.language), codec, bitrate, ...flags];
                const caption = document.createElement("span");
                caption.textContent = parts.filter(Boolean).join(" · ") || tr("Track") + " " + (track.index + 1);
                row.append(cb, caption);
                list.appendChild(row);
            });
            group.appendChild(list);
            groupsWrap.appendChild(group);
        });
        box.appendChild(groupsWrap);
    }
    function matches(available, wanted) {
        return available === wanted || (!wanted.includes("-") && available.split("-")[0] === wanted);
    }
    function availableForSelection(available, choice) {
        if (choice === "auto") return true;
        const wanted = choice === "all" ? languages.map(language => language.code.toLowerCase()) : [choice.toLowerCase()];
        return (available || []).some(language => !wanted.length || wanted.some(code => matches(language.code.toLowerCase(), code)));
    }
    function eligible(element) {
        if (selected === "auto") return true;
        const available = codes(element.dataset.verifiedLanguages || element.dataset.languages);
        if (!available.length) return true;
        const wanted = selected === "all" ? languages.map(language => language.code.toLowerCase()) : [selected.toLowerCase()];
        return !wanted.length || wanted.some(language => available.some(code => matches(code, language)));
    }
    function pickerFor(qualityPicker) {
        return dialog?.open && movieForm?.closest(".cn-tile") === qualityPicker.closest(".cn-tile")
            ? dialog.querySelector(".cn-audio-picker") : null;
    }
    function selectionFor(form) {
        if (!form?.elements.namedItem("item_payload")) return null;
        const tile = form.closest(".cn-tile");
        if (tile ? !["movie", "series", "anime"].includes(tile.dataset.mediaKind)
                 : !document.getElementById("cn-series-quality")) return null;
        return form.hasAttribute("data-audio-prompt") ? form.elements.namedItem("audio_language")?.value || selected : selected;
    }
    function field(form, name, value) {
        let input = form.elements.namedItem(name);
        if (!input) {
            input = document.createElement("input"); input.type = "hidden"; input.name = name; form.appendChild(input);
        }
        input.value = value;
    }
    function prepareForm(form) {
        if (!(form instanceof HTMLFormElement)) return;
        const choice = selectionFor(form);
        if (!choice) return;
        field(form, "audio_language", choice);
        const input = form.elements.namedItem("item_payload");
        if (input) {
            try {
                const payload = JSON.parse(input.value);
                payload._audio_language = choice;
                input.value = JSON.stringify(payload);
            } catch (_) {}
        }
    }
    function applyFilter() {
        document.querySelectorAll("[data-audio-language]").forEach(button => {
            button.setAttribute("aria-pressed", String(button.dataset.audioLanguage === selected));
        });
        document.querySelectorAll('form input[name="audio_language"]').forEach(input => {
            if (!input.form.elements.namedItem("item_payload")) input.value = selected;
        });
        let shown = 0;
        const kind = document.querySelector('#cn-kinds [aria-pressed="true"]')?.dataset.kind;
        document.querySelectorAll("#cn-results .cn-tile").forEach(tile => {
            tile.hidden = !!((kind && tile.dataset.kind !== kind) || !eligible(tile));
            if (!tile.hidden) shown++;
        });
        const count = document.getElementById("cn-count");
        if (count) count.textContent = shown;
        const empty = document.getElementById("cn-nokind");
        if (empty) empty.hidden = shown > 0;

        let episodeCount = 0;
        document.querySelectorAll(".cn-spanel").forEach(panel => {
            let count = 0;
            panel.querySelectorAll(".cn-ep").forEach(episode => {
                const show = eligible(episode);
                episode.hidden = !show;
                const checkbox = episode.querySelector(".cn-ep-pick");
                if (checkbox) { checkbox.disabled = !show; if (!show) checkbox.checked = false; }
                if (show) count++;
            });
            episodeCount += count;
            const number = panel.dataset.season;
            document.querySelectorAll("[data-language-count]").forEach(label => {
                if (label.dataset.languageCount === number) label.textContent = count;
            });
            const tab = [...document.querySelectorAll(".cn-stab")].find(tab => tab.dataset.season === number);
            if (tab) {
                tab.hidden = count === 0;
                const checkbox = tab.querySelector(".cn-season-pick");
                if (checkbox) { checkbox.disabled = !count; if (!count) checkbox.checked = false; }
            }
            panel.querySelectorAll('button[type="submit"]').forEach(button => { button.disabled = !count; });
        });
        const noEpisodes = document.querySelector(".cn-language-empty");
        if (noEpisodes) noEpisodes.hidden = episodeCount > 0;
        const all = document.getElementById("cn-all");
        if (all) all.disabled = !episodeCount;
        document.dispatchEvent(new CustomEvent("cn:audio-filter"));
    }
    function setFilter(value) {
        if (!allowed.has(value)) return;
        selected = value;
        document.querySelectorAll('[data-audio-prompt] input[name="audio_language"]').forEach(input => { input.value = value; });
        document.querySelectorAll(".cn-quality-picker").forEach(picker => {
            picker.dispatchEvent(new CustomEvent("cn:audio-change", {bubbles: true}));
        });
        applyFilter();
    }
    function applyInspectionResult(picker, tile, result) {
        const status = picker.querySelector(".cn-audio-result");
        const qStatus = picker.querySelector(".cn-dialog-quality-result");
        const select = langSelect(picker);
        const pillsBox = picker.querySelector(".cn-audio-pills");
        select.disabled = false;
        dialog.querySelector("[data-audio-download]").disabled = false;
        status.classList.remove("is-error");

        const qualities = Array.isArray(result.qualities) ? result.qualities : [];
        populateDialogQualities(picker, result.supported === false ? null : qualities);
        if (qStatus) {
            qStatus.textContent = qualities.length
                ? tr("Available:") + " " + qualities.join(", ")
                : tr(result.message || "No qualities reported.");
        }

        currentTracks = Array.isArray(result.tracks) ? result.tracks : [];
        currentTracksSupported = !!result.tracks_supported && currentTracks.length > 0;
        picker.dataset.audioSupported = result.audio_supported ? "1" : "0";
        if (!result.audio_supported) {
            picker.dataset.audioSummary = tr("This provider does not list audio tracks in advance. Automatic is recommended.");
            status.textContent = picker.dataset.audioSummary;
            syncSelectionState(picker);
            renderDialogTracks(picker);
            return;
        }
        const available = (result.audio_languages || []).filter(language => !languages.length ||
            languages.some(configured => matches(language.code.toLowerCase(), configured.code.toLowerCase())));
        if (!languages.length) {
            available.forEach(language => {
                if (![...select.options].some(option => option.value === language.code)) {
                    const label = tr(language.name);
                    const option = new Option(label, language.code);
                    option.dataset.dynamic = "1";
                    option.dataset.label = label;
                    select.add(option);
                    if (pillsBox) {
                        const btn = document.createElement("button");
                        btn.type = "button";
                        btn.className = "cn-opt";
                        btn.dataset.dialogAudio = language.code;
                        btn.dataset.dynamic = "1";
                        btn.setAttribute("aria-pressed", "false");
                        btn.textContent = label;
                        pillsBox.insertBefore(btn, pillsBox.querySelector('[data-dialog-audio="auto"]'));
                    }
                }
            });
        }
        const unavailableSuffix = " (" + tr("not available") + ")";
        [...select.options].forEach(option => {
            option.disabled = !availableForSelection(available, option.value);
            option.dataset.label ||= option.textContent;
            option.textContent = option.dataset.label + (option.disabled ? unavailableSuffix : "");
        });
        const availableLangOptions = [...select.options].filter(
            o => o.value !== "auto" && o.value !== "all" && !o.disabled
        );
        picker.dataset.availableLangCount = String(availableLangOptions.length);
        const allOpt = [...select.options].find(o => o.value === "all");
        if (availableLangOptions.length === 1 && (select.value === "auto" || select.value === "all")) {
            select.value = availableLangOptions[0].value;
            describeAudio(select);
        } else if (availableLangOptions.length >= 2 && select.value === "auto" && allOpt && !allOpt.disabled) {
            select.value = "all";
            describeAudio(select);
        }
        const label = tr(available.some(language => language.source === "catalog") ? "Source audio:" : "Verified audio:");
        picker.dataset.audioSummary = available.length
            ? label + " " + available.map(language => tr(language.name)).join(", ")
            : tr("No labelled audio tracks found. Use Automatic or choose tracks manually.");
        syncSelectionState(picker);
        renderDialogTracks(picker);
        if (tile && available.length) tile.dataset.verifiedLanguages = available.map(language => language.code).join(",");
        applyFilter();
    }
    function applyAvailable(qualityPicker, result) {
        const picker = pickerFor(qualityPicker);
        if (!picker) return;
        applyInspectionResult(picker, qualityPicker.closest(".cn-tile"), result);
    }
    async function inspectMovieInDialog(picker, form) {
        if (!qualityUrl || !form) return;
        const gen = ++dialogGeneration;
        const checkBtn = picker.querySelector(".cn-dialog-quality-check");
        const qStatus = picker.querySelector(".cn-dialog-quality-result");
        const status = picker.querySelector(".cn-audio-result");
        if (checkBtn) checkBtn.disabled = true;
        if (qStatus) qStatus.textContent = tr("Checking the provider...");
        try {
            prepareForm(form);
            const data = new FormData(form);
            const resp = await fetch(qualityUrl, {
                signal: AbortSignal.timeout(30000),
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRFToken": data.get("csrfmiddlewaretoken")},
                body: JSON.stringify({
                    source_alias: data.get("source_alias"),
                    item_payload: data.get("item_payload"),
                    audio_language: data.get("audio_language"),
                }),
            });
            const result = await resp.json();
            if (gen !== dialogGeneration || !dialog.open) return;
            if (!resp.ok) throw new Error(result.message || tr("Unable to check provider qualities."));
            applyInspectionResult(picker, form.closest(".cn-tile"), result);
        } catch (err) {
            if (gen !== dialogGeneration || !dialog.open) return;
            langSelect(picker).disabled = false;
            dialog.querySelector("[data-audio-download]").disabled = false;
            syncPills(picker);
            if (qStatus) qStatus.textContent = "";
            status.classList.add("is-error");
            status.textContent = err.name === "TimeoutError"
                ? tr("Provider check timed out. Retry, use config, or add to Watchlist.")
                : err.message;
        } finally {
            if (gen === dialogGeneration && checkBtn) checkBtn.disabled = false;
        }
    }
    window.CinemaAudio = {selectionFor, prepareForm, pickerFor, applyAvailable, availableForSelection};
    document.addEventListener("submit", event => {
        const form = event.target;
        prepareForm(form);
        if (!dialog || event.defaultPrevented || !form.matches("[data-audio-prompt]")) return;
        if (confirmed.delete(form)) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (dialog.open) return;
        movieForm = form;
        movieSubmitter = event.submitter;
        currentTracks = [];
        currentTracksSupported = false;
        const picker = dialog.querySelector(".cn-audio-picker");
        const select = langSelect(picker);
        const pillsBox = picker.querySelector(".cn-audio-pills");
        const manualToggle = picker.querySelector(".cn-dialog-manual-toggle");
        delete picker.dataset.audioSummary;
        delete picker.dataset.audioSupported;
        delete picker.dataset.availableLangCount;
        select.querySelectorAll('option[data-dynamic="1"]').forEach(option => option.remove());
        pillsBox?.querySelectorAll('[data-dynamic="1"]').forEach(btn => btn.remove());
        [...select.options].forEach(option => {
            option.disabled = false;
            option.dataset.label ||= option.textContent;
            option.textContent = option.dataset.label;
        });
        const initialChoice = selectionFor(form);
        select.value = [...select.options].some(option => option.value === initialChoice) ? initialChoice : "auto";
        describeAudio(select);
        select.disabled = true;
        populateDialogQualities(picker, null);
        if (qualitySelect(picker)) qualitySelect(picker).disabled = true;
        if (manualToggle) manualToggle.checked = false;
        const tracksBox = picker.querySelector(".cn-dialog-tracks-box");
        if (tracksBox) { tracksBox.hidden = true; tracksBox.replaceChildren(); }
        syncPills(picker);
        const status = dialog.querySelector(".cn-audio-result");
        status.classList.remove("is-error");
        status.textContent = tr("Checking available audio...");
        dialog.querySelector("[data-audio-download]").disabled = true;
        dialog.querySelector("#cn-audio-dialog-movie").textContent = form.closest(".cn-tile").dataset.name;
        dialog.showModal();
        inspectMovieInDialog(picker, form);
    }, true);
    if (dialog) {
        const picker = dialog.querySelector(".cn-audio-picker");
        dialog.querySelector("[data-audio-cancel]").addEventListener("click", () => dialog.close());
        dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
        dialog.addEventListener("close", () => {
            if (dialog.open) return;
            dialogGeneration++;
            movieForm = movieSubmitter = null;
        });
        picker?.querySelector(".cn-dialog-quality-check")?.addEventListener("click", () => {
            if (movieForm) inspectMovieInDialog(picker, movieForm);
        });
        picker?.querySelector(".cn-audio-pills")?.addEventListener("click", event => {
            const btn = event.target.closest("[data-dialog-audio]");
            if (!btn || btn.disabled) return;
            const select = langSelect(picker);
            select.value = btn.dataset.dialogAudio;
            select.dispatchEvent(new Event("change", {bubbles: true}));
        });
        picker?.querySelector(".cn-dialog-manual-toggle")?.addEventListener("change", () => {
            renderDialogTracks(picker);
            syncSelectionState(picker);
        });
        langSelect(picker)?.addEventListener("change", event => {
            describeAudio(event.target);
            if (movieForm) field(movieForm, "audio_language", event.target.value);
            syncSelectionState(picker);
        });
        dialog.querySelector("[data-audio-download]").addEventListener("click", () => {
            const select = langSelect(picker);
            const qSel = qualitySelect(picker);
            const manualOn = !!picker?.querySelector(".cn-dialog-manual-toggle")?.checked;
            field(movieForm, "audio_language", select.value);
            field(movieForm, "quality", manualOn ? "" : (qSel?.value || ""));
            if (manualOn) {
                if (currentTracksSupported && currentTracks.length) {
                    const checked = [...picker.querySelectorAll('.cn-dialog-tracks-box input:checked')]
                        .map(input => Number(input.value));
                    if (!checked.length) {
                        const status = picker.querySelector(".cn-audio-result");
                        status.classList.add("is-error");
                        status.textContent = tr("Select at least one track.");
                        return;
                    }
                    field(movieForm, "selected_tracks", JSON.stringify({tracks: currentTracks, selected: checked}));
                } else {
                    field(movieForm, "selected_tracks", "");
                }
                field(movieForm, "manual_tracks", "on");
            } else {
                field(movieForm, "selected_tracks", "");
                field(movieForm, "manual_tracks", "");
            }
            select.disabled = true;
            if (qSel) qSel.disabled = true;
            syncPills(picker);
            dialog.querySelector("[data-audio-download]").disabled = true;
            confirmed.add(movieForm);
            if (movieSubmitter) movieForm.requestSubmit(movieSubmitter);
            else movieForm.requestSubmit();
        });
    }
    // Some providers cannot switch language at all (no per-episode/per-title language data):
    // the filter would only be a button that does nothing, so hide it and reset the choice.
    function hideFilterWithoutLanguageData() {
        const items = document.querySelectorAll("#cn-results .cn-tile, .cn-ep");
        if (!items.length) return;
        const hasData = [...items].some(item => codes(item.dataset.verifiedLanguages || item.dataset.languages).length);
        if (hasData) return;
        selected = "auto";
        document.querySelectorAll("[data-language-filter]").forEach(filter => { filter.hidden = true; });
    }
    document.addEventListener("DOMContentLoaded", function () {
        hideFilterWithoutLanguageData();
        document.querySelectorAll("[data-language-filter]").forEach(filter => filter.addEventListener("click", event => {
            const button = event.target.closest("[data-audio-language]");
            if (button) setFilter(button.dataset.audioLanguage);
        }));
        document.getElementById("cn-kinds")?.addEventListener("click", applyFilter);
        applyFilter();
    });
})();
