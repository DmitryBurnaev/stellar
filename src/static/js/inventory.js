document.querySelectorAll("[data-component-search]").forEach((input) => {
    input.addEventListener("input", () => {
        const term = input.value.trim().toLowerCase();
        input.closest("details").querySelectorAll("[data-component]").forEach((row) => {
            row.hidden = !row.dataset.component.includes(term);
        });
    });
});

document.querySelectorAll("[data-job-form]").forEach((form) => {
    form.addEventListener("submit", () => {
        const button = form.querySelector("button");
        button.disabled = true;
    });
});

const isPending = (status) => status === "queued" || status === "running";
const pendingLabel = (status) => status === "running" ? "Running" : "Queued";

document.querySelectorAll("[data-server-scan]").forEach((row) => {
    const hasInitialScanState = !row.hasAttribute("data-server-scan-state-unknown");
    let wasPending = row.hasAttribute("data-server-scan-pending");
    const poll = async () => {
        try {
            const response = await fetch(row.dataset.serverScan, {cache: "no-store"});
            if (response.redirected || response.status === 401 || response.status === 403) return;
            if (response.ok) {
                const job = await response.json();
                const pending = isPending(job.status);
                if (pending !== wasPending && (hasInitialScanState || wasPending)) {
                    window.location.reload();
                    return;
                }
                wasPending = pending;
                const display = row.querySelector("[data-server-scan-progress]");
                display.hidden = !pending;
                if (pending) {
                    if (hasInitialScanState) {
                        row.querySelectorAll("[data-server-port-badge]").forEach((badge) => {
                            badge.textContent = pendingLabel(job.status);
                        });
                    }
                    row.querySelector("[data-server-scan-label]").textContent = job.status === "running"
                        ? `Scanning · ${job.checked} / ${job.total} TCP ports`
                        : "Scan queued";
                    const progress = display.querySelector("progress");
                    progress.max = job.total;
                    progress.value = job.checked;
                }
            }
        } catch {
            // Retry on the next poll.
        }
        window.setTimeout(poll, 5000);
    };
    poll();
});

function pollJobs(url, update) {
    const poll = async () => {
        try {
            const response = await fetch(url, {cache: "no-store"});
            if (response.redirected || response.status === 401 || response.status === 403) return;
            if (!response.ok) throw new Error("Status request failed");
            if (update(await response.json())) {
                window.location.reload();
                return;
            }
        } catch {
            // Retry transient network failures on the next poll.
        }
        window.setTimeout(poll, 5000);
    };
    window.setTimeout(poll, 1500);
}

document.querySelectorAll("[data-job-status-url]").forEach((section) => {
    pollJobs(section.dataset.jobStatusUrl, (job) => {
        if (!isPending(job.status)) return true;
        const label = section.querySelector("[data-job-status]");
        label.textContent = pendingLabel(job.status);
        const progress = section.querySelector("[data-scan-progress]");
        if (progress && job.status === "running") {
            label.textContent += ` · ${job.checked} / ${job.total} ports checked`;
            section.querySelector("[data-scan-phase]").textContent = "Scanning TCP ports";
            progress.max = job.total;
            progress.value = job.checked;
            section.querySelector("[data-scan-open-count]").textContent = job.open_tcp_ports.length;
            const openPorts = document.createDocumentFragment();
            for (const range of job.open_port_ranges) {
                const item = document.createElement("span");
                item.className = "open-port";
                item.textContent = range;
                openPorts.append(item);
            }
            section.querySelector("[data-scan-open-ports]").replaceChildren(openPorts);
        }
        return false;
    });
});

document.querySelectorAll("[data-server-ssh]").forEach((row) => {
    pollJobs(row.dataset.serverSsh, (job) => {
        if (!isPending(job.status)) return true;
        row.querySelector("[data-server-ssh-badge]").textContent = pendingLabel(job.status);
        return false;
    });
});

const syncList = document.querySelector("[data-provider-sync-list]");
if (syncList) {
    const providers = syncList.querySelectorAll("[data-provider-id]");
    pollJobs(syncList.dataset.providerSyncList, (jobs) => {
        for (const row of providers) {
            const job = jobs[row.dataset.providerId];
            if (!job) continue;
            if (row.dataset.runId === String(job.id) && row.dataset.jobState === job.status) continue;
            if (!isPending(job.status)) return true;
            row.dataset.runId = job.id;
            row.dataset.jobState = job.status;
            row.querySelector("[data-job-status]").textContent = pendingLabel(job.status);
            row.querySelector("[data-job-error]")?.remove();
            row.querySelector("button").disabled = true;
        }
        return false;
    });
}
