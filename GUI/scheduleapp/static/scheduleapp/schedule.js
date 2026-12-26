(function () {
    "use strict";
    const config = document.currentScript.dataset;
    const qualityScriptConfig = document.querySelector("script[data-max-quality]")?.dataset || {};
    const qualityUrl = qualityScriptConfig.qualityUrl || "";
    const maxQuality = parseInt(qualityScriptConfig.maxQuality, 10) || 1080;
    const qualityTargets = (qualityScriptConfig.qualityTargets || "1080p,720p,480p").split(",").filter(Boolean);
    const audioNode = document.getElementById("cn-audio-config");
    const audioConfig = audioNode ? JSON.parse(audioNode.textContent || "{}") : {};
    const configuredLanguages = audioConfig.languages || [];
    const DAYS_PER_PAGE = 14, PAGES = 6, MINUTE_STEP = 5, REFRESH_MS = 15000;
    const tr = text => (typeof window.t === "function" ? window.t(text) : text);
    const matchesLang = (avail, wanted) => avail === wanted || (!wanted.includes("-") && avail.split("-")[0] === wanted);
    const availableForChoice = (avail, choice) => {
        if (choice === "auto") return true;
        const wanted = choice === "all" ? configuredLanguages.map(l => l.code.toLowerCase()) : [choice.toLowerCase()];
        return (avail || []).some(lang => !wanted.length || wanted.some(code => matchesLang(lang.code.toLowerCase(), code)));
    };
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
    const CLOCK = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';

    const sheet = document.createElement("link");
    sheet.rel = "stylesheet"; sheet.href = config.css;
    document.head.appendChild(sheet);

    function make(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        if (tag === "button") node.type = "button";
        return node;
    }
    const pad = n => String(n).padStart(2, "0");
    const startOfDay = date => new Date(date.getFullYear(), date.getMonth(), date.getDate());
    const addDays = (date, n) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + n);
    const format = (date, options) => date.toLocaleDateString("en-GB", options);

    function dayLabel(date) {
        const diff = Math.round((startOfDay(date) - startOfDay(new Date())) / 86400000);
        if (diff === 0) return "Today";
        if (diff === 1) return "Tomorrow";
        return format(date, {weekday: "short", day: "numeric", month: "short"});
    }
    function whenLabel(date) {
        return dayLabel(date) + " · " + pad(date.getHours()) + ":" + pad(date.getMinutes());
    }
    function distance(date) {
        const minutes = Math.round((date - Date.now()) / 60000);
        if (minutes < 1) return "now";
        const d = Math.floor(minutes / 1440), h = Math.floor((minutes % 1440) / 60), m = minutes % 60;
        return "in " + [d && d + " d", h && h + " h", !d && m && m + " min"].filter(Boolean).join(" ");
    }

    let toastTimer = null;
    function toast(text, options) {
        document.querySelector(".cn-sch-toast")?.remove();
        clearTimeout(toastTimer);
        const node = make("div", "cn-sch-toast" + (options?.bad ? " is-bad" : ""));
        node.setAttribute("role", "status");
        node.appendChild(make("span", "", text));
        if (options?.link) {
            const link = make("a", "", "View");
            link.href = options.link;
            node.appendChild(link);
        }
        document.body.appendChild(node);
        toastTimer = setTimeout(() => node.remove(), 6000);
    }

    async function post(url, data) {
        const response = await fetch(url, {method: "POST", headers: {"X-CSRFToken": config.csrf}, body: data});
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.message || "Request failed.");
        return result;
    }

    // ── Day / time picker ───────────────────────────────────────────────────
    // Resolves with { when, quality, audio } (or Date when mediaOptions is omitted), or null when dismissed.
    function pickTime(title, what, confirmLabel, initial, mediaData) {
        return new Promise(resolve => {
            const soon = new Date(Date.now() + 3600000);
            soon.setMinutes(Math.ceil(soon.getMinutes() / MINUTE_STEP) * MINUTE_STEP, 0, 0);
            const start = initial && initial > Date.now() ? initial : soon;
            const state = {
                day: startOfDay(start), hour: start.getHours(),
                minute: Math.floor(start.getMinutes() / MINUTE_STEP) * MINUTE_STEP, page: 0,
                quality: mediaData ? (mediaData.get("quality") || "") : "",
                audio: mediaData ? (mediaData.get("audio_language") || audioConfig.selection || "auto") : "auto",
                tracks: [],
                selectedTracks: "",
            };
            const chosen = () => new Date(state.day.getFullYear(), state.day.getMonth(), state.day.getDate(), state.hour, state.minute);

            const dialog = make("dialog", "cn-sch");
            dialog.setAttribute("aria-labelledby", "cn-sch-title");
            dialog.appendChild(make("span", "cn-tag", "Schedule download"));
            const heading = make("h2", "", title);
            heading.id = "cn-sch-title";
            dialog.appendChild(heading);
            if (what) dialog.appendChild(make("p", "cn-sch-what", what));

            function section(label) {
                const box = make("div", "cn-sch-sec"), head = make("div", "cn-sch-sec-hd");
                head.appendChild(make("span", "cn-tag", label));
                box.appendChild(head);
                dialog.appendChild(box);
                return {box, head};
            }

            const controller = new AbortController();
            if (mediaData) {
                const mediaSec = section("Quality");
                const qRow = make("div", "cn-dialog-quality-row");
                const qSel = make("select", "cn-audio-select");
                qSel.style.flex = "1 1 160px";
                qSel.setAttribute("aria-label", "Video quality");
                const qBtn = make("button", "cn-opt", tr("Check qualities"));
                qRow.append(qSel, qBtn);
                mediaSec.box.appendChild(qRow);
                const qStatus = make("p", "cn-seek-hint", "");
                qStatus.style.margin = "6px 0 0";
                mediaSec.box.appendChild(qStatus);

                const audioSec = section("Audio");
                const pills = make("div", "cn-audio-pills");
                const allLabel = configuredLanguages.length === 2
                    ? configuredLanguages.map(l => tr(l.name)).join(" + ")
                    : tr(audioConfig.allLabel || "All configured languages");
                const pillDefs = [
                    ["all", allLabel],
                    ...configuredLanguages.map(l => [l.code, tr(l.name)]),
                    ["auto", tr("Original source")],
                ];
                pillDefs.forEach(([val, label]) => {
                    const b = make("button", "cn-opt", label);
                    b.dataset.schAudio = val;
                    b.dataset.label = label;
                    b.setAttribute("aria-pressed", String(state.audio === val));
                    pills.appendChild(b);
                });
                audioSec.box.appendChild(pills);
                const audioStatus = make("p", "cn-seek-hint", "");
                audioStatus.style.margin = "6px 0 0";
                audioSec.box.appendChild(audioStatus);

                const tracksWrap = make("div", "cn-dialog-tracks-section");
                tracksWrap.hidden = true;
                const manualLabel = make("label", "cn-manual-choice");
                const manualToggle = make("input");
                manualToggle.type = "checkbox";
                manualLabel.append(manualToggle, make("span", "", tr("Choose tracks manually")));
                const tracksBox = make("div", "cn-dialog-tracks-box");
                tracksBox.hidden = true;
                tracksWrap.append(manualLabel, tracksBox);
                audioSec.box.appendChild(tracksWrap);

                function renderScheduleTracks() {
                    tracksBox.hidden = !manualToggle.checked;
                    qSel.disabled = manualToggle.checked;
                    if (!manualToggle.checked) { state.selectedTracks = ""; return; }
                    tracksBox.replaceChildren();
                    const buckets = { video: [], audio: [], subtitle: [], other: [] };
                    state.tracks.forEach(t => {
                        const kind = String(t.type || "").toLowerCase();
                        if (Object.prototype.hasOwnProperty.call(buckets, kind)) buckets[kind].push(t);
                        else buckets.other.push(t);
                    });
                    const anyPre = state.tracks.some(t => t.selected);
                    const groupsWrap = make("div", "cn-manual-groups");
                    [["video", "Video"], ["audio", "Audio"], ["subtitle", "Subtitles"], ["other", "Other"]].forEach(([kind, headingText]) => {
                        const items = buckets[kind];
                        if (!items.length) return;
                        const group = make("div", "cn-manual-group");
                        group.appendChild(make("h3", "cn-manual-group-title", tr(headingText)));
                        const list = make("div", "cn-manual-tracks-list");
                        let videoChecked = false;
                        items.forEach((track, idx) => {
                            const row = make("label", "cn-manual-track-row");
                            const inp = make("input");
                            if (kind === "video") {
                                inp.type = "radio";
                                inp.name = "cn-sch-video";
                                const chk = anyPre ? (!!track.selected && !videoChecked) : idx === 0;
                                inp.checked = chk;
                                if (chk) videoChecked = true;
                            } else {
                                inp.type = "checkbox";
                                inp.checked = anyPre ? !!track.selected : (kind === "audio");
                            }
                            inp.value = String(track.index);
                            const res = track.height ? track.height + "p" : track.resolution;
                            const br = track.bitrate ? (track.bitrate / 1000000).toFixed(2) + " Mbps" : "";
                            const codec = readableCodec(track.codecs);
                            const flags = [
                                track.forced ? tr("Forced") : "",
                                track.cc ? "CC" : "",
                                track.sdh ? "SDH" : "",
                                track.hi ? "HI" : "",
                                track.ad ? tr("Audio description") : "",
                            ].filter(Boolean);
                            let parts;
                            if (kind === "video") parts = [res || tr("Video"), codec, track.video_range, br];
                            else if (kind === "audio") parts = [readableLanguage(track.language), codec, readableChannels(track.channels), br, ...flags];
                            else if (kind === "subtitle") parts = [readableLanguage(track.language), ...flags, codec];
                            else parts = [String(track.type || "").toUpperCase(), res, readableLanguage(track.language), codec, br, ...flags];
                            row.append(inp, make("span", "", parts.filter(Boolean).join(" · ") || tr("Track") + " " + (track.index + 1)));
                            list.appendChild(row);
                        });
                        group.appendChild(list);
                        groupsWrap.appendChild(group);
                    });
                    tracksBox.appendChild(groupsWrap);
                }
                manualToggle.addEventListener("change", renderScheduleTracks);

                function populateQ(available) {
                    const prev = state.quality;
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
                    state.quality = qSel.value;
                }
                function syncAudio(available, audioSupported) {
                    const availLangs = (available || []).filter(lang => !configuredLanguages.length ||
                        configuredLanguages.some(cfg => matchesLang(lang.code.toLowerCase(), cfg.code.toLowerCase())));
                    const enabledSingles = configuredLanguages.filter(cfg =>
                        availLangs.some(lang => matchesLang(lang.code.toLowerCase(), cfg.code.toLowerCase()))
                    );
                    if (audioSupported) {
                        if (enabledSingles.length === 1 && (state.audio === "auto" || state.audio === "all")) {
                            state.audio = enabledSingles[0].code;
                        } else if (enabledSingles.length >= 2 && state.audio === "auto") {
                            state.audio = "all";
                        }
                    }
                    const showAll = !audioSupported || enabledSingles.length >= 2;
                    const hideAuto = audioSupported && enabledSingles.length >= 1;
                    pills.querySelectorAll("[data-sch-audio]").forEach(btn => {
                        const val = btn.dataset.schAudio;
                        if (val === "auto") btn.hidden = !!hideAuto;
                        if (val === "all") btn.hidden = !showAll;
                        const ok = !audioSupported || availableForChoice(availLangs, val);
                        btn.disabled = !ok;
                        btn.textContent = btn.dataset.label + (!ok ? " (" + tr("not available") + ")" : "");
                        btn.setAttribute("aria-pressed", String(state.audio === val));
                    });
                    if (audioSupported) {
                        const label = tr(availLangs.some(l => l.source === "catalog") ? "Source audio:" : "Verified audio:");
                        audioStatus.textContent = availLangs.length
                            ? label + " " + availLangs.map(l => tr(l.name)).join(", ")
                            : tr("No labelled audio tracks found. Use Automatic or choose tracks manually.");
                    }
                }
                qSel.addEventListener("change", () => { state.quality = qSel.value; });
                pills.addEventListener("click", e => {
                    const b = e.target.closest("[data-sch-audio]");
                    if (!b || b.disabled) return;
                    state.audio = b.dataset.schAudio;
                    pills.querySelectorAll("[data-sch-audio]").forEach(x => {
                        x.setAttribute("aria-pressed", String(x.dataset.schAudio === state.audio));
                    });
                });
                populateQ(null);
                syncAudio(null, false);

                async function checkMedia() {
                    if (!qualityUrl) return;
                    qBtn.disabled = true;
                    qStatus.textContent = tr("Checking the provider...");
                    try {
                        const resp = await fetch(qualityUrl, {
                            method: "POST",
                            signal: controller.signal,
                            headers: {"Content-Type": "application/json", "X-CSRFToken": config.csrf},
                            body: JSON.stringify({
                                source_alias: mediaData.get("source_alias"),
                                item_payload: mediaData.get("item_payload"),
                                season: mediaData.get("season_number") || mediaData.get("selected_seasons") || undefined,
                                episode: mediaData.get("selected_episodes") || undefined,
                                audio_language: state.audio,
                            }),
                        });
                        const res = await resp.json();
                        if (!dialog.open) return;
                        if (!resp.ok) throw new Error(res.message || tr("Unable to check provider qualities."));
                        const avail = Array.isArray(res.qualities) ? res.qualities : [];
                        populateQ(res.supported === false ? null : avail);
                        qStatus.textContent = avail.length
                            ? tr("Available:") + " " + avail.join(", ")
                            : tr(res.message || "No qualities reported.");
                        syncAudio(res.audio_languages || [], !!res.audio_supported);
                        state.tracks = Array.isArray(res.tracks) ? res.tracks : [];
                        tracksWrap.hidden = !(res.tracks_supported && state.tracks.length);
                        if (manualToggle.checked) renderScheduleTracks();
                    } catch (err) {
                        if (dialog.open && err.name !== "AbortError") qStatus.textContent = err.message;
                    } finally {
                        if (dialog.open) qBtn.disabled = false;
                    }
                }
                qBtn.addEventListener("click", checkMedia);
                queueMicrotask(checkMedia);
            }
            function cell(parent, label, onPick) {
                const button = make("button", "cn-sch-cell", label);
                button.addEventListener("click", () => { onPick(); render(); });
                parent.appendChild(button);
                return button;
            }

            const quick = section("Quick picks").box.appendChild(make("div", "cn-sch-quick"));
            const next = (hour, minute) => {
                const date = new Date();
                date.setHours(hour, minute, 0, 0);
                if (date <= Date.now()) date.setDate(date.getDate() + 1);
                return date;
            };
            [["In 1 hour", () => soon], ["Tonight 23:00", () => next(23, 0)],
             ["Night 02:00", () => next(2, 0)], ["Morning 06:00", () => next(6, 0)]].forEach(([label, target]) => {
                cell(quick, label, () => {
                    const date = target();
                    state.day = startOfDay(date); state.hour = date.getHours(); state.minute = date.getMinutes();
                    state.page = 0;
                });
            });

            const daySection = section("Day");
            const month = daySection.head.appendChild(make("span", "cn-sch-month"));
            const earlier = daySection.head.appendChild(make("button", "cn-sch-nav", "‹"));
            const later = daySection.head.appendChild(make("button", "cn-sch-nav", "›"));
            earlier.setAttribute("aria-label", "Earlier days");
            later.setAttribute("aria-label", "Later days");
            earlier.addEventListener("click", () => { state.page--; render(); });
            later.addEventListener("click", () => { state.page++; render(); });
            const days = daySection.box.appendChild(make("div", "cn-sch-grid cn-sch-days"));

            const hours = section("Hour").box.appendChild(make("div", "cn-sch-grid cn-sch-hours"));
            const hourCells = Array.from({length: 24}, (_, hour) => cell(hours, pad(hour), () => { state.hour = hour; }));
            const minutes = section("Minutes").box.appendChild(make("div", "cn-sch-grid cn-sch-mins"));
            const minuteCells = Array.from({length: 60 / MINUTE_STEP}, (_, i) =>
                cell(minutes, ":" + pad(i * MINUTE_STEP), () => { state.minute = i * MINUTE_STEP; }));

            const when = dialog.appendChild(make("div", "cn-sch-when"));
            when.setAttribute("role", "status");
            const whenDate = when.appendChild(make("b")), whenIn = when.appendChild(make("span"));

            const foot = dialog.appendChild(make("div", "cn-sch-foot"));
            const cancel = foot.appendChild(make("button", "cn-cta is-ghost", "Cancel"));
            const confirm = foot.appendChild(make("button", "cn-cta", confirmLabel));

            function render() {
                const now = new Date(), today = startOfDay(now);
                const first = addDays(today, state.page * DAYS_PER_PAGE);
                const last = addDays(first, DAYS_PER_PAGE - 1);
                month.textContent = first.getMonth() === last.getMonth()
                    ? format(first, {month: "long", year: "numeric"})
                    : format(first, {month: "short"}) + " – " + format(last, {month: "short", year: "numeric"});
                earlier.disabled = state.page === 0;
                later.disabled = state.page >= PAGES - 1;

                days.replaceChildren();
                for (let i = 0; i < DAYS_PER_PAGE; i++) {
                    const date = addDays(first, i);
                    const button = make("button", "cn-sch-cell");
                    button.appendChild(make("small", "", +date === +today ? "Today" : format(date, {weekday: "short"})));
                    button.appendChild(make("b", "", date.getDate()));
                    button.setAttribute("aria-label", format(date, {weekday: "long", day: "numeric", month: "long"}));
                    button.setAttribute("aria-pressed", String(+date === +state.day));
                    button.addEventListener("click", () => { state.day = date; render(); });
                    days.appendChild(button);
                }

                const isToday = +state.day === +today;
                hourCells.forEach((button, hour) => {
                    button.disabled = isToday && hour < now.getHours();
                    button.setAttribute("aria-pressed", String(hour === state.hour));
                });
                minuteCells.forEach((button, i) => {
                    const minute = i * MINUTE_STEP;
                    button.disabled = isToday && state.hour === now.getHours() && minute <= now.getMinutes();
                    button.setAttribute("aria-pressed", String(minute === state.minute));
                });

                const date = chosen(), past = date <= now;
                whenDate.textContent = whenLabel(date);
                whenIn.textContent = past ? "This time has already passed" : distance(date);
                when.classList.toggle("is-bad", past);
                confirm.disabled = past;
            }

            let result = null;
            cancel.addEventListener("click", () => dialog.close());
            confirm.addEventListener("click", () => {
                if (mediaData) {
                    const manualCb = dialog.querySelector(".cn-dialog-tracks-section input[type='checkbox']");
                    if (manualCb && manualCb.checked && state.tracks.length) {
                        const checked = [...dialog.querySelectorAll(".cn-dialog-tracks-box input:checked")]
                            .map(inp => Number(inp.value));
                        if (!checked.length) { toast(tr("Select at least one track."), {bad: true}); return; }
                        state.selectedTracks = JSON.stringify({tracks: state.tracks, selected: checked});
                    } else {
                        state.selectedTracks = "";
                    }
                }
                result = chosen();
                dialog.close();
            });
            dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
            dialog.addEventListener("close", () => {
                controller.abort();
                dialog.remove();
                if (!result || result <= Date.now()) { resolve(null); return; }
                resolve(mediaData ? {when: result, quality: state.quality, audio: state.audio, selectedTracks: state.selectedTracks} : result);
            });

            render();
            document.body.appendChild(dialog);
            dialog.showModal();
        });
    }

    // ── "More" button on every download form ────────────────────────────────
    function isDownloadForm(form) {
        if (!form.querySelector('[name="item_payload"]')) return false;
        return !!form.querySelector('[name="download_type"]') ||
            new URL(form.action, location.href).pathname === config.downloadUrl;
    }

    function collect(form) {
        window.CinemaAudio?.prepareForm(form);
        const data = new FormData(form);
        data.delete("csrfmiddlewaretoken");
        data.delete("strm");  // left on by an "Add to Jellyfin" that was cancelled: only downloads are scheduled
        // Same picker the download buttons read (see quality.js).
        const quality = form.closest(".cn-tile")?.querySelector(".cn-quality-picker select") ||
            document.querySelector("#cn-series-quality .cn-quality-picker select");
        if (quality) data.set("quality", quality.value);
        if (data.get("download_type") === "selected_seasons") {
            data.set("selected_seasons", [...document.querySelectorAll(".cn-season-pick:checked")].map(c => c.value).join(","));
        }
        return data;
    }

    function describe(data) {
        const kind = data.get("download_type"), season = data.get("season_number");
        if (kind === "full_series") return "Whole series";
        if (kind === "selected_seasons") return "Seasons " + data.get("selected_seasons").split(",").join(", ");
        if (kind === "full_season") return "Season " + season;
        if (kind) return "Season " + season + " · episodes " + data.get("selected_episodes");
        return "";
    }

    async function schedule(form) {
        const data = collect(form);
        const kind = data.get("download_type");
        if (kind === "selected_seasons" && !data.get("selected_seasons")) return toast("Select at least one season first.", {bad: true});
        if (kind === "episodes" && !data.get("selected_episodes")) return toast("Select at least one episode first.", {bad: true});
        let name = "";
        try { name = JSON.parse(data.get("item_payload")).name; } catch (_) {}

        const picked = await pickTime(name || "Download", describe(data), "Schedule", null, data);
        if (!picked) return;
        const when = picked.when;
        data.set("quality", picked.selectedTracks ? "" : (picked.quality || ""));
        data.set("audio_language", picked.audio || "auto");
        if (picked.selectedTracks) {
            data.set("manual_tracks", "on");
            data.set("selected_tracks", picked.selectedTracks);
        } else {
            data.delete("manual_tracks");
            data.delete("selected_tracks");
        }
        data.set("run_at", String(Math.floor(when.getTime() / 1000)));
        try {
            await post(config.addUrl, data);
            toast("Scheduled for " + whenLabel(when), {link: config.queueUrl});
            refresh();
        } catch (error) { toast(error.message, {bad: true}); }
    }

    let menu = null;
    function closeMenu() {
        if (!menu) return;
        menu.node.remove();
        menu.owner.setAttribute("aria-expanded", "false");
        menu = null;
    }
    function openMenu(owner, form) {
        const node = make("div", "cn-sch-menu");
        node.setAttribute("role", "menu");
        const item = make("button");
        item.setAttribute("role", "menuitem");
        item.innerHTML = CLOCK;
        item.appendChild(make("span", "", "Schedule…"));
        item.addEventListener("click", () => { closeMenu(); schedule(form); });
        node.appendChild(item);
        document.body.appendChild(node);

        const anchor = owner.getBoundingClientRect(), size = node.getBoundingClientRect();
        const below = anchor.bottom + 6 + size.height <= innerHeight;
        node.style.top = (below ? anchor.bottom + 6 : anchor.top - 6 - size.height) + "px";
        node.style.left = Math.max(8, Math.min(anchor.left, innerWidth - size.width - 8)) + "px";
        owner.setAttribute("aria-expanded", "true");
        menu = {node, owner};
        item.focus({preventScroll: true});
    }
    document.addEventListener("click", event => { if (menu && !menu.node.contains(event.target)) closeMenu(); });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && menu) { const owner = menu.owner; closeMenu(); owner.focus(); }
    });
    addEventListener("scroll", closeMenu, {passive: true, capture: true});
    addEventListener("resize", closeMenu);

    document.querySelectorAll("form").forEach(form => {
        if (!isDownloadForm(form)) return;
        // The season batch form has no button of its own: it is fired from the tray.
        const submit = form.querySelector('button[type="submit"]') ||
            (form.id && document.querySelector('button[form="' + form.id + '"]')) ||
            (form.id === "cn-seasons-form" && document.getElementById("cn-seasons-btn"));
        if (!submit) return;
        const mini = submit.classList.contains("cn-mini");
        const dots = make("button", (mini ? "cn-mini" : "cn-cta is-ghost") + " cn-sch-dots");
        dots.innerHTML = CLOCK;
        dots.title = "Schedule download";
        dots.setAttribute("aria-label", "Schedule download");
        dots.style.marginTop = submit.style.marginTop;
        dots.style.fontSize = submit.style.fontSize;
        if (submit.style.padding) dots.style.paddingBlock = submit.style.padding.split(" ")[0];
        dots.addEventListener("click", event => {
            event.stopPropagation();
            closeMenu();
            schedule(form);
        });
        submit.insertAdjacentElement("afterend", dots);
    });

    // ── "Scheduled" strip on the Download page ──────────────────────────────
    const queue = document.getElementById("cn-reel-queue")?.closest("section");
    let strip = null, lines = null, count = null, signature = "";

    async function update(job, action, when) {
        const data = new FormData();
        data.set("id", job.id);
        data.set("action", action);
        if (when) data.set("run_at", String(Math.floor(when.getTime() / 1000)));
        try {
            await post(config.updateUrl, data);
            if (action === "move") toast("Moved to " + whenLabel(when));
        } catch (error) { toast(error.message, {bad: true}); }
        refresh();
    }

    function line(job) {
        const when = new Date(job.run_at * 1000);
        const row = make("div", "cn-ln cn-sch-line");
        const thumb = row.appendChild(make("span", "cn-thumb"));
        window.CN?.paint(thumb, job.title);
        if (job.poster) {
            const image = new Image();
            image.alt = ""; image.loading = "lazy"; image.decoding = "async";
            image.onerror = () => image.remove();
            image.src = job.poster;
            thumb.appendChild(image);
        }
        thumb.appendChild(make("b", "", job.title.slice(0, 1).toUpperCase()));

        const text = row.appendChild(make("span", "cn-grow"));
        text.appendChild(make("span", "cn-t", job.title));
        text.appendChild(make("span", "cn-s", [job.site, job.summary].filter(Boolean).join(" · ")));
        if (job.note) text.appendChild(make("span", "cn-s cn-sch-note", job.note));

        const right = row.appendChild(make("span", "cn-r"));
        if (job.status === "missed") right.appendChild(make("span", "cn-st is-warn", "Missed"));
        if (job.status === "failed") right.appendChild(make("span", "cn-st is-dead", "Failed"));
        right.appendChild(make("b", "", whenLabel(when)));
        if (job.status === "pending") right.appendChild(make("small", "", distance(when)));

        const actions = row.appendChild(make("span", "cn-sch-acts"));
        const button = (label, onClick) => actions.appendChild(make("button", "cn-cta is-ghost", label)).addEventListener("click", onClick);
        button("Change time", async () => {
            const moved = await pickTime(job.title, job.summary, "Save", when);
            if (moved) update(job, "move", moved);
        });
        button("Start now", () => update(job, "run"));
        button("Remove", () => update(job, "remove"));
        return row;
    }

    async function refresh() {
        if (!queue) return;
        let items;
        try {
            const response = await fetch(config.listUrl);
            if (!response.ok) return;
            items = (await response.json()).items || [];
        } catch (_) { return; }

        if (!strip) {
            strip = make("section", "cn-strip");
            const head = strip.appendChild(make("div", "cn-strip-hd"));
            head.appendChild(make("h2", "", "Scheduled"));
            count = head.appendChild(make("span", "cn-n"));
            lines = strip.appendChild(make("div", "cn-lines"));
            queue.insertAdjacentElement("beforebegin", strip);
        }
        // Rebuild only on a real change (or a new minute, for the countdown): keeps focus on the buttons.
        const fresh = JSON.stringify(items) + Math.floor(Date.now() / 60000);
        if (fresh !== signature) {
            signature = fresh;
            lines.replaceChildren(...items.map(line));
            count.textContent = items.length;
        }
        strip.hidden = items.length === 0;
    }

    if (queue) {
        refresh();
        setInterval(() => { if (!document.hidden && !document.querySelector("dialog.cn-sch")) refresh(); }, REFRESH_MS);
    }
})();
