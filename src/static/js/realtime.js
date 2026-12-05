(() => {
    let reconnectDelay = 1000;
    let refreshTimer;
    let refreshing = false;
    let refreshAgain = false;
    const activeForms = new Set();

    async function refresh() {
        if (refreshing || activeForms.size) {
            refreshAgain = true;
            return;
        }
        const active = document.activeElement;
        if (document.querySelector("dialog[open][data-preserve-input]")) {
            refreshAgain = true;
            return;
        }
        if (active && active.matches("#page-content input, #page-content select, #page-content textarea")) {
            refreshAgain = true;
            return;
        }
        refreshing = true;
        try {
            await htmx.ajax("GET", location.href, {
                target: "#page-content",
                select: "#page-content",
                swap: "outerHTML",
            });
        } finally {
            refreshing = false;
            if (refreshAgain) {
                refreshAgain = false;
                scheduleRefresh();
            }
        }
    }

    function scheduleRefresh() {
        if (refreshTimer) return;
        refreshTimer = setTimeout(() => {
            refreshTimer = null;
            refresh();
        }, 300);
    }

    function connect() {
        const serverPanel = document.querySelector("[data-server-events-url]");
        if (serverPanel) {
            const source = new EventSource(serverPanel.dataset.serverEventsUrl);
            source.onmessage = scheduleRefresh;
            source.addEventListener("unauthorized", () => {
                source.close();
                location.reload();
            });
            return;
        }
        const protocol = location.protocol === "https:" ? "wss:" : "ws:";
        const socket = new WebSocket(`${protocol}//${location.host}/ws/inventory`);
        socket.onopen = () => { reconnectDelay = 1000; };
        socket.onmessage = scheduleRefresh;
        socket.onclose = (event) => {
            if (event.code === 1008) {
                location.reload();
                return;
            }
            setTimeout(connect, reconnectDelay);
            reconnectDelay = Math.min(reconnectDelay * 2, 30000);
        };
    }
    document.addEventListener("htmx:beforeRequest", (event) => {
        if (event.detail.elt instanceof HTMLFormElement) activeForms.add(event.detail.xhr);
    });
    document.addEventListener("htmx:beforeSwap", (event) => {
        const responseUrl = event.detail.xhr.responseURL;
        if (responseUrl && new URL(responseUrl).pathname === "/login") {
            event.detail.shouldSwap = false;
            location.assign(responseUrl);
        }
    });
    document.addEventListener("htmx:afterRequest", (event) => {
        activeForms.delete(event.detail.xhr);
        if (!activeForms.size && refreshAgain) {
            refreshAgain = false;
            scheduleRefresh();
        }
    });
    document.addEventListener("focusout", () => {
        if (refreshAgain) {
            refreshAgain = false;
            scheduleRefresh();
        }
    });
    document.addEventListener("close", () => {
        if (refreshAgain) {
            refreshAgain = false;
            scheduleRefresh();
        }
    }, true);
    connect();
})();
