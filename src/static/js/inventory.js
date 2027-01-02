document.addEventListener("input", (event) => {
    const input = event.target.closest("[data-component-search]");
    if (!input) return;
    const term = input.value.trim().toLowerCase();
    input.closest("[data-tab-panel]").querySelectorAll("[data-component]").forEach((row) => {
        row.hidden = !row.dataset.component.includes(term);
    });
});

// SSE refreshes the snapshot on new checks. Age it locally even if polling stops.
function ageAgentReport() {
    const timer = document.querySelector("[data-report-age]");
    if (!timer) return;
    const data = timer.dataset;
    data.started ??= String(Date.now());
    const elapsed = Math.max(0, Date.now() - Number(data.started));
    const age = Number(data.reportAge) + Math.floor(elapsed / 1000);
    timer.textContent = `${Math.floor(age / 60)}m ${age % 60}s`;
    const block = timer.closest(".monitoring-signal");
    if (age >= Number(data.ttl)) block.querySelector(".monitoring-stale").hidden = false;
    const reachable = block.querySelector(".monitoring-state-ok");
    if (reachable && Date.parse(data.now) + elapsed > Date.parse(data.overdue)) {
        reachable.classList.replace("monitoring-state-ok", "monitoring-state-unknown");
        reachable.textContent = "Overdue";
    }
}
ageAgentReport();
if (document.querySelector("[data-server-tabs]")) setInterval(ageAgentReport, 1000);

let activeServerTab = location.hash.slice(1) || "summary";
function selectServerTab(name, focus = false) {
    const root = document.querySelector("[data-server-tabs]");
    if (!root) return;
    const buttons = [...root.querySelectorAll('[role="tab"]')];
    const selected = buttons.find((button) => button.dataset.tab === name) || buttons[0];
    if (!selected) return;
    activeServerTab = selected.dataset.tab;
    buttons.forEach((button) => {
        const active = button === selected;
        button.classList.toggle("active", active);
        button.setAttribute("aria-selected", String(active));
        button.tabIndex = active ? 0 : -1;
    });
    root.querySelectorAll("[data-tab-panel]").forEach((panel) => {
        panel.hidden = panel.dataset.tabPanel !== activeServerTab;
    });
    if (focus) selected.focus();
}
document.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-server-tabs] [role=tab]");
    if (!tab) return;
    selectServerTab(tab.dataset.tab);
    history.replaceState(history.state, "", `#${activeServerTab}`);
});
document.addEventListener("keydown", (event) => {
    const tab = event.target.closest("[data-server-tabs] [role=tab]");
    if (!tab || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const tabs = [...tab.closest('[role="tablist"]').querySelectorAll('[role="tab"]')];
    const index = tabs.indexOf(tab);
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
        (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    event.preventDefault();
    selectServerTab(tabs[next].dataset.tab, true);
    history.replaceState(history.state, "", `#${activeServerTab}`);
});
document.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target?.id !== "page-content") return;
    selectServerTab(activeServerTab);
    const breadcrumb = document.querySelector("template[data-list-breadcrumb]");
    const header = document.getElementById("server-list-breadcrumbs");
    if (breadcrumb && header) header.replaceChildren(breadcrumb.content.cloneNode(true));
});
document.addEventListener("DOMContentLoaded", () => selectServerTab(activeServerTab));

let openLiveDrawer = null;
document.addEventListener("click", (event) => {
    const manualUpdate = event.target.closest("[data-open-manual-update]");
    if (manualUpdate) {
        const dialog = document.getElementById("manual-update");
        const parts = new Intl.DateTimeFormat("en-CA", {
            timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
            hour: "2-digit", minute: "2-digit", hourCycle: "h23",
        }).formatToParts(new Date());
        const values = Object.fromEntries(parts.map(({type, value}) => [type, value]));
        dialog.showModal();
        const input = dialog.querySelector("input[name=updated_at]");
        const picker = input._flatpickr || flatpickr(input, {
            enableTime: true,
            time_24hr: true,
            minuteIncrement: 1,
            disableMobile: true,
            dateFormat: "Y-m-d\\TH:i",
            altInput: true,
            altFormat: "d/m/Y H:i",
            locale: { firstDayOfWeek: 1 },
            inline: true,
            onReady: (_, __, instance) => {
                instance.altInput.id = "manual-update-display";
                instance.altInput.required = true;
                dialog.querySelector('label[for="manual-update-time"]').htmlFor = instance.altInput.id;
            },
        });
        picker.setDate(`${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}`);
        return;
    }
    const opener = event.target.closest("[data-open-drawer]");
    if (opener) {
        document.getElementById(opener.dataset.openDrawer)?.showModal();
        return;
    }
    const closer = event.target.closest("[data-close-drawer]");
    if (closer) closer.closest("dialog").close();
    if (event.target instanceof HTMLDialogElement) event.target.close();
});
document.addEventListener("htmx:beforeCleanupElement", (event) => {
    if (event.detail.elt.id === "manual-update-time") event.detail.elt._flatpickr?.destroy();
});

document.addEventListener("htmx:beforeSwap", (event) => {
    if (event.detail.target?.id !== "page-content") return;
    openLiveDrawer = document.querySelector("dialog[open][data-live-preserve]")?.id || null;
});
document.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target?.id !== "page-content" || !openLiveDrawer) return;
    document.getElementById(openLiveDrawer)?.showModal();
    openLiveDrawer = null;
});
