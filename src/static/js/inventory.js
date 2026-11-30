document.querySelectorAll("[data-component-search]").forEach((input) => {
    input.addEventListener("input", () => {
        const term = input.value.trim().toLowerCase();
        input.closest("details").querySelectorAll("[data-component]").forEach((row) => {
            row.hidden = !row.dataset.component.includes(term);
        });
    });
});

document.querySelectorAll("[data-scan-form]").forEach((form) => {
    form.addEventListener("submit", () => {
        const button = form.querySelector("button");
        button.disabled = true;
        button.textContent = "Starting scan…";
        button.classList.add("scan-starting");
    });
});

const pendingScan = document.querySelector("[data-scan-pending]");
if (pendingScan) {
    const updateScan = async () => {
        try {
            const response = await fetch(pendingScan.dataset.scanPending, {cache: "no-store"});
            if (response.redirected || response.status === 401 || response.status === 403) return;
            if (!response.ok) throw new Error("Status request failed");
            const scan = await response.json();
            if (!["submitting", "queued", "running"].includes(scan.status)) {
                window.location.reload();
                return;
            }
            const label = pendingScan.querySelector("[data-scan-status]");
            label.textContent = scan.status === "running"
                ? `running · ${scan.checked} / ${scan.total} ports checked`
                : scan.status;
            const progress = pendingScan.querySelector("[data-scan-progress]");
            progress.max = scan.total;
            progress.value = scan.checked;
            pendingScan.querySelector("[data-scan-open-count]").textContent = scan.open_tcp_ports.length;
            pendingScan.querySelector("[data-scan-closed]").textContent = scan.checked - scan.open_tcp_ports.length - scan.timed_out;
            pendingScan.querySelector("[data-scan-timeout]").textContent = scan.timed_out;
            const ports = pendingScan.querySelector("[data-scan-open-ports]");
            ports.replaceChildren(...scan.open_tcp_ports.map((port) => {
                const item = document.createElement("span");
                item.className = "open-port";
                item.textContent = port;
                return item;
            }));
        } catch {
            // Retry transient network failures on the next poll.
        }
        window.setTimeout(updateScan, 5000);
    };
    window.setTimeout(updateScan, 5000);
}
