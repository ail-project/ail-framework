const statusInterval = 3000;

// Each active submission or dataset stops polling independently.
export function pollStatus(url, update) {
    refreshWhileVisible(url, statusInterval, (data, response) => {
        const unavailable = response?.redirected || [400, 401, 403, 404].includes(response?.status);
        if (update(data, unavailable) && !unavailable) {
            return data ? statusInterval : 10000;
        }
    });
}

// The update callback returns the delay until the next check, or nothing to stop.
export function refreshWhileVisible(url, initialDelay, update) {
    let timer, controller;

    async function refresh() {
        if (document.hidden) {
            return;
        }
        controller = new AbortController();
        const {signal} = controller;
        let response, data;
        try {
            response = await fetch(url, {cache: 'no-store', signal});
            if (response.ok && !response.redirected) {
                data = await response.json();
            }
        } catch {
            data = null;
        }
        // A previous request may settle after the tab has already been reopened.
        if (signal.aborted || document.hidden) {
            return;
        }
        const delay = update(data, response);
        if (delay) {
            timer = window.setTimeout(refresh, delay);
        } else {
            document.removeEventListener('visibilitychange', visibilityChanged);
        }
    }

    function visibilityChanged() {
        window.clearTimeout(timer);
        controller?.abort();
        if (!document.hidden) {
            refresh();
        }
    }

    document.addEventListener('visibilitychange', visibilityChanged);
    if (!document.hidden) {
        timer = window.setTimeout(refresh, initialDelay);
    }
}
