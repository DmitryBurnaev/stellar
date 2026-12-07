document.addEventListener("input", (event) => {
    const input = event.target.closest("[data-component-search]");
    if (!input) return;
    const term = input.value.trim().toLowerCase();
    input.closest("[data-tab-panel]").querySelectorAll("[data-component]").forEach((row) => {
        row.hidden = !row.dataset.component.includes(term);
    });
});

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
    const opener = event.target.closest("[data-open-drawer]");
    if (opener) {
        document.getElementById(opener.dataset.openDrawer)?.showModal();
        return;
    }
    const closer = event.target.closest("[data-close-drawer]");
    if (closer) closer.closest("dialog").close();
    if (event.target instanceof HTMLDialogElement) event.target.close();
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
