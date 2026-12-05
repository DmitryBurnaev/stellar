document.addEventListener("input", (event) => {
    const input = event.target.closest("[data-component-search]");
    if (!input) return;
    const term = input.value.trim().toLowerCase();
    input.closest("details").querySelectorAll("[data-component]").forEach((row) => {
        row.hidden = !row.dataset.component.includes(term);
    });
});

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
