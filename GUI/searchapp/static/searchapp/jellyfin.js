// "Add to Jellyfin" buttons: they send the same form as Download, with strm=on.
(function () {
    "use strict";
    const SEASONS_FORM = "cn-seasons-form";  // sent by a script, which sets the field by itself
    const dialogButton = document.querySelector("[data-audio-download]");
    const dialogLabel = dialogButton?.textContent;

    document.addEventListener("submit", event => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || !form.elements.namedItem("item_payload")) return;
        if (!event.submitter && form.id === SEASONS_FORM) return;
        const toJellyfin = !!event.submitter?.hasAttribute("data-strm");
        let field = form.elements.namedItem("strm");
        if (!field) {
            field = document.createElement("input");
            field.type = "hidden"; field.name = "strm";
            form.appendChild(field);
        }
        field.value = toJellyfin ? "on" : "";
        if (dialogButton) dialogButton.textContent = toJellyfin ? "Add to Jellyfin" : dialogLabel;
    }, true);
})();
