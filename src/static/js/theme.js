// Apply the saved preference before the page is painted.
const colorScheme = window.matchMedia("(prefers-color-scheme: dark)");
const themeKey = "stellar-theme";
let preference = "system";
try {
    const saved = window.localStorage.getItem(themeKey);
    if (["light", "dark"].includes(saved)) preference = saved;
} catch {
    // The system theme remains available when browser storage is disabled.
}
const applyColorScheme = () => {
    document.documentElement.dataset.bsTheme = preference === "system"
        ? (colorScheme.matches ? "dark" : "light") : preference;
    document.querySelectorAll("[data-theme-select]").forEach((select) => {
        select.value = preference;
    });
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
        const label = document.documentElement.dataset.bsTheme === "dark"
            ? "Switch to light theme" : "Switch to dark theme";
        button.setAttribute("aria-label", label);
        button.title = label;
    });
};
applyColorScheme();
colorScheme.addEventListener("change", applyColorScheme);
document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
        button.addEventListener("click", () => {
            preference = document.documentElement.dataset.bsTheme === "dark" ? "light" : "dark";
            try {
                window.localStorage.setItem(themeKey, preference);
            } catch {
                // The selected theme still applies for this page.
            }
            applyColorScheme();
        });
    });
    document.querySelectorAll("[data-theme-select]").forEach((select) => {
        select.value = preference;
        select.addEventListener("change", () => {
            preference = ["light", "dark"].includes(select.value) ? select.value : "system";
            try {
                if (preference === "system") window.localStorage.removeItem(themeKey);
                else window.localStorage.setItem(themeKey, preference);
            } catch {
                // The selected theme still applies for this page.
            }
            applyColorScheme();
        });
    });
});
window.addEventListener("storage", (event) => {
    if (event.key !== themeKey && event.key !== null) return;
    preference = ["light", "dark"].includes(event.newValue) ? event.newValue : "system";
    applyColorScheme();
});
